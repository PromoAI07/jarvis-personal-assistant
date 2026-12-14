"""JARVIS Dashboard server — FastAPI + WebSocket on http://127.0.0.1:8765

Runs in a daemon thread inside the JARVIS process. Serves the HUD (static
files), streams live state/voice/log events from dashboard.bridge, and
exposes REST endpoints for emails, vault, projects, tasks, night shift and
system metrics. JARVIS boots fine without it (main.py wraps the import)."""

import asyncio
import os
import re
import secrets
import threading
import time
from pathlib import Path

import psutil
from fastapi import FastAPI, Request, Depends, Cookie, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.websockets import WebSocket, WebSocketDisconnect
import uvicorn

from dashboard.bridge import bus

HOST = "127.0.0.1"
PORT = 8765
STATIC_DIR = Path(__file__).resolve().parent / "static"
from vault_path import vault_dir
VAULT = vault_dir()

# Per-run secret. Only a page served by THIS process (it receives the cookie
# when it loads "/") can drive the state-changing endpoints below. Combined
# with the Host pin, this stops other local processes AND cross-site/DNS-
# rebinding browser requests from injecting commands or shutting JARVIS down.
_TOKEN = secrets.token_urlsafe(32)


def _require_token(jarvis_token: str = Cookie(default="")):
    if not secrets.compare_digest(jarvis_token or "", _TOKEN):
        raise HTTPException(status_code=403, detail="forbidden")
    return True

# Projects = the vault's top-level folders
BUSINESSES = ([(d.name, d.name) for d in sorted(VAULT.iterdir())
               if d.is_dir() and not d.name.startswith(".")][:8] if VAULT.exists() else [])

app = FastAPI(title="JARVIS Dashboard")

# Reject any request whose Host header isn't loopback — defeats DNS-rebinding
# (a malicious site rebinding to 127.0.0.1 still sends its own Host header).
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "127.0.0.1:8765", "localhost:8765"],
)

_started = False
_start_lock = threading.Lock()


# ── REST: system metrics ──────────────────────────────────────────────

# GPU utilization via Windows perf counters (same approach the Qt HUD
# uses — works on Intel iGPUs). The query takes ~1-2s, so a background
# thread refreshes a cache every 6s and _metrics() just reads it.
_gpu_cache = {"val": -1.0}


def _gpu_sampler():
    import subprocess
    while True:
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-Counter '\\GPU Engine(*engtype_3D)\\Utilization Percentage' "
                 "-ErrorAction SilentlyContinue).CounterSamples "
                 "| Measure-Object -Property CookedValue -Sum "
                 "| Select-Object -ExpandProperty Sum"],
                capture_output=True, text=True, timeout=8,
                creationflags=0x08000000,   # CREATE_NO_WINDOW
            )
            if r.returncode == 0 and r.stdout.strip():
                val = float(r.stdout.strip().splitlines()[0].replace(",", "."))
                _gpu_cache["val"] = max(0.0, min(100.0, val))
        except Exception:
            pass
        time.sleep(6)


_gpu_sampler_started = False


def _ensure_gpu_sampler():
    """Start the single GPU sampler once, when the dashboard actually runs
    (not at import — that spawned a sampler even in headless/test contexts)."""
    global _gpu_sampler_started
    if _gpu_sampler_started or __import__("sys").platform != "win32":
        return
    _gpu_sampler_started = True
    threading.Thread(target=_gpu_sampler, daemon=True, name="GpuSampler").start()


def _metrics() -> dict:
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage("C:\\")
    return {
        "cpu": psutil.cpu_percent(interval=None),
        "ram": vm.percent,
        "ram_used_gb": round(vm.used / 1e9, 1),
        "ram_total_gb": round(vm.total / 1e9, 1),
        "disk": disk.percent,
        "gpu": round(_gpu_cache["val"], 1),
        "uptime_h": round((time.time() - psutil.boot_time()) / 3600, 1),
    }


@app.get("/api/metrics")
async def api_metrics():
    return _metrics()


@app.get("/api/usage")
async def api_usage():
    """JARVIS's own count of Gemini requests/tokens today vs free-tier limits."""
    from gemini_usage import snapshot
    return snapshot()


# ── REST: AI brains (multi-LLM router) ────────────────────────────────
# Keys go in, never come back out (only the last 4 characters as a hint).

@app.get("/api/brains")
async def api_brains(_auth: bool = Depends(_require_token)):
    import llm_router
    return llm_router.snapshot()


