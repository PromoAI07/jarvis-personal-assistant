"""Headless camera engine — webcam capture for dashboard preview + vision.

One capture, many consumers: the dashboard streams MJPEG from it and the
vision module (screen_process angle='camera') borrows frames from it, so
the device is never double-opened (the "Feed frozen" bug from the Qt HUD).

Mirrors CameraPreview's hard-won logic: DSHOW→MSMF→ANY with read-probe,
join the old thread before reopening, auto-reopen after 10 dead reads.
"""

import json
import sys
import threading
import time
from pathlib import Path

_BASE_DIR = Path(getattr(sys, "frozen", False) and Path(sys.executable).parent
                 or Path(__file__).resolve().parent)
_CONFIG = _BASE_DIR / "config" / "api_keys.json"


def _camera_index() -> int:
    try:
        with open(_CONFIG, "r", encoding="utf-8") as f:
            return int(json.load(f).get("camera_index", 0))
    except Exception:
        return 0


def _publish_state(on: bool):
    try:
        from dashboard.bridge import bus
        bus.publish("camera", on)
    except Exception:
        pass


class CameraFeed:
    FPS = 15

    def __init__(self):
        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._latest = None      # BGR ndarray
        self._jpeg: bytes = b""

    @property
    def running(self) -> bool:
        return self._running

    def start(self):
        if self._running:
            return
        old = self._thread
        if old is not None and old.is_alive():
            # Let the previous capture release the device first — opening
            # while it winds down fails with "device busy" forever.
            old.join(timeout=4.0)
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="CameraFeed")
        self._thread.start()
        _publish_state(True)
        print("[Camera] Feed started")

    def stop(self):
        self._running = False
        with self._lock:
            self._latest = None
            self._jpeg = b""
        _publish_state(False)
        print("[Camera] Feed stopped")

    def latest_frame(self):
        """Most recent BGR frame while running, else None (vision borrows this)."""
        with self._lock:
            return self._latest if self._running else None

    def latest_jpeg(self) -> bytes:
        with self._lock:
            return self._jpeg if self._running else b""

    # ── capture internals ────────────────────────────────────────────

    def _open_capture(self):
        import cv2
        idx = _camera_index()
        for backend in (cv2.CAP_DSHOW, cv2.CAP_MSMF, cv2.CAP_ANY):
            try:
                cap = cv2.VideoCapture(idx, backend)
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                if cap.isOpened():
                    ok, _ = cap.read()   # probe — some backends open but never deliver
                    if ok:
                        return cap
                cap.release()
            except Exception:
                pass
        return None

    def _loop(self):
        import cv2
        cap = self._open_capture()
        if cap is None:
            print("[Camera] ERROR: could not open the webcam")
            self._running = False
            _publish_state(False)
            return
        dead_reads = 0
        try:
            while self._running:
                ok, frame = cap.read()
                if not ok or frame is None:
                    dead_reads += 1
                    if dead_reads >= 10:
                        print("[Camera] Feed frozen — reopening device")
                        cap.release()
                        time.sleep(0.5)
                        cap = self._open_capture()
                        if cap is None:
                            print("[Camera] Reopen failed — feed stopping")
                            break
                        dead_reads = 0
                    time.sleep(0.1)
                    continue
                dead_reads = 0
                ok_enc, buf = cv2.imencode(".jpg", frame,
                                           [cv2.IMWRITE_JPEG_QUALITY, 80])
                with self._lock:
                    self._latest = frame
                    if ok_enc:
                        self._jpeg = buf.tobytes()
                time.sleep(1.0 / self.FPS)
        finally:
            try:
                cap.release()
            except Exception:
                pass
            self._running = False
            _publish_state(False)


feed = CameraFeed()
