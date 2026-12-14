"""Vision for JARVIS — capture the screen or webcam and analyze it FAST.

v2 architecture (2026-06-12): the old separate Gemini LIVE session
(its own connect, its own voice, its own speaker pipe — 8-12s end to end,
and the main brain never knew what it said) is gone. Now: capture →
one gemini-2.5-flash-lite vision call → the ANSWER TEXT is returned as
the tool result, so the MAIN session speaks it in JARVIS's own voice and
remembers it for follow-up questions. Typical total: 2-4 seconds.

The old implementation is preserved at screen_processor_live_legacy.py.bak.
"""

from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

import numpy as np

try:
    import cv2
    _CV2 = True
except ImportError:
    _CV2 = False

try:
    import mss
    import mss.tools
    _MSS = True
except ImportError:
    _MSS = False

try:
    import PIL.Image
    _PIL = True
except ImportError:
    _PIL = False


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


_BASE        = _base_dir()
_CONFIG_PATH = _BASE / "config" / "api_keys.json"

_VISION_MODEL = "gemini-2.5-flash-lite"

# 1280px wide: small enough to stay fast, large enough that text on the
# Architect's 4K screen is actually readable to the model (640px was not).
_IMG_MAX_W = 1280
_IMG_MAX_H = 800
_JPEG_Q    = 70

_VISION_PROMPT = (
    "You are the vision module of JARVIS, an advanced AI assistant. "
    "Analyze the image and answer the question with precision. "
    "Be concise — two to three sentences unless the question requires more "
    "(reading text, lists, or detailed descriptions). "
    "Answer in the same language as the question."
)


def _load_config() -> dict:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_config_key(key: str, value) -> None:
    try:
        cfg = _load_config()
        cfg[key] = value
        _CONFIG_PATH.write_text(json.dumps(cfg, indent=4), encoding="utf-8")
    except Exception as e:
        print(f"[Vision] warn: Could not save config key '{key}': {e}")


def _get_os() -> str:
    return _load_config().get("os_system", "windows").lower()


# ── Capture: screen ───────────────────────────────────────────────────

def _compress(img_bytes: bytes, source_format: str = "PNG") -> tuple[bytes, str]:
    if not _PIL:
        return img_bytes, f"image/{source_format.lower()}"
    try:
        img = PIL.Image.open(io.BytesIO(img_bytes)).convert("RGB")
        img.thumbnail((_IMG_MAX_W, _IMG_MAX_H), PIL.Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=_JPEG_Q, optimize=False)
        return buf.getvalue(), "image/jpeg"
    except Exception as e:
        print(f"[Vision] warn: Image compress failed: {e}")
        return img_bytes, f"image/{source_format.lower()}"


def _ordered_monitors(sct) -> list:
    """Physical monitors ordered MAIN-FIRST, then left-to-right — matching the
    JARVIS-wide convention: screen 1 = the MAIN display (Windows primary, which
    always sits at (0,0) in virtual-desktop coordinates), screen 2 = the
    secondary/external display."""
    phys = list(sct.monitors[1:])        # [0] is the combined virtual desktop
    if not phys:
        return [sct.monitors[0]]
    phys.sort(key=lambda m: (not (m["left"] == 0 and m["top"] == 0), m["left"]))
    return phys


def _capture_screen(screen: str = "") -> tuple[bytes, str, str]:
    """Grab one display (or all). screen: ''/'1'/'main' = main display,
    '2'/'secondary'/'external' = second display, 'all' = every display combined.
    Returns (jpeg_bytes, mime, label) where label says what was captured so the
    model can report it correctly."""
    if not _MSS:
        raise RuntimeError("mss is not installed. Run: pip install mss")
    s = str(screen or "").strip().lower()
    with mss.mss() as sct:
        mons = _ordered_monitors(sct)
        n = len(mons)
        if s in ("all", "both", "everything"):
            target, label = sct.monitors[0], "all displays combined"
        else:
            idx = 0
            if s.isdigit():
                idx = min(max(int(s) - 1, 0), n - 1)
            elif s in ("second", "secondary", "external", "tv", "other", "2nd"):
                idx = min(1, n - 1)
            elif s in ("third", "tertiary", "3rd"):
                idx = min(2, n - 1)
            elif s == "left":
                idx = min(range(n), key=lambda i: mons[i]["left"])
            elif s == "right":
                idx = max(range(n), key=lambda i: mons[i]["left"])
            # ''/'1'/'main'/'primary'/'first'/'laptop' -> 0 (the main display)
            target = mons[idx]
            label  = ("the MAIN display (screen 1)" if idx == 0
                      else f"the SECONDARY display (screen {idx + 1})")
        print(f"[Vision] capturing {label}: {target['width']}x{target['height']} "
              f"at ({target['left']},{target['top']})")
        shot = sct.grab(target)
        png  = mss.tools.to_png(shot.rgb, shot.size)
    data, mime = _compress(png, "PNG")
    return data, mime, label


# ── Capture: camera ───────────────────────────────────────────────────