@app.post("/api/brains")
async def api_brains_save(payload: dict, _auth: bool = Depends(_require_token)):
    import llm_router
    llm_router.save_config(payload or {})
    return llm_router.snapshot()


@app.get("/api/brains/models")
async def api_brains_models(name: str, _auth: bool = Depends(_require_token)):
    """The models this brain's key can really use (fills the dropdowns)."""
    import llm_router
    if name not in llm_router.PRESETS:
        return {"models": []}
    models = await asyncio.get_running_loop().run_in_executor(None, llm_router.list_models, name)
    return {"models": models[:300]}


@app.post("/api/brains/test")
async def api_brains_test(payload: dict, _auth: bool = Depends(_require_token)):
    import llm_router
    name = str((payload or {}).get("name", ""))
    res = await asyncio.get_running_loop().run_in_executor(None, llm_router.test, name)
    res["snapshot"] = llm_router.snapshot()
    return res


# ── REST: emails ──────────────────────────────────────────────────────

@app.get("/api/emails")
async def api_emails():
    from actions.gmail_control import get_cached_inbox, gmail_configured
    if not gmail_configured():
        return {"configured": False, "emails": [], "error": ""}
    data = await asyncio.to_thread(get_cached_inbox)
    return {"configured": True, "emails": data.get("emails", []),
            "error": data.get("error", "")}


# ── REST: vault / projects / tasks ────────────────────────────────────

def _scan_vault() -> dict:
    if not VAULT.is_dir():
        return {"ok": False, "error": f"Vault not found at {VAULT}"}

    projects = []
    for folder, label in BUSINESSES:
        d = VAULT / folder
        if not d.is_dir():
            continue
        files = [p for p in d.rglob("*.md") if ".obsidian" not in p.parts]
        latest = max((p.stat().st_mtime for p in files), default=0)
        projects.append({
            "name": label,
            "folder": folder,
            "notes": len(files),
            "last_touched": time.strftime("%d %b %H:%M", time.localtime(latest)) if latest else "—",
        })

    # Recent notes across the whole vault
    all_md = [p for p in VAULT.rglob("*.md") if ".obsidian" not in p.parts]
    recent = sorted(all_md, key=lambda p: p.stat().st_mtime, reverse=True)[:8]
    recent_notes = [{
        "name": p.stem,
        "path": str(p.relative_to(VAULT)),
        "modified": time.strftime("%d %b %H:%M", time.localtime(p.stat().st_mtime)),
    } for p in recent]

    # Open tasks "- [ ]" — newest-touched notes first, capped
    task_re = re.compile(r"^\s*[-*] \[ \] (.+)$", re.MULTILINE)
    tasks = []
    for p in sorted(all_md, key=lambda p: p.stat().st_mtime, reverse=True)[:60]:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for m in task_re.finditer(text):
            tasks.append({"task": m.group(1).strip()[:140], "note": p.stem})
            if len(tasks) >= 25:
                break
        if len(tasks) >= 25:
            break

    return {"ok": True, "projects": projects, "recent": recent_notes, "tasks": tasks}


@app.get("/api/vault")
async def api_vault():
    return await asyncio.to_thread(_scan_vault)


# ── REST: night shift ─────────────────────────────────────────────────

@app.get("/api/nightshift")
async def api_nightshift():
    from agent.night_shift import get_status
    return get_status()


# ── REST: send a text command to JARVIS ───────────────────────────────

@app.post("/api/command")
async def api_command(payload: dict, _auth: bool = Depends(_require_token)):
    text = (payload.get("text") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "empty"}, status_code=400)
    ok = bus.send_command(text)
    return {"ok": ok, "error": "" if ok else "JARVIS session not connected yet"}


# ── Microphone controls ───────────────────────────────────────────────

_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "api_keys.json"


@app.get("/api/mics")
async def api_mics():
    import json as _json
    import sounddevice as sd
    current = ""
    try:
        current = _json.loads(_CONFIG_PATH.read_text(encoding="utf-8")).get("mic_device_name", "")
    except Exception:
        pass
    mics = []
    try:
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0 and "MME" in sd.query_hostapis(d["hostapi"])["name"]:
                mics.append({"index": i, "name": d["name"]})
    except Exception as e:
        return {"mics": [], "current": current, "error": str(e)[:120]}
    return {"mics": mics, "current": current}


