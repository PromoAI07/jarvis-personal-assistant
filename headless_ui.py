"""Headless UI — lets JARVIS run with NO desktop window at all.

Drop-in replacement for ui.JarvisUI (same surface: muted, current_file,
on_text_command, set_state, write_log, set_activity, clear_activity,
set_speech_level, show_camera, get_camera_frame, wait_for_api_key, root).
The web dashboard becomes the only face: main._wire_dashboard wraps these
methods, so every state/log/voice-level call lands in the browser HUD.

Launch: python main.py --headless   (or pythonw via the JARVIS shortcut)
"""

import json
import os
import sys
import threading
from pathlib import Path

_BASE_DIR = Path(__file__).resolve().parent


class _HeadlessRoot:
    """Stands in for ui.root — main() calls root.mainloop() on the main
    thread; here it simply parks forever while the worker threads run.
    Sleeps in short slices so Ctrl+C still works in a console run."""

    def mainloop(self):
        try:
            while True:
                threading.Event().wait(1.0)
        except KeyboardInterrupt:
            os._exit(0)

    def protocol(self, *_):
        pass


class HeadlessUI:
    def __init__(self):
        self.muted = False
        self.current_file = None
        self.on_text_command = None
        self.root = _HeadlessRoot()
        print("[JARVIS] Headless mode — the web dashboard is the interface.")

    # ── State / log / activity: print only; the dashboard wrappers in
    #    main._wire_dashboard mirror every call to the browser HUD. ──
    def set_state(self, state: str):
        print(f"[JARVIS] state: {state}")

    def write_log(self, text: str):
        print(f"[JARVIS] {text}")

    def set_activity(self, text: str):
        if text:
            print(f"[JARVIS] activity: {text}")

    def clear_activity(self):
        pass

    def set_speech_level(self, level: float):
        pass  # dashboard wrapper streams it to the neural net

    # ── Camera: the dashboard is the preview. CameraFeed captures once;
    #    the browser streams it and the vision module borrows frames from
    #    it (never a second open on the same device). ──
    def show_camera(self, on: bool):
        try:
            from camera_feed import feed
            feed.start() if on else feed.stop()
        except Exception as e:
            print(f"[JARVIS] Camera feed error: {e}")

    def get_camera_frame(self):
        try:
            from camera_feed import feed
            return feed.latest_frame()
        except Exception:
            return None

    # ── No setup dialog in headless mode — the key must already exist. ──
    def wait_for_api_key(self):
        cfg = _BASE_DIR / "config" / "api_keys.json"
        try:
            with open(cfg, "r", encoding="utf-8") as f:
                if json.load(f).get("gemini_api_key"):
                    return
        except Exception:
            pass
        print("[JARVIS] FATAL: no gemini_api_key in config/api_keys.json — "
              "run 'python main.py' once (windowed) to complete setup.")
        os._exit(1)

    def start_speaking(self):
        self.set_state("SPEAKING")

    def stop_speaking(self):
        if not self.muted:
            self.set_state("LISTENING")