def _cv2_backend() -> int:
    if not _CV2:
        return 0
    os_name = _get_os()
    if os_name == "windows":
        return cv2.CAP_DSHOW
    if os_name == "mac":
        return cv2.CAP_AVFOUNDATION
    return cv2.CAP_ANY


def _probe_camera(index: int, backend: int, warmup: int = 5) -> bool:
    if not _CV2:
        return False
    cap = cv2.VideoCapture(index, backend)
    if not cap.isOpened():
        cap.release()
        return False
    for _ in range(warmup):
        cap.read()
    ret, frame = cap.read()
    cap.release()
    if not ret or frame is None:
        return False
    return bool(np.mean(frame) > 8)


def _detect_camera_index() -> int:
    backend = _cv2_backend()
    print("[Vision] scan: Auto-detecting camera...")
    for idx in range(6):
        if _probe_camera(idx, backend):
            print(f"[Vision] OK Camera found at index {idx}")
            _save_config_key("camera_index", idx)
            return idx
        print(f"[Vision] warn: Camera index {idx}: no usable frame")
    print("[Vision] warn: No camera found — defaulting to index 0")
    _save_config_key("camera_index", 0)
    return 0


def _get_camera_index() -> int:
    cfg = _load_config()
    if "camera_index" in cfg:
        return int(cfg["camera_index"])
    return _detect_camera_index()


def _capture_camera(frame=None) -> tuple[bytes, str]:
    if not _CV2:
        raise RuntimeError("OpenCV (cv2) is not installed. Run: pip install opencv-python")

    # If a frame was handed in (from the live CameraFeed / HUD preview),
    # use it directly — never open a second capture on the same device.
    if frame is None:
        index   = _get_camera_index()
        backend = _cv2_backend()
        cap     = cv2.VideoCapture(index, backend)
        if not cap.isOpened():
            raise RuntimeError(f"Camera index {index} could not be opened.")
        for _ in range(4):   # short warmup — DSHOW delivers by frame 3-4
            cap.read()
        ret, frame = cap.read()
        cap.release()
        if not ret or frame is None:
            raise RuntimeError("Camera returned no frame.")

    if _PIL:
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        img = PIL.Image.fromarray(rgb)
        img.thumbnail((_IMG_MAX_W, _IMG_MAX_H), PIL.Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=_JPEG_Q)
        return buf.getvalue(), "image/jpeg"

    _, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_Q])
    return buf.tobytes(), "image/jpeg"


# ── Analysis: one fast vision call, returns TEXT ─────────────────────

def _analyze(image_bytes: bytes, mime_type: str, question: str) -> str:
    from gemini_client import GenModel
    model = GenModel(_VISION_MODEL, system_instruction=_VISION_PROMPT)
    resp = model.generate_content([
        {"mime_type": mime_type, "data": image_bytes},
        question,
    ])
    text = (getattr(resp, "text", None) or "").strip()
    if not text:
        raise RuntimeError("vision model returned an empty answer")
    return text


def screen_process(
    parameters:     dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """Capture + analyze. Returns the ANSWER TEXT (the main session speaks it)."""
    params    = parameters or {}
    user_text = (params.get("text") or params.get("user_text") or "").strip()
    angle     = params.get("angle", "screen").lower().strip()
    screen    = str(params.get("screen") or "").strip()

    if not user_text:
        user_text = "Describe what you see, briefly."

    t0 = time.perf_counter()
    print(f"[Vision] > angle={angle!r} screen={screen!r} question='{user_text[:80]}'")

    cap_label = ""
    try:
        if angle == "camera":
            shared_frame = None
            if player is not None and hasattr(player, "get_camera_frame"):
                try:
                    shared_frame = player.get_camera_frame()
                except Exception:
                    shared_frame = None
            if shared_frame is not None:
                print("[Vision] camera: Borrowing live preview frame (no double-open)")
            image_bytes, mime_type = _capture_camera(shared_frame)
        else:
            image_bytes, mime_type, cap_label = _capture_screen(screen)
    except Exception as e:
        print(f"[Vision] ERR Capture error: {e}")
        return f"I couldn't capture the {'camera' if angle == 'camera' else 'screen'}, sir: {str(e)[:120]}"

    try:
        if cap_label:
            user_text = (f"(This screenshot shows ONLY {cap_label} — answer about "
                         f"this display.) {user_text}")
        answer = _analyze(image_bytes, mime_type, user_text)
    except Exception as e:
        print(f"[Vision] ERR Analysis error: {e}")
        return f"The vision analysis failed, sir: {str(e)[:120]}"

    print(f"[Vision] OK {time.perf_counter() - t0:.1f}s — {answer[:100]}")
    if player is not None:
        try:
            player.write_log(f"VISION: {answer[:160]}")
        except Exception:
            pass
    if cap_label:
        return f"(Viewing {cap_label}) {answer}"
    return answer


if __name__ == "__main__":
    print("[TEST] screen_processor.py v2")
    mode = input("angle — screen / camera (default: screen): ").strip().lower() or "screen"
    q    = input("Question (Enter = default): ").strip() or "What do you see? Be brief."
    t0 = time.perf_counter()
    print(screen_process({"angle": mode, "text": q}))
    print(f"Total: {time.perf_counter() - t0:.2f}s")