@app.post("/api/mic")
async def api_mic(payload: dict, _auth: bool = Depends(_require_token)):
    import json as _json
    name = (payload.get("name") or "").strip()
    if not name:
        return JSONResponse({"ok": False, "error": "empty name"}, status_code=400)
    try:
        cfg = _json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
        cfg["mic_device_name"] = name
        _CONFIG_PATH.write_text(_json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:120]}, status_code=500)
    if bus.mic_restart is not None:
        bus.mic_restart.set()          # mic stream reopens on the new device
    bus.publish("log", f"SYS: Microphone switched to {name}")
    return {"ok": True}


@app.post("/api/mute")
async def api_mute(payload: dict, _auth: bool = Depends(_require_token)):
    on = bool(payload.get("on"))
    if bus.mute_handler is None:
        return JSONResponse({"ok": False, "error": "JARVIS not connected"}, status_code=503)
    try:
        bus.mute_handler(on)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:120]}, status_code=500)
    bus.publish("mutestate", on)
    return {"ok": True}


# ── File drop: raw-body upload → ui.current_file ─────────────────────

_UPLOAD_DIR = Path(__file__).resolve().parent.parent / "uploads"


@app.post("/api/upload")
async def api_upload(request: Request, name: str = "dropped.bin",
                    _auth: bool = Depends(_require_token)):
    data = await request.body()
    if not data:
        return JSONResponse({"ok": False, "error": "empty file"}, status_code=400)
    if len(data) > 200 * 1024 * 1024:
        return JSONResponse({"ok": False, "error": "file too large (200MB max)"}, status_code=413)
    safe = re.sub(r"[^\w .\-()\[\]]", "_", name).strip()[-100:] or "dropped.bin"
    _UPLOAD_DIR.mkdir(exist_ok=True)
    path = _UPLOAD_DIR / safe
    path.write_bytes(data)
    if bus.upload_handler is not None:
        try:
            bus.upload_handler(str(path))
        except Exception:
            pass
    bus.publish("file", safe)
    bus.publish("log", f"FILE: {safe} ready — tell JARVIS what to do with it.")
    return {"ok": True, "name": safe}


@app.post("/api/upload/clear")
async def api_upload_clear(_auth: bool = Depends(_require_token)):
    if bus.upload_handler is not None:
        try:
            bus.upload_handler(None)
        except Exception:
            pass
    bus.publish("file", "")
    return {"ok": True}


# ── Camera: MJPEG live stream + single snapshot ───────────────────────

@app.get("/api/camera/stream")
async def camera_stream():
    from camera_feed import feed
    from starlette.responses import StreamingResponse

    if not feed.running:
        return JSONResponse({"error": "camera is off — say 'open the camera'"},
                            status_code=409)

    async def _gen():
        boundary = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
        while feed.running:
            jpg = feed.latest_jpeg()
            if jpg:
                yield boundary + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n"
            await asyncio.sleep(1 / 12)

    return StreamingResponse(_gen(),
                             media_type="multipart/x-mixed-replace; boundary=frame")


@app.get("/api/camera/snapshot")
async def camera_snapshot():
    from camera_feed import feed
    from starlette.responses import Response
    jpg = feed.latest_jpeg()
    if not jpg:
        return JSONResponse({"error": "camera is off"}, status_code=409)
    return Response(content=jpg, media_type="image/jpeg")


# ── REST: shut JARVIS down (the headless process is invisible — this is
#    the user's off switch besides saying "shut down") ─────────────────

def close_dashboard_windows():
    """Close the Brave --app window(s) showing the dashboard so shutdown
    leaves nothing behind. Only windows titled with the BARE page title are
    touched — a regular browser window (title contains 'Brave') may hold
    the Architect's other tabs and must survive."""
    try:
        import pygetwindow as gw
        for w in gw.getAllWindows():
            if _is_dashboard_title(w.title or ""):
                try:
                    w.close()
                except Exception:
                    pass
    except Exception:
        pass


def _is_dashboard_title(t: str) -> bool:
    """The Brave --app window shows the bare page title ('J.A.R.V.I.S |
    Command Deck'). A normal browser tab has '- Brave' in the title and
    must never be touched."""
    return ("Command Deck" in t or "Command Dashboard" in t) and "Brave" not in t


def _dashboard_hwnds() -> list[int]:
    import win32gui
    found = []
    def _cb(h, _):
        if win32gui.IsWindowVisible(h) and _is_dashboard_title(win32gui.GetWindowText(h) or ""):
            found.append(h)
    win32gui.EnumWindows(_cb, None)
    return found


