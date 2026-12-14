"""JARVIS's map window.

A dedicated, chrome-less Google Maps window (Brave in app mode, its own
profile and control port) that JARVIS drives entirely by voice:

  open X / directions to X  -> the SAME window jumps there, size kept
  zoom in/out, pan north/south/east/west, satellite / map / terrain
  fullscreen, exit fullscreen, maximize, normal size, minimize,
  left half / right half, small / medium / large / N percent,
  move to screen 1 / 2, show, close, "what am I looking at"

Everything goes through the Chrome DevTools Protocol on 127.0.0.1 only:
Page.navigate for places, Input events for zoom/pan (so the place panel and
pin stay), Browser.setWindowBounds for window size/state.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote_plus, unquote_plus, urlencode

PORT = 9334
ENDPOINT = f"http://127.0.0.1:{PORT}"
PROFILE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "JARVIS" / "MapProfile"
STATE_FILE = Path(__file__).resolve().parent.parent / "memory" / "map_window.json"

_lock = threading.RLock()
_ids = itertools.count(1)
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ── DevTools plumbing ───────────────────────────────────────────────────

def _http(path: str, timeout: float = 2.0):
    with _opener.open(ENDPOINT + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def is_running() -> bool:
    try:
        _http("/json/version", timeout=0.8)
        return True
    except Exception:
        return False


def _page() -> dict | None:
    try:
        for t in _http("/json/list"):
            if t.get("type") == "page" and not t.get("url", "").startswith(("devtools://", "chrome-extension://")):
                return t
    except Exception:
        pass
    return None


def _call(ws_url: str, method: str, params: dict | None = None, timeout: float = 8.0) -> dict:
    from websockets.sync.client import connect
    mid = next(_ids)
    with connect(ws_url, open_timeout=timeout, max_size=None) as ws:
        ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        t0 = time.time()
        while time.time() - t0 < timeout:
            msg = json.loads(ws.recv(timeout=timeout))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", str(msg["error"])))
                return msg.get("result", {})
    raise TimeoutError(method)


def _page_call(method: str, params: dict | None = None) -> dict:
    p = _page()
    if not p:
        raise RuntimeError("map window has no page")
    return _call(p["webSocketDebuggerUrl"], method, params)


def _page_calls(calls: list[tuple[str, dict]]) -> None:
    """Several page commands over one connection (smooth drags/zooms)."""
    from websockets.sync.client import connect
    p = _page()
    if not p:
        raise RuntimeError("map window has no page")
    with connect(p["webSocketDebuggerUrl"], open_timeout=8, max_size=None) as ws:
        for method, params in calls:
            if method == "sleep":
                time.sleep(params["s"])
                continue
            mid = next(_ids)
            ws.send(json.dumps({"id": mid, "method": method, "params": params}))
            while True:
                msg = json.loads(ws.recv(timeout=8))
                if msg.get("id") == mid:
                    break


def _browser_call(method: str, params: dict | None = None) -> dict:
    return _call(_http("/json/version")["webSocketDebuggerUrl"], method, params)


def _window_id() -> int:
    p = _page()
    return _browser_call("Browser.getWindowForTarget", {"targetId": p["id"]})["windowId"]


def _js(expr: str):
    r = _page_call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
    return r.get("result", {}).get("value")


# ── URLs ────────────────────────────────────────────────────────────────

def place_url(query: str) -> str:
    return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(query)


def directions_url(destination: str, origin: str = "", mode: str = "") -> str:
    q = {"api": "1", "destination": destination}
    if origin:
        q["origin"] = origin
    m = (mode or "").lower().strip()
    m = {"car": "driving", "drive": "driving", "walk": "walking", "foot": "walking",
         "bike": "bicycling", "cycling": "bicycling", "bus": "transit", "train": "transit",
         "public transport": "transit"}.get(m, m)
    if m in ("driving", "walking", "bicycling", "transit"):
        q["travelmode"] = m
    return "https://www.google.com/maps/dir/?" + urlencode(q)


def _view() -> tuple[float, float, float] | None:
    """(lat, lng, zoom) from the live URL, e.g. /@16.05,108.24,15z or ,850m."""
    p = _page()
    url = unquote_plus((p or {}).get("url", ""))
    m = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+),(\d+(?:\.\d+)?)([zm])", url)
    if not m:   # our own satellite/roadmap link before Maps rewrites it
        a = re.search(r"center=(-?\d+\.\d+),(-?\d+\.\d+).*?zoom=(\d+)", url)
        return (float(a.group(1)), float(a.group(2)), float(a.group(3))) if a else None
    lat, lng, v, unit = float(m.group(1)), float(m.group(2)), float(m.group(3)), m.group(4)
    if unit == "m":   # satellite URLs give metres of view height instead of a zoom level
        import math
        v = max(3.0, min(21.0, math.log2(35200000 / max(v, 1))))
    return lat, lng, v


# ── Window (Windows) ────────────────────────────────────────────────────

def _monitors() -> list[dict]:
    try:
        from actions.open_app import get_monitors
        return get_monitors()
    except Exception:
        return []


def _work_rect(screen: str | None = None) -> tuple[int, int, int, int]:
    mons = _monitors()
    idx = 0
    if screen:
        try:
            from actions.open_app import _screen_index
            idx = _screen_index(str(screen))
        except Exception:
            idx = 0
    if not mons:
        return 0, 0, 1920, 1080
    mon = mons[min(idx, len(mons) - 1)]
    return tuple(mon.get("work") or mon["rect"])


def _current_screen_rect() -> tuple[int, int, int, int]:
    """Usable area (minus taskbar) of the monitor the window is on, in the
    browser's own units: matches Browser.setWindowBounds at any display scaling."""
    v = _js("[screen.availLeft||0, screen.availTop||0, screen.availWidth, screen.availHeight]")
    if v and v[2]:
        L, T, W, H = (int(x) for x in v)
        return L, T, L + W, T + H
    return 0, 0, 1280, 800


