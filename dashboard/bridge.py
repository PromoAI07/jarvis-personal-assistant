"""Thread-safe event bus between the JARVIS core (Qt/audio threads) and the
dashboard web server (asyncio). Any thread may publish; the server attaches
its event loop once at startup and every connected WebSocket gets a fan-out
queue. If the dashboard never starts, publish() is a cheap no-op — JARVIS
must never depend on the dashboard being alive."""

import asyncio
import threading
import time
from collections import deque


class Bus:
    # speech "level" events arrive per audio chunk (~40/s) — throttle so the
    # browser isn't flooded; 25 fps is plenty for the neural-net glow.
    LEVEL_MIN_INTERVAL = 0.04

    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue] = set()
        self._lock = threading.Lock()
        self._last_level_ts = 0.0
        self._last_miclevel_ts = 0.0

        # Snapshot state — new WebSocket clients get this on connect.
        self.state = "OFFLINE"
        self.activity = ""
        self.speech_level = 0.0
        self.camera_on = False
        self.camera_size = "full"     # "full" = fills the animation area, "small" = corner
        self.muted = False
        self.current_file = ""
        self.logs: deque[dict] = deque(maxlen=200)
        self.console: deque[dict] = deque(maxlen=300)   # raw behind-the-scenes feed

        # Set by main.py → dashboard controls reach into the live JARVIS.
        self.command_handler = None
        self.mute_handler = None      # callable(bool) — mute/unmute the mic
        self.upload_handler = None    # callable(path|None) — set ui.current_file
        self.mic_restart = None       # threading.Event — reopen the mic stream

    def attach_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, type_: str, data):
        now = time.time()
        if type_ == "state":
            self.state = data
        elif type_ == "activity":
            self.activity = data or ""
        elif type_ == "level":
            if now - self._last_level_ts < self.LEVEL_MIN_INTERVAL:
                return
            self._last_level_ts = now
            self.speech_level = data
        elif type_ == "miclevel":
            if now - self._last_miclevel_ts < self.LEVEL_MIN_INTERVAL:
                return
            self._last_miclevel_ts = now
        elif type_ == "camera":
            self.camera_on = bool(data)
        elif type_ == "camerasize":
            self.camera_size = "small" if data == "small" else "full"
            data = self.camera_size
        elif type_ == "mutestate":
            self.muted = bool(data)
        elif type_ == "file":
            self.current_file = data or ""
        elif type_ == "log":
            self.logs.append({"t": now, "line": data})
        elif type_ == "console":
            self.console.append({"t": now, "line": data})

        loop = self._loop
        if loop is None or loop.is_closed():
            return
        msg = {"type": type_, "data": data}
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, msg)
            except Exception:
                pass

    def snapshot(self) -> dict:
        return {
            "type": "init",
            "data": {
                "state": self.state,
                "activity": self.activity,
                "level": self.speech_level,
                "camera": self.camera_on,
                "camera_size": self.camera_size,
                "muted": self.muted,
                "file": self.current_file,
                "logs": list(self.logs),
                "console": list(self.console),
                "usage": self._usage_snapshot(),
            },
        }

    @staticmethod
    def _usage_snapshot():
        """Gemini usage meter for the dashboard panel (None if unavailable)."""
        try:
            from gemini_usage import snapshot
            return snapshot()
        except Exception:
            return None

    def send_command(self, text: str) -> bool:
        handler = self.command_handler
        if handler is None:
            return False
        try:
            handler(text)
            return True
        except Exception:
            return False


bus = Bus()