def _monitors_main_first() -> list[dict]:
    """Same numbering as everywhere else in JARVIS: screen 1 = main display,
    screen 2 = secondary, more follow left to right."""
    import win32api
    mons = []
    for hmon, _hdc, _r in win32api.EnumDisplayMonitors():
        info = win32api.GetMonitorInfo(hmon)
        mons.append({"rect": info["Monitor"], "work": info["Work"],
                     "primary": bool(info.get("Flags", 0) & 1)})
    mons.sort(key=lambda m: (not m["primary"], m["rect"][0]))
    return mons


_SIZES = {
    "full": "full", "fullscreen": "full", "max": "full", "maximize": "full", "maximized": "full",
    "big": "large", "bigger": "large", "large": "large", "enlarge": "large",
    "normal": "normal", "medium": "normal", "default": "normal",
    "small": "small", "smaller": "small", "little": "small",
}


def place_dashboard(screen: str = "", size: str = "") -> str | None:
    """Move/resize the EXISTING dashboard window. Returns None when there is
    no window to move (caller then opens one)."""
    try:
        import win32con
        import win32gui
        hwnds = _dashboard_hwnds()
        if not hwnds:
            return None
        # A duplicate from before this fix: keep one, close the rest.
        for extra in hwnds[1:]:
            try:
                win32gui.PostMessage(extra, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass
        h = hwnds[0]
        mons = _monitors_main_first()
        if screen:
            from actions.open_app import _screen_index
            idx = min(_screen_index(screen), len(mons) - 1)
        else:
            # no screen named: stay on the monitor it is on now
            l, t, r, b = win32gui.GetWindowRect(h)
            cx, cy = (l + r) // 2, (t + b) // 2
            idx = next((i for i, m in enumerate(mons)
                        if m["rect"][0] <= cx < m["rect"][2] and m["rect"][1] <= cy < m["rect"][3]), 0)
        L, T, R, B = mons[idx]["work"]
        W, H = R - L, B - T
        kind = _SIZES.get(str(size).lower().strip(), "")
        if not kind:
            kind = "full" if win32gui.GetWindowPlacement(h)[1] == win32con.SW_SHOWMAXIMIZED else "normal"
        frac = {"large": 0.92, "normal": 0.80, "small": 0.55}.get(kind, 0.80)
        w, hh = int(W * frac), int(H * frac)
        # Restore first: a maximized window can't be moved to another monitor.
        win32gui.ShowWindow(h, win32con.SW_RESTORE)
        win32gui.SetWindowPos(h, 0, L + (W - w) // 2, T + (H - hh) // 2, w, hh,
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        if kind == "full":
            win32gui.ShowWindow(h, win32con.SW_MAXIMIZE)   # maximizes on THAT monitor
        try:
            win32gui.SetForegroundWindow(h)
        except Exception:
            pass   # Windows may refuse focus from a background process; the move still happened
        where = f"screen {idx + 1}"
        how = {"full": "full size", "large": "large", "small": "small"}.get(kind, "")
        return f"Moved myself to {where}{', ' + how if how else ''}, sir."
    except Exception as e:
        print(f"[Dashboard] place failed: {e}")
        return None


@app.post("/api/shutdown")
async def api_shutdown(_auth: bool = Depends(_require_token)):
    def _die():
        # Hard backstop: force-exit within 12s regardless of save/close.
        def _hard_kill():
            time.sleep(12)
            os._exit(0)
        threading.Thread(target=_hard_kill, daemon=True).start()
        time.sleep(0.5)   # let the HTTP response flush first
        bus.publish("shutdown", True)   # page tries window.close() itself
        time.sleep(0.5)

        def _save():
            try:
                from memory.session_history import summarize_and_save
                summarize_and_save()
            except Exception:
                pass
        t = threading.Thread(target=_save, daemon=True)
        t.start()
        t.join(timeout=10)   # never linger invisibly on a hung Gemini call
        close_dashboard_windows()
        time.sleep(0.3)
        os._exit(0)
    threading.Thread(target=_die, daemon=True).start()
    return {"ok": True}


# ── WebSocket: live event stream ──────────────────────────────────────

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    q = bus.subscribe()
    try:
        await ws.send_json(bus.snapshot())
        while True:
            msg = await q.get()
            await ws.send_json(msg)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        bus.unsubscribe(q)


# ── Background pollers (started with the server loop) ────────────────

async def _poll_loop():
    tick = 0
    while True:
        try:
            bus.publish("metrics", _metrics())
            if tick % 10 == 0:  # every ~30 s: per-minute windows + midnight reset
                from gemini_usage import USAGE
                USAGE.publish()
            if tick % 40 == 0:  # every ~2 minutes
                from actions.gmail_control import get_cached_inbox, gmail_configured
                if gmail_configured():
                    data = await asyncio.to_thread(get_cached_inbox)
                    bus.publish("emails", data.get("emails", []))
        except Exception:
            pass
        tick += 1
        await asyncio.sleep(3)


@app.on_event("startup")
async def _on_startup():
    bus.attach_loop(asyncio.get_running_loop())
    asyncio.get_running_loop().create_task(_poll_loop())


# ── Static HUD ────────────────────────────────────────────────────────

@app.get("/")
async def index():
    # Hand the page its auth token as a strict-same-site, http-only cookie.
    # The page's own fetch()/img/ws calls send it automatically (no JS change);
    # cross-site requests and other local processes never receive it.
    resp = FileResponse(STATIC_DIR / "index.html")
    resp.set_cookie("jarvis_token", _TOKEN, httponly=True,
                    samesite="strict", max_age=86400)
    # Always re-check the page, or the browser keeps showing an old HUD after an update.
    resp.headers["Cache-Control"] = "no-cache"
    return resp


class _NoCacheStatic(StaticFiles):
    """Static files that the browser must re-validate on every load (cheap on
    localhost: an unchanged file answers 304), so HUD updates show up at once."""
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", _NoCacheStatic(directory=str(STATIC_DIR)), name="static")


# ── Lifecycle helpers used by main.py ─────────────────────────────────

def start_dashboard():
    """Start the server in a daemon thread. Safe to call twice.
    Raises RuntimeError if the port is already taken — a silent bind
    failure would leave a voice-only zombie with no interface."""
    global _started
    with _start_lock:
        if _started:
            return
        import socket
        probe = socket.socket()
        try:
            probe.bind((HOST, PORT))
        except OSError:
            raise RuntimeError(f"port {PORT} is already in use by another process")
        finally:
            probe.close()
        _started = True

    _ensure_gpu_sampler()   # one GPU sampler, started only when the dashboard runs

    def _serve():
        # ASCII-only prints in here — this codebase has a documented history
        # of emoji prints killing threads on cp1252 consoles.
        try:
            config = uvicorn.Config(app, host=HOST, port=PORT, log_level="warning")
            uvicorn.Server(config).run()
        except Exception as e:
            print(f"[Dashboard] SERVER FAILED: {e}")

    threading.Thread(target=_serve, daemon=True, name="JarvisDashboard").start()
    print(f"[Dashboard] serving at http://{HOST}:{PORT}")


def open_dashboard(screen: str = "1", wait: bool = False, size: str = "") -> str:
    """Show the HUD on the chosen display (1/2/3). If the window is already
    open it is MOVED/RESIZED, never duplicated. Otherwise a Brave app window
    is opened and then placed. wait=True polls until the server answers
    (max 15s) so a slow boot doesn't open a 'connection refused' window."""
    moved = place_dashboard(screen, size)
    if moved:
        return moved
    url = f"http://{HOST}:{PORT}"
    if wait:
        import socket
        for _ in range(30):
            try:
                with socket.create_connection((HOST, PORT), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.5)
    x = y = 60
    try:
        import mss
        monitors = mss.mss().monitors  # [0]=virtual, [1..]=physical
        idx = max(1, min(int(screen or 1), len(monitors) - 1))
        mon = monitors[idx]
        x, y = mon["left"] + 60, mon["top"] + 60
    except Exception:
        pass

    brave_candidates = [
        Path(r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"),
        Path(r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe"),
        Path.home() / r"AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe",
    ]
    import shutil as _sh
    import subprocess
    exe = next((str(p) for p in brave_candidates if p.exists()), None) or _sh.which("brave")
    try:
        if exe:
            subprocess.Popen([exe, f"--app={url}", f"--window-position={x},{y}",
                              "--window-size=1500,920"])
            # Brave ignores --window-position when it is already running, so
            # place the new window ourselves once it shows up.
            for _ in range(20):
                time.sleep(0.5)
                if _dashboard_hwnds():
                    time.sleep(0.8)          # let Brave finish its own restore first
                    placed = place_dashboard(screen or "1", size)
                    if placed:
                        return placed.replace("Moved myself", "Dashboard is up")
                    break
        else:
            import webbrowser
            webbrowser.open(url)
        return f"Dashboard is up on screen {screen}, sir."
    except Exception as e:
        return f"I couldn't open the dashboard window, sir: {str(e)[:120]}"