def _hwnd() -> int | None:
    try:
        import psutil
        import win32gui
        import win32process
        prof = str(PROFILE_DIR).lower()
        pids = {p.pid for p in psutil.process_iter(["name", "cmdline"])
                if (p.info["name"] or "").lower() == "brave.exe"
                and prof in " ".join(p.info["cmdline"] or []).lower()}
        found = []

        def cb(h, _):
            if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "Chrome_WidgetWin_1":
                if win32process.GetWindowThreadProcessId(h)[1] in pids and win32gui.GetWindowText(h):
                    found.append(h)
        win32gui.EnumWindows(cb, None)
        return found[0] if found else None
    except Exception:
        return None


def _set_state(state: str) -> None:
    wid = _window_id()
    if state != "normal":
        # leaving fullscreen/maximized straight into another state is refused; normalise first
        try:
            _browser_call("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
        except Exception:
            pass
    _browser_call("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": state}})


def _set_rect(L: int, T: int, W: int, H: int) -> None:
    wid = _window_id()
    _browser_call("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
    _browser_call("Browser.setWindowBounds", {"windowId": wid, "bounds": {
        "left": int(L), "top": int(T), "width": int(W), "height": int(H)}})
    _remember_rect()


def _remember_rect() -> None:
    try:
        b = _browser_call("Browser.getWindowBounds", {"windowId": _window_id()})["bounds"]
        if b.get("windowState") == "normal":
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(json.dumps({k: b[k] for k in ("left", "top", "width", "height")}), encoding="utf-8")
    except Exception:
        pass


def _bring_front() -> None:
    try:
        _page_call("Page.bringToFront")
    except Exception:
        pass
    try:
        import win32api
        import win32con
        import win32gui
        h = _hwnd()
        if h:
            if win32gui.IsIconic(h):
                win32gui.ShowWindow(h, win32con.SW_RESTORE)
            try:
                win32gui.SetForegroundWindow(h)
            except Exception:
                win32api.keybd_event(0x12, 0, 0, 0)
                win32api.keybd_event(0x12, 0, 2, 0)
                win32gui.SetForegroundWindow(h)
    except Exception:
        pass


# ── Launch / navigate ───────────────────────────────────────────────────

def _launch(url: str, screen: str | None = None) -> None:
    from actions.open_app import find_brave
    brave = find_brave()
    if not brave:
        raise RuntimeError("Brave is not installed")
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    args = [brave, f"--user-data-dir={PROFILE_DIR}", f"--remote-debugging-port={PORT}",
            "--no-first-run", "--no-default-browser-check", f"--app={url}"]
    flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    for _ in range(60):
        if is_running() and _page():
            break
        time.sleep(0.25)
    else:
        raise RuntimeError("the map window did not start")
    time.sleep(0.4)
    if screen:
        move_to_screen(screen)
        return
    try:   # same size and place as last time, else 70% centred on this screen
        s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        rect = (s["left"], s["top"], s["width"], s["height"])
        if s["width"] < 500 or s["height"] < 350:
            raise ValueError("too small to be useful")
    except Exception:
        L, T, R, B = _current_screen_rect()
        W, H = int((R - L) * 0.7), int((B - T) * 0.78)
        rect = (L + (R - L - W) // 2, T + (B - T - H) // 2, W, H)
    # Brave restores its own remembered state a moment after start-up, so check and re-apply
    for _ in range(4):
        _set_rect(*rect)
        time.sleep(0.5)
        try:
            b = _browser_call("Browser.getWindowBounds", {"windowId": _window_id()})["bounds"]
            if b.get("windowState") == "normal":
                break
        except Exception:
            break


def _go(url: str, screen: str | None = None) -> None:
    with _lock:
        if not is_running():
            _launch(url, screen)
        else:
            _page_call("Page.navigate", {"url": url})
            if screen:
                move_to_screen(screen)
    _bring_front()


def _wait_settled(timeout: float = 6.0) -> dict | None:
    """Wait until Maps has turned the search into a place/@ URL."""
    t0 = time.time()
    p = None
    while time.time() - t0 < timeout:
        p = _page()
        if p and "/@" in p.get("url", ""):
            break
        time.sleep(0.3)
    return p


# ── Public actions ──────────────────────────────────────────────────────

def show_place(query: str, screen: str | None = None) -> str:
    query = (query or "").strip()
    if not query:
        return "Which place should I show?"
    _go(place_url(query), screen)
    _wait_settled(5)
    return f"The map is on {query}."


def show_directions(destination: str, origin: str = "", mode: str = "", screen: str | None = None) -> str:
    if not destination:
        return "Directions to where?"
    url = directions_url(destination, origin, mode)
    _go(url, screen)
    m = re.search(r"travelmode=(\w+)", url)
    how = {"driving": " by car", "walking": " on foot", "bicycling": " by bike",
           "transit": " by public transport"}.get(m.group(1), "") if m else ""
    return f"Directions to {destination}{' from ' + origin if origin else ''}{how} are on the map."


def _map_point() -> tuple[float, float]:
    """Middle of the part of the map you can actually see (right of the side panel)."""
    v = _js("(()=>{const p=document.querySelector('div[role=\"main\"]');"
            "const r=p?p.getBoundingClientRect():null;"
            "return [innerWidth, innerHeight, (r && r.left<40 && r.width<innerWidth*0.6)? r.right : 0];})()") or [1200, 800, 0]
    w, h, panel = v
    return (panel + w) / 2, h / 2


def zoom(levels: int) -> str:
    if not is_running():
        return "The map window isn't open."
    levels = max(-8, min(8, int(levels or 1)))
    word = "in" if levels > 0 else "out"
    before = _stable_view()
    x, y = _map_point()
    calls = []
    for _ in range(abs(levels)):
        calls.append(("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y,
                                                   "deltaX": 0, "deltaY": -240 if levels > 0 else 240}))
        calls.append(("sleep", {"s": 0.35}))
    _page_calls(calls)
    after = _stable_view()
    if before:
        target = max(2.0, min(21.0, round(before[2]) + levels))
        moved_right_way = after and (after[2] - before[2]) * levels >= 0.5 * abs(levels)
        if not moved_right_way:
            # the wheel missed (panel under the cursor, page busy): jump there by address instead
            lat, lng = (after or before)[:2]
            sat = "!1e3" in (_page() or {}).get("url", "")
            _page_call("Page.navigate", {"url": f"https://www.google.com/maps/@{lat:.7f},{lng:.7f},{target:.2f}z"
                                                + ("/data=!3m1!1e3" if sat else "")})
            after = _stable_view()
        if after:
            return f"Zoomed {word} (level {before[2]:.0f} to {after[2]:.0f})."
    return f"Zoomed {word}."


def _stable_view(timeout: float = 3.0):
    """Maps rewrites its address lazily, so read the view until two reads agree."""
    t0, last = time.time(), None
    while time.time() - t0 < timeout:
        v = _view()
        if v and last and all(abs(a - b) < 1e-6 for a, b in zip(v, last)):
            return v
        last = v
        time.sleep(0.4)
    return last


def pan(direction: str, amount: str = "") -> str:
    if not is_running():
        return "The map window isn't open."
    d = (direction or "").lower()
    frac = {"little": 0.15, "bit": 0.15, "slightly": 0.15, "lot": 0.6, "far": 0.6, "much": 0.6}
    f = next((v for k, v in frac.items() if k in (amount or "").lower()), 0.35)
    w, h = _js("[innerWidth, innerHeight]") or [1200, 800]
    dx = dy = 0
    # dragging the map moves it the opposite way to the direction you look
    if "north" in d or d in ("up",):
        dy = h * f
    if "south" in d or d in ("down",):
        dy = -h * f
    if "east" in d or d in ("right",):
        dx = -w * f
    if "west" in d or d in ("left",):
        dx = w * f
    if not dx and not dy:
        return "Which way: north, south, east or west?"
    x0, y0 = _map_point()
    steps = 12
    calls = [("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x0, "y": y0}),
             ("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x0, "y": y0, "button": "left", "clickCount": 1})]
    for i in range(1, steps + 1):
        calls.append(("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x0 + dx * i / steps,
                                                   "y": y0 + dy * i / steps, "button": "left", "buttons": 1}))
        calls.append(("sleep", {"s": 0.015}))
    calls.append(("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x0 + dx, "y": y0 + dy,
                                               "button": "left", "clickCount": 1}))
    before = _view()
    _page_calls(calls)
    for _ in range(6):   # did the map follow the drag?
        time.sleep(0.25)
        after = _view()
        if before and after and (abs(after[0] - before[0]) > 1e-6 or abs(after[1] - before[1]) > 1e-6):
            return f"Moved the map {direction}."
    if not before:
        return "I can't read where the map is yet; try again in a second."
    # The drag landed on the info panel (small window). Move by coordinates
    # instead: same zoom and map/satellite style, new centre.
    import math
    lat, lng, z = before
    deg_per_px = 360 / (256 * 2 ** z)
    nlat = lat + dy * deg_per_px * math.cos(math.radians(lat))
    nlng = lng - dx * deg_per_px
    sat = "!1e3" in (_page() or {}).get("url", "")
    url = f"https://www.google.com/maps/@{nlat:.7f},{nlng:.7f},{z:.2f}z" + ("/data=!3m1!1e3" if sat else "")
    _page_call("Page.navigate", {"url": url})
    return f"Moved the map {direction}."


def basemap(kind: str) -> str:
    """satellite / map (roadmap) / terrain, keeping the same spot and zoom."""
    if not is_running():
        return "The map window isn't open."
    v = _view()
    if not v:
        time.sleep(1.0)
        v = _view()
    if not v:
        return "I can't read where the map is yet; try again in a second."
    k = (kind or "").lower()
    base = "satellite" if ("sat" in k or "aerial" in k or "photo" in k) else "terrain" if "terrain" in k else "roadmap"
    lat, lng, z = v
    url = ("https://www.google.com/maps/@?" +
           urlencode({"api": "1", "map_action": "map", "center": f"{lat},{lng}", "zoom": int(round(z)), "basemap": base}))
    _page_call("Page.navigate", {"url": url})
    return {"satellite": "Satellite view.", "terrain": "Terrain view.", "roadmap": "Normal map view."}[base]


def window(cmd: str, value: str = "") -> str:
    if not is_running():
        return "The map window isn't open."
    c = (cmd or "").lower().replace(" ", "_").replace("-", "_")
    if c in ("fullscreen", "full_screen"):
        _set_state("fullscreen"); _bring_front(); return "Map is fullscreen."
    if c in ("exit_fullscreen", "unfullscreen", "normal", "restore", "windowed"):
        _set_state("normal"); _bring_front(); return "Map is back to a normal window."
    if c in ("maximize", "maximise", "max"):
        _set_state("maximized"); _bring_front(); return "Map is maximized."
    if c in ("minimize", "minimise", "hide"):
        _set_state("minimized"); return "Map minimized."
    if c in ("show", "front", "bring_back", "open"):
        _set_state("normal") if _browser_call("Browser.getWindowBounds", {"windowId": _window_id()})["bounds"].get("windowState") == "minimized" else None
        _bring_front(); return "Here's the map."
    L, T, R, B = _current_screen_rect()
    W, H = R - L, B - T
    if c in ("left_half", "left", "snap_left"):
        _set_rect(L, T, W // 2, H); _bring_front(); return "Map on the left half."
    if c in ("right_half", "right", "snap_right"):
        _set_rect(L + W // 2, T, W - W // 2, H); _bring_front(); return "Map on the right half."
    if c in ("top_half", "bottom_half"):
        _set_rect(L, T if c == "top_half" else T + H // 2, W, H // 2); _bring_front(); return "Done."
    if c in ("corner", "small", "medium", "large", "size", "resize", "bigger", "smaller"):
        v = (value or c).lower()
        if c in ("bigger", "smaller"):
            b = _browser_call("Browser.getWindowBounds", {"windowId": _window_id()})["bounds"]
            cur = b.get("width", W // 2) / W
            pct = max(0.25, min(1.0, cur + (0.15 if c == "bigger" else -0.15)))
        else:
            m = re.search(r"(\d{2,3})", v)
            pct = int(m.group(1)) / 100 if m else {"small": 0.35, "corner": 0.33, "medium": 0.55, "large": 0.8}.get(
                next((k for k in ("small", "corner", "medium", "large") if k in v), "medium"), 0.55)
            pct = max(0.2, min(1.0, pct))
        w2, h2 = int(W * pct), int(H * pct)
        if c == "corner" or "corner" in v:
            _set_rect(R - w2 - 12, B - h2 - 12, w2, h2)
        else:
            _set_rect(L + (W - w2) // 2, T + (H - h2) // 2, w2, h2)
        _bring_front()
        return f"Map window at {int(pct * 100)}% of the screen."
    if c in ("screen", "move", "move_to_screen", "other_screen"):
        return move_to_screen(value or ("2" if c == "other_screen" else "2"))
    if c == "close":
        return close()
    return ("Window commands: fullscreen, exit_fullscreen, maximize, minimize, show, left_half, "
            "right_half, small, medium, large, size N percent, bigger, smaller, corner, screen N, close.")


def move_to_screen(screen: str) -> str:
    """Hop to another display (1 = main laptop screen, 2 = secondary) and
    maximise there. Done with Windows' own coordinates, which is the one
    place where the browser's units can't reach another monitor."""
    mons = _monitors()
    if len(mons) < 2 and str(screen) not in ("1", "main", "primary", "laptop", "first"):
        return "There's only one screen connected."
    try:
        import win32con
        import win32gui
        _set_state("normal")
        L, T, R, B = _work_rect(str(screen))
        h = _hwnd()
        if not h:
            return "I can't find the map window."
        w, hh = int((R - L) * 0.7), int((B - T) * 0.75)
        win32gui.ShowWindow(h, win32con.SW_RESTORE)
        win32gui.SetWindowPos(h, 0, L + (R - L - w) // 2, T + (B - T - hh) // 2, w, hh,
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        time.sleep(0.2)
        _set_state("maximized")
        _bring_front()
    except Exception as e:
        return f"Couldn't move the map: {e}"
    return f"Map moved to screen {screen}."


def where() -> str:
    p = _page()
    if not p:
        return "The map window isn't open."
    title = (p.get("title") or "").replace(" - Google Maps", "").strip()
    m = re.search(r"/maps/(?:place|search)/([^/@]+)", p.get("url", ""))
    name = unquote_plus(m.group(1)) if m else title
    v = _view()
    at = f" around {v[0]:.4f}, {v[1]:.4f}, zoom {v[2]:.0f}" if v else ""
    return f"The map shows {name or 'Google Maps'}{at}."


def close() -> str:
    if not is_running():
        return "The map window is already closed."
    _remember_rect()
    try:
        _browser_call("Browser.close")
    except Exception:
        pass
    return "Map window closed."


# ── Tool entry point ────────────────────────────────────────────────────

def map_window(parameters: dict | None = None, player=None, **_) -> str:
    p = parameters or {}
    action = str(p.get("action", "")).lower().strip().replace(" ", "_").replace("-", "_")
    screen = str(p.get("screen") or "").strip() or None
    q = str(p.get("query") or p.get("place") or p.get("location") or "").strip()
    if player:
        try:
            player.write_log(f"[map] {action} {q}".strip())
        except Exception:
            pass
    try:
        if action in ("open", "show", "place", "go", "search", "find", "location", "map") or (not action and q):
            return show_place(q, screen) if q else window("show")
        if action in ("directions", "route", "navigate"):
            return show_directions(str(p.get("destination") or q), str(p.get("origin") or ""),
                                   str(p.get("mode") or ""), screen)
        if action in ("zoom_in", "closer", "zoom"):
            return zoom(int(p.get("amount") or p.get("value") or 1) if str(p.get("amount") or p.get("value") or "1").lstrip("-").isdigit() else 1)
        if action in ("zoom_out", "further", "farther"):
            n = str(p.get("amount") or p.get("value") or "1")
            return zoom(-(int(n) if n.isdigit() else 1))
        if action in ("pan", "move_map", "scroll"):
            return pan(str(p.get("direction") or p.get("value") or ""), str(p.get("amount") or ""))
        if action in ("satellite", "terrain", "roadmap", "map_view", "normal_view", "layer", "view"):
            return basemap(str(p.get("value") or action))
        if action in ("where", "what", "current"):
            return where()
        if action == "close":
            return close()
        return window(action, str(p.get("value") or p.get("size") or screen or ""))
    except Exception as e:
        print(f"[MapWindow] {action} failed: {e}")
        return f"The map window couldn't do that: {e}"
