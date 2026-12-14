"""
Vision-based clicking for MARK XXXIX.

Screenshot -> Gemini locates the element -> the mouse clicks it. This works on
ANY visible window (browser, native app) and does NOT depend on Playwright/CDP,
so it succeeds where selector clicking fails: 'skip the ad', 'click Login',
'press Allow', etc., including sites with hostile DOMs like Facebook.

Coordinates: everything runs inside the DPI-aware JARVIS process, so mss
(capture), the monitor rectangles, and pyautogui (SetCursorPos) all share the
same physical-pixel virtual-desktop coordinate space. We capture the monitor
under the foreground window, downscale for the model, then map the returned
point back through (1) the downscale factor and (2) the monitor's offset.
"""

import io
import json
import re
import time


def _foreground_monitor(sct):
    """Bounds of the monitor holding the foreground window, so we capture the
    screen the user is actually looking at. Falls back to the primary."""
    cx = cy = None
    try:
        import win32gui
        hwnd = win32gui.GetForegroundWindow()
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        cx, cy = (l + r) // 2, (t + b) // 2
    except Exception:
        pass
    physical = sct.monitors[1:]            # 1..n = physical; 0 = the union
    if cx is not None:
        for m in physical:
            if (m["left"] <= cx < m["left"] + m["width"]
                    and m["top"] <= cy < m["top"] + m["height"]):
                return m
    return physical[0] if physical else sct.monitors[0]


def _locate(description: str, img, w: int, h: int):
    """Ask Gemini for the click point. Returns (x, y) in image pixels or None."""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png = buf.getvalue()

    from gemini_client import GenModel
    model = GenModel(
        "gemini-2.5-flash",
        system_instruction=(
            "You locate a single UI element in a screenshot so a mouse can "
            "click it. Return ONLY compact JSON and nothing else: "
            '{"found": true, "x": <int>, "y": <int>} where x,y are the CENTER '
            "pixel of the best-matching element in THIS image (origin at the "
            'top-left). If the described element is NOT clearly visible in the '
            'image, you MUST return {"found": false} — do NOT guess or invent a '
            "location. Only return coordinates you can actually see."
        ),
    )
    resp = model.generate_content([
        {"mime_type": "image/png", "data": png},
        f"The image is {w}x{h} pixels. Click target: {description}",
    ])
    raw = (getattr(resp, "text", "") or "").strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    if not data.get("found"):
        return None
    try:
        return float(data["x"]), float(data["y"])
    except Exception:
        return None


def click_on_screen(parameters=None, response=None, player=None,
                    session_memory=None) -> str:
    """Find an on-screen element by description and click it with the mouse."""
    params = parameters or {}
    description = (params.get("description") or params.get("target")
                  or params.get("text") or "").strip()
    if not description:
        return "What would you like me to click, sir?"
    double  = bool(params.get("double"))
    dry_run = bool(params.get("dry_run"))   # test hook: compute but don't click

    try:
        import mss
        import pyautogui
        from PIL import Image
    except Exception as e:
        return f"I'm missing a component for screen clicking, sir: {e}"

    pyautogui.FAILSAFE = False   # don't abort when clicking a corner element

    if player is not None:
        try:
            player.set_activity(f"Looking for '{description}'")
        except Exception:
            pass

    try:
        with mss.mss() as sct:
            mon = _foreground_monitor(sct)
            shot = sct.grab({"left": mon["left"], "top": mon["top"],
                             "width": mon["width"], "height": mon["height"]})
            full = Image.frombytes("RGB", shot.size, shot.rgb)

        # Downscale for the model; remember the scale to map coordinates back.
        max_w = 1280
        scale = min(1.0, max_w / full.width)
        small = (full.resize((int(full.width * scale), int(full.height * scale)))
                 if scale < 1.0 else full)

        point = _locate(description, small, small.width, small.height)
        if point is None:
            return f"I can't see '{description}' on the screen, sir."

        ix, iy = point
        # image px -> full-monitor px -> absolute desktop px
        screen_x = int(mon["left"] + ix / scale)
        screen_y = int(mon["top"] + iy / scale)

        if dry_run:
            return (f"[dry_run] '{description}' -> image({ix:.0f},{iy:.0f}) "
                    f"scale={scale:.3f} mon@({mon['left']},{mon['top']}) "
                    f"-> screen({screen_x},{screen_y})")

        pyautogui.moveTo(screen_x, screen_y, duration=0.12)
        time.sleep(0.05)
        if double:
            pyautogui.doubleClick()
        else:
            pyautogui.click()
        return f"Clicked '{description}', sir."
    except Exception as e:
        return f"I couldn't complete the click, sir: {str(e)[:100]}"
    finally:
        if player is not None:
            try:
                player.clear_activity()
            except Exception:
                pass
