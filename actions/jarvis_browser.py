"""JARVIS's own browser window.

A dedicated Brave instance with its OWN profile, separate from the
Architect's everyday Brave (own tabs, logins, history and cookies). It is
started as a normal detached process, so it keeps running across JARVIS
restarts, and is driven through the Chrome DevTools HTTP endpoints on
127.0.0.1 (no Playwright needed for tabs and windows; browser_control
attaches Playwright to the same port for in-page clicking/typing).

Tab memory lives in memory/browser_tabs.json:
  sessions : one entry per launch of the window (newest first), kept fresh
             by a background keeper, so "restore my tabs" brings back what
             was open last time
  sets     : named tab groups ("save these tabs as research")
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, quote_plus, urlencode, urlparse

PORT        = 9333
ENDPOINT    = f"http://127.0.0.1:{PORT}"
PROFILE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "JARVIS" / "BraveProfile"


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


TABS_FILE = _base_dir() / "memory" / "browser_tabs.json"

_MAX_SESSIONS = 6
_MAX_RESTORE  = 25
_INTERNAL = ("chrome://", "brave://", "devtools://", "chrome-extension://",
             "chrome-untrusted://", "chrome-search://", "about:", "edge://")
_BLANK    = ("about:blank", "chrome://newtab", "brave://newtab",
             "chrome://new-tab-page", "chrome-search://local-ntp")

_lock          = threading.RLock()
_last_listing: list[str] = []    # tab ids in the order JARVIS last read them out
_extra_args:   list[str] = []    # extra Brave flags (tests use --headless=new)

# Never send localhost traffic through a system proxy.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ── DevTools HTTP ─────────────────────────────────────────────────────

def _cdp(path: str, method: str = "GET", timeout: float = 3.0):
    req = urllib.request.Request(ENDPOINT + path, method=method)
    with _opener.open(req, timeout=timeout) as r:
        body = r.read().decode("utf-8", "replace")
    try:
        return json.loads(body)
    except ValueError:
        return body


def is_running() -> bool:
    try:
        _cdp("/json/version", timeout=0.8)
        return True
    except Exception:
        return False


def _is_internal(url: str) -> bool:
    return (url or "").lower().startswith(_INTERNAL)


def _is_blank(url: str) -> bool:
    u = (url or "").lower()
    return not u or u.startswith(_BLANK)


def _pages(include_internal: bool = False) -> list[dict]:
    """Open tabs, most recently used first (DevTools sorts by activity)."""
    try:
        targets = _cdp("/json/list")
    except Exception:
        return []
    out = []
    for t in targets if isinstance(targets, list) else []:
        if t.get("type") != "page":
            continue
        if not include_internal and _is_internal(t.get("url", "")):
            continue
        out.append(t)
    return out


def current_tab() -> dict | None:
    pages = _pages()
    return pages[0] if pages else None


def _new_tab(url: str) -> None:
    path = "/json/new?" + quote(url, safe="")
    try:
        _cdp(path, method="PUT")
    except urllib.error.HTTPError as e:
        if e.code != 405:
            raise
        _cdp(path)   # older Chromium only accepted GET


def _close_target(tid: str) -> None:
    try:
        _cdp(f"/json/close/{tid}")
    except Exception:
        pass


def _activate(tid: str) -> None:
    _cdp(f"/json/activate/{tid}")


# ── URL helpers ───────────────────────────────────────────────────────

def _to_url(text: str) -> str:
    """'gmail' -> gmail.com, 'bbc.co.uk' -> https://bbc.co.uk,
    'best pizza near me' -> a Google search. Full URLs pass through."""
    t = (text or "").strip()
    if not t:
        return ""
    if "://" in t or t.lower().startswith(("about:", "brave://", "chrome://")):
        return t
    if t.lower().startswith(("localhost", "127.0.0.1")):
        return "http://" + t
    if " " in t:
        return "https://www.google.com/search?q=" + quote_plus(t)
    if "." not in t:
        t += ".com"
    return "https://" + t


def maps_url(query: str = "", origin: str = "", destination: str = "",
             mode: str = "") -> str:
    if destination:
        q = {"api": "1", "destination": destination}
        if origin:
            q["origin"] = origin
        m = (mode or "").lower().strip()
        if m in ("driving", "walking", "bicycling", "transit"):
            q["travelmode"] = m
        return "https://www.google.com/maps/dir/?" + urlencode(q)
    if query:
        return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(query)
    return "https://www.google.com/maps"


def _short(url: str) -> str:
    try:
        host = urlparse(url).netloc.replace("www.", "")
        return host or url[:60]
    except Exception:
        return url[:60]


# ── Window handling (Windows) ─────────────────────────────────────────

def _browser_pids() -> set[int]:
    """PIDs of the Brave BROWSER process(es) running on JARVIS's profile
    (renderers carry --type=..., the browser process does not)."""
    try:
        import psutil
    except ImportError:
        return set()
    prof = str(PROFILE_DIR).lower()
    pids = set()
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if (p.info["name"] or "").lower() not in ("brave.exe", "brave"):
                continue
            cl = " ".join(p.info["cmdline"] or []).lower()
        except Exception:
            continue
        if prof in cl and "--type=" not in cl:
            pids.add(p.pid)
    return pids


def _windows() -> list[int]:
    """JARVIS's browser windows, topmost first. Never the Architect's own
    Brave: windows are matched by owning process, not by title."""
    try:
        import win32gui
        import win32process
    except ImportError:
        return []
    pids = _browser_pids()
    if not pids:
        return []
    found: list[int] = []

    def _cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd) or not win32gui.GetWindowText(hwnd):
                return
            if win32gui.GetClassName(hwnd) != "Chrome_WidgetWin_1":
                return
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid in pids:
                found.append(hwnd)
        except Exception:
            pass

    win32gui.EnumWindows(_cb, None)
    return found


def _wait_windows(timeout: float) -> list[int]:
    t0 = time.time()
    while True:
        hwnds = _windows()
        if hwnds or time.time() - t0 >= timeout:
            return hwnds
        time.sleep(0.3)


def _bring_front(hwnd: int) -> None:
    try:
        import win32api
        import win32con
        import win32gui
    except ImportError:
        return
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        # Windows blocks background processes from taking focus; a
        # synthetic Alt tap is the standard way to be allowed to.
        try:
            win32api.keybd_event(0x12, 0, 0, 0)
            win32api.keybd_event(0x12, 0, 2, 0)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass


def _place(hwnd: int, screen: str) -> int | None:
    """Move the window onto a display (1 = main laptop screen, 2 = the
    secondary) and maximise it there. Returns the 0-based index used."""
    try:
        import win32con
        import win32gui
        from actions.open_app import get_monitors, _screen_index
        mons = get_monitors()
        idx = _screen_index(screen)
        if idx >= len(mons):
            return None
        L, T, R, B = mons[idx]["rect"]
        w, h = int((R - L) * 0.8), int((B - T) * 0.8)
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetWindowPos(hwnd, 0, L + (R - L - w) // 2, T + (B - T - h) // 2, w, h,
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        return idx
    except Exception as e:
        print(f"[JarvisBrowser] place failed: {e}")
        return None


def _show(screen: str | None = None, wait: float = 0.0) -> bool:
    hwnds = _wait_windows(wait) if wait else _windows()
    if not hwnds:
        return False
    if screen:
        _place(hwnds[0], screen)
    _bring_front(hwnds[0])
    return True


# ── Launch ────────────────────────────────────────────────────────────

def _wait_gone(timeout: float, kill: bool = True) -> None:
    """Wait for JARVIS's Brave process to finish exiting; kill leftovers.
    A launch while the old one is still shutting down gets handed to the
    dying instance (same profile) and is lost."""
    t0 = time.time()
    while _browser_pids() and time.time() - t0 < timeout:
        time.sleep(0.25)
    left = _browser_pids()
    if left and kill:
        try:
            import psutil
            procs = [psutil.Process(pid) for pid in left]
            for p in procs:
                p.kill()
            psutil.wait_procs(procs, timeout=3)
        except Exception:
            pass


def _launch(urls: list[str], screen: str | None = None) -> None:
    from actions.open_app import find_brave
    brave = find_brave()
    if not brave:
        raise RuntimeError("Brave is not installed")
    _wait_gone(6)   # port is closed but the process may still be exiting
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    # Start with ONE page; the rest are added as tabs once the port answers
    # (several start-up URLs is not supported in every Brave mode).
    args = [brave, f"--user-data-dir={PROFILE_DIR}",
            f"--remote-debugging-port={PORT}",
            "--no-first-run", "--no-default-browser-check", *_extra_args, *urls[:1]]
    flags = 0
    if os.name == "nt":
        # Detached: the window must outlive JARVIS restarts and shutdowns.
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    for _ in range(50):
        if is_running():
            break
        time.sleep(0.3)
    else:
        raise RuntimeError("Brave started but never answered on its control port")
    if len(urls) > 1:
        for u in urls[1:]:
            try:
                _new_tab(u)
            except Exception:
                pass
        # Leave the first (most recently used) page in front.
        for p in _pages():
            if p.get("url") == urls[0]:
                try:
                    _activate(p["id"])
                except Exception:
                    pass
                break
    _new_session()
    print(f"[JarvisBrowser] launched ({len(urls)} tab(s))")


def ensure_running(screen: str | None = None) -> bool:
    """Start JARVIS's browser if it isn't up. True if it was just launched."""
    with _lock:
        if is_running():
            return False
        _launch([], screen)
    _show(screen, wait=8)
    return True


# ── Tab memory ────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _load() -> dict:
    try:
        data = json.loads(TABS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    data.setdefault("sessions", [])
    data.setdefault("sets", {})
    return data


def _store(data: dict) -> None:
    TABS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TABS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, TABS_FILE)


def _new_session() -> None:
    with _lock:
        data = _load()
        # Drop sessions that never got a tab, then start the new one.
        data["sessions"] = [s for s in data["sessions"] if s.get("tabs")]
        data["sessions"].insert(0, {"started": _now(), "saved": _now(), "tabs": []})
        data["sessions"] = data["sessions"][:_MAX_SESSIONS]
        _store(data)


def _tab_records(pages: list[dict]) -> list[dict]:
    return [{"title": (p.get("title") or "")[:120], "url": p["url"]}
            for p in pages if not _is_internal(p.get("url", ""))][:50]


def snapshot() -> bool:
    """Record the live tabs into the current session. True if anything
    changed. An empty/closed browser never overwrites the last real state."""
    tabs = _tab_records(_pages())
    if not tabs:
        return False
    with _lock:
        data = _load()
        if not data["sessions"]:
            data["sessions"].insert(0, {"started": _now(), "saved": _now(), "tabs": []})
        cur = data["sessions"][0]
        if cur.get("tabs") == tabs:
            return False
        cur["tabs"] = tabs
        cur["saved"] = _now()
        _store(data)
    return True


def _snapshot_later(delay: float = 4.0) -> None:
    def _run():
        time.sleep(delay)   # let titles load first
        try:
            snapshot()
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


_keeper_started = False


def start_tab_keeper(interval: float = 20.0) -> None:
    """Background thread that keeps the current session's tab list fresh,
    including tabs the Architect opens by hand. Safe to call twice."""
    global _keeper_started
    if _keeper_started:
        return
    _keeper_started = True

    def _loop():
        while True:
            try:
                if is_running():
                    snapshot()
            except Exception:
                pass
            time.sleep(interval)

    threading.Thread(target=_loop, daemon=True, name="JarvisTabKeeper").start()


# ── Public actions ────────────────────────────────────────────────────

def open_url(target: str, screen: str | None = None, focus: bool = True,
             replace: str | tuple = ()) -> str:
    """Open a page as a new tab in JARVIS's window (launching it if needed).
    replace: URL fragment(s) whose existing tabs are closed afterwards, so a
    new map replaces the old map and a new video stops the old one."""
    url = _to_url(target)
    if not url:
        return "No address given."
    if isinstance(replace, str):
        replace = (replace,) if replace else ()
    with _lock:
        fresh = not is_running()
        if fresh:
            _launch([url])
        else:
            before = _pages(include_internal=True)
            _new_tab(url)
            for p in before:
                u = p.get("url", "")
                if _is_blank(u) or any(r in u for r in replace):
                    _close_target(p["id"])
    if focus or screen:
        _show(screen, wait=8 if fresh else 1.5)
    _snapshot_later()
    return f"Opened {_short(url)} in my browser window."


def show_map(query: str = "", origin: str = "", destination: str = "",
             mode: str = "", screen: str | None = None) -> str:
    url = maps_url(query, origin, destination, mode)
    open_url(url, screen=screen, replace="google.com/maps")
    if destination:
        return f"Directions to {destination} are up in my browser window."
    if query:
        return f"Map of {query} is up in my browser window."
    return "Google Maps is open in my browser window."


def list_tabs() -> str:
    global _last_listing
    if not is_running():
        return "My browser window isn't open right now."
    pages = _pages()
    if not pages:
        return "My browser window is open with no pages loaded."
    _last_listing = [p["id"] for p in pages]
    lines = []
    for i, p in enumerate(pages, 1):
        title = (p.get("title") or _short(p.get("url", "")))[:70]
        mark = "  (current)" if i == 1 else ""
        lines.append(f"{i}. {title} [{_short(p.get('url', ''))}]{mark}")
    return f"{len(pages)} tab(s) open:\n" + "\n".join(lines)


def _resolve_tab(tab) -> dict | None:
    pages = _pages()
    if not pages:
        return None
    s = str(tab or "").strip().lower()
    if not s or s in ("current", "this", "active", "this one"):
        return pages[0]
    if s in ("last", "previous", "other"):
        return pages[1] if len(pages) > 1 else pages[0]
    if s.isdigit():
        i = int(s) - 1
        if 0 <= i < len(_last_listing):
            for p in pages:
                if p["id"] == _last_listing[i]:
                    return p
        return pages[i] if 0 <= i < len(pages) else None
    words = [w for w in s.replace("tab", " ").split() if len(w) > 1] or [s]
    best, best_score = None, 0
    for p in pages:   # most recent first, so ties go to the newer tab
        hay = f"{p.get('title', '')} {p.get('url', '')}".lower()
        score = sum(1 for w in words if w in hay)
        if score > best_score:
            best, best_score = p, score
    return best


def switch_tab(tab) -> str:
    if not is_running():
        return "My browser window isn't open right now."
    p = _resolve_tab(tab)
    if not p:
        return f"I don't see a tab matching '{tab}'."
    _activate(p["id"])
    time.sleep(0.25)
    _show()
    return f"Switched to {(p.get('title') or _short(p['url']))[:70]}."


def focus_tab_matching(fragment: str) -> bool:
    """Bring the most recent tab whose URL contains fragment to the front
    (used by YouTube control when the video sits in a background tab)."""
    if not is_running():
        return False
    for p in _pages():
        if fragment in p.get("url", ""):
            _activate(p["id"])
            time.sleep(0.3)
            _show()
            return True
    return False


def close_tab(tab=None) -> str:
    if not is_running():
        return "My browser window isn't open right now."
    p = _resolve_tab(tab)
    if not p:
        return f"I don't see a tab matching '{tab}'."
    _close_target(p["id"])
    _snapshot_later(1.0)
    return f"Closed {(p.get('title') or _short(p['url']))[:70]}."


def show_window(screen: str | None = None) -> str:
    """Bring JARVIS's window up. If it isn't running, reopen it with the
    tabs from last time (that is the tab memory doing its job)."""
    if is_running():
        if _show(screen):
            return "My browser window is up" + (f" on screen {screen}." if screen else ".")
        return "My browser is running but I couldn't bring its window forward."
    return restore_tabs(screen=screen)


def restore_tabs(screen: str | None = None) -> str:
    data = _load()
    running = is_running()
    if running:
        # sessions[0] is the window being recorded right now; restore the
        # one before it, minus anything already open.
        src = next((s for s in data["sessions"][1:] if s.get("tabs")), None)
    else:
        src = next((s for s in data["sessions"] if s.get("tabs")), None)
    if not src:
        if not running:
            ensure_running(screen)
            return "Opened my browser window. There were no saved tabs to bring back."
        return "I have no earlier tabs remembered to restore."
    urls = [t["url"] for t in src["tabs"]][:_MAX_RESTORE]
    with _lock:
        if not running:
            _launch(urls)
        else:
            open_now = {p.get("url") for p in _pages()}
            for u in reversed([u for u in urls if u not in open_now]):
                _new_tab(u)
    _show(screen, wait=8 if not running else 1.5)
    _snapshot_later()
    return f"Restored {len(urls)} tab(s) from {src.get('saved', 'last time')}."


def save_tabs(name: str) -> str:
    name = (name or "").strip().lower()
    if not name:
        return "What should I call this group of tabs?"
    tabs = _tab_records(_pages())
    if not tabs:
        return "There are no open tabs to save."
    with _lock:
        data = _load()
        data["sets"][name] = {"saved": _now(), "tabs": tabs}
        _store(data)
    return f"Saved {len(tabs)} tab(s) as '{name}'."


def _match_set(data: dict, name: str) -> str | None:
    n = (name or "").strip().lower()
    if not n:
        return None
    if n in data["sets"]:
        return n
    for k in data["sets"]:
        if n in k or k in n:
            return k
    return None


def open_saved_tabs(name: str, screen: str | None = None) -> str:
    data = _load()
    key = _match_set(data, name)
    if not key:
        names = ", ".join(sorted(data["sets"])) or "none yet"
        return f"I have no tab group called '{name}'. Saved groups: {names}."
    urls = [t["url"] for t in data["sets"][key]["tabs"]][:_MAX_RESTORE]
    with _lock:
        if not is_running():
            _launch(urls)
            fresh = True
        else:
            fresh = False
            open_now = {p.get("url") for p in _pages()}
            for u in reversed([u for u in urls if u not in open_now]):
                _new_tab(u)
    _show(screen, wait=8 if fresh else 1.5)
    _snapshot_later()
    return f"Opened your '{key}' tabs ({len(urls)})."


def saved_tabs() -> str:
    data = _load()
    parts = []
    if data["sets"]:
        parts.append("Saved groups: " + ", ".join(
            f"{k} ({len(v.get('tabs', []))} tabs)" for k, v in sorted(data["sets"].items())))
    sessions = [s for s in data["sessions"] if s.get("tabs")]
    if is_running() and sessions and sessions[0] is data["sessions"][0]:
        sessions = sessions[1:]   # skip the live window
    if sessions:
        s = sessions[0]
        titles = "; ".join((t.get("title") or _short(t["url"]))[:50] for t in s["tabs"][:10])
        parts.append(f"Last session ({s.get('saved', '?')}, {len(s['tabs'])} tabs): {titles}")
    return "\n".join(parts) or "I have no tabs remembered yet."


def close_window() -> str:
    if not is_running():
        return "My browser window isn't open."
    snapshot()
    n = len(_tab_records(_pages()))
    try:
        import win32con
        import win32gui
        for hwnd in _windows():
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    except Exception:
        pass
    _wait_gone(6)   # graceful first; force only if it hangs (e.g. a dialog)
    return f"Closed my browser window. I've remembered its {n} tab(s) for next time."
