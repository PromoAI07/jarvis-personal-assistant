import sys
import ctypes

# ── Per-monitor DPI awareness — MUST run before Qt or any screen/GUI lib
#    (pyautogui, mss, cv2, PyQt6) initializes. If something else sets it
#    first, Qt fails with "SetProcessDpiAwarenessContext: Access is denied"
#    AND multi-monitor window coordinates come out wrong (so "open on
#    screen 2" lands in the wrong place). Setting V2 ourselves, first,
#    fixes both the warning and the multi-display positioning.
if sys.platform == "win32":
    for _dpi_try in (
        lambda: ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)),  # PER_MONITOR_AWARE_V2
        lambda: ctypes.windll.shcore.SetProcessDpiAwareness(2),                            # PER_MONITOR_AWARE
        lambda: ctypes.windll.user32.SetProcessDPIAware(),                                 # system aware
    ):
        try:
            _dpi_try()
            break
        except Exception:
            continue

    # The voice-recognition model (onnxruntime) needs msvcp140 >= 14.38 but
    # this PC's System32 copy is older; load the newer one PyQt6 ships
    # BEFORE anything else binds the old one.
    try:
        from actions.voice_id import preload_msvc_runtime
        preload_msvc_runtime()
    except Exception:
        pass

import asyncio
import os
import re
import threading
import json
import time
import traceback
from pathlib import Path

# ── Bulletproofing: never let one thread's hiccup kill JARVIS ──────────
# 1) UTF-8 console so emoji prints can't crash a thread on cp1252/redirect.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ── Headless mode: no Qt window, the web dashboard is the only face.
#    Under pythonw.exe stdout/stderr are None — send prints to a log file
#    so crashes stay diagnosable.
HEADLESS = "--headless" in sys.argv or os.environ.get("JARVIS_HEADLESS") == "1"
if HEADLESS and (sys.stdout is None or sys.stderr is None):
    _logdir = Path(__file__).resolve().parent / "logs"
    _logdir.mkdir(exist_ok=True)
    _logfile = open(_logdir / "jarvis.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _logfile
    if sys.stderr is None:
        sys.stderr = _logfile

# Under pythonw there is no parent console, so ANY console child process
# (cmd /c, powershell, schtasks, CLI tools) pops a visible window that
# flashes and closes. Force CREATE_NO_WINDOW on every spawn in headless
# mode — GUI apps (Brave, Notepad, games) are unaffected by this flag.
if HEADLESS and sys.platform == "win32":
    import subprocess as _sp
    _CONSOLE_INTENT = 0x00000010 | 0x00000008   # CREATE_NEW_CONSOLE | DETACHED_PROCESS
    _orig_popen_init = _sp.Popen.__init__

    def _popen_no_window(self, *a, **kw):
        flags = kw.get("creationflags", 0)
        if not (flags & _CONSOLE_INTENT):
            kw["creationflags"] = flags | 0x08000000   # CREATE_NO_WINDOW
        _orig_popen_init(self, *a, **kw)

    _sp.Popen.__init__ = _popen_no_window


_instance_mutex = None   # must stay referenced for the process lifetime

def _another_instance_running() -> bool:
    """Named-mutex singleton check — a second JARVIS must never start
    (two instances fight over the microphone and port 8765)."""
    global _instance_mutex
    if sys.platform != "win32":
        return False
    try:
        # use_last_error + get_last_error is the reliable pattern — plain
        # windll.GetLastError() can be clobbered by ctypes itself.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _instance_mutex = kernel32.CreateMutexW(None, False,
                                                "Local\\JARVIS_MARK_XXXIX_SINGLETON")
        return ctypes.get_last_error() == 183   # ERROR_ALREADY_EXISTS
    except Exception:
        return False


# 2) Custom excepthook. CRITICAL: with the DEFAULT hook, PyQt6 ABORTS the
#    whole application on ANY unhandled exception inside a slot / QTimer /
#    paintEvent. That abort deleted the MainWindow and killed the voice
#    loop ("wrapped C/C++ object of type MainWindow has been deleted").
#    With a custom hook installed, PyQt6 logs and KEEPS RUNNING instead.
def _jarvis_excepthook(exc_type, exc_value, exc_tb):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return
    try:
        print(f"[JARVIS] (non-fatal) {exc_type.__name__}: {exc_value}")
        traceback.print_exception(exc_type, exc_value, exc_tb)
    except Exception:
        pass


sys.excepthook = _jarvis_excepthook


def _jarvis_thread_excepthook(args):
    if issubclass(args.exc_type, KeyboardInterrupt):
        return
    try:
        print(f"[JARVIS] (thread non-fatal) {args.exc_type.__name__}: {args.exc_value}")
    except Exception:
        pass


threading.excepthook = _jarvis_thread_excepthook

# 3) Quiet noisy third-party log spam that isn't actionable:
#    - Qt font-fallback warnings ("qt.text.font.db: OpenType support missing
#      for <font>") — purely cosmetic; the text still renders via a fallback.
#    - google-genai "non-data parts in the response" info printed on every
#      Live voice turn (it just means the reply had text/thought + audio).
os.environ.setdefault("QT_LOGGING_RULES", "qt.text.font.db=false")
import logging as _logging
for _noisy in ("google_genai", "google.genai", "google_genai.live", "google_genai.types"):
    _logging.getLogger(_noisy).setLevel(_logging.ERROR)
import warnings as _warnings
_warnings.filterwarnings("ignore", message=r".*non.?data parts.*")

import sounddevice as sd
from google import genai
from google.genai import types
from ui import JarvisUI
from memory.memory_manager import (
    load_memory, update_memory, format_memory_for_prompt,
)
from memory.session_history import (
    log_exchange, summarize_and_save, load_history_for_prompt,
)
from memory.lessons import (
    load_lessons_for_prompt, extract_and_save_lessons,
    note_possible_correction, looks_like_correction,
)

from actions.file_processor import file_processor
from actions.flight_finder     import flight_finder
from actions.open_app          import open_app
from actions.weather_report    import weather_action
from actions.send_message      import send_message
from actions.reminder          import reminder
from actions.computer_settings import computer_settings
from actions.screen_processor  import screen_process
from actions.youtube_video     import youtube_video
from actions.desktop           import desktop_control
from actions.browser_control   import browser_control
from actions.file_controller   import file_controller
from actions.code_helper       import code_helper
from actions.dev_agent         import dev_agent
from actions.web_search        import web_search as web_search_action
from actions.computer_control  import computer_control
from actions.game_updater      import game_updater
from actions.obsidian_vault    import obsidian_vault
from actions.map_window        import map_window
from llm_router                import voice_command as ai_brains
from actions.gmail_control     import gmail_control
from actions.vision_click      import click_on_screen
from actions.voice_id          import VOICE, voice_id as voice_id_action
from gemini_usage              import USAGE as GEMINI_USAGE
from agent.night_shift        import night_shift, start_night_shift_scheduler

# Dashboard is optional — JARVIS must boot even if fastapi/uvicorn are missing.
try:
    from dashboard.bridge import bus as dashboard_bus
    from dashboard.server import start_dashboard, open_dashboard
    DASHBOARD_AVAILABLE = True
except Exception as _dash_err:
    print(f"[Dashboard] unavailable ({_dash_err}) — run: pip install fastapi uvicorn")
    dashboard_bus = None
    DASHBOARD_AVAILABLE = False


def get_base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


BASE_DIR        = get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"
PROMPT_PATH     = BASE_DIR / "core" / "prompt.txt"
# Gemini 3.1 Flash Live (free tier, verified on this key 2026-06-12).
# Override with JARVIS_LIVE_MODEL; after 3 straight failed connects JARVIS
# falls back to the proven 2.5 native-audio model automatically.
LIVE_MODEL          = os.environ.get("JARVIS_LIVE_MODEL",
                                     "models/gemini-3.1-flash-live-preview")
LIVE_MODEL_FALLBACK = "models/gemini-2.5-flash-native-audio-latest"
# Every Gemini Live voice model has its OWN free quota: when one runs dry
# JARVIS steps to the next; when all are dry he talks on the free local
# backup voice (local_voice.py) and retries these every 10 minutes.
LIVE_CHAIN = [                       # all answered on this key, 2026-12-03
    "models/gemini-3.1-flash-live-preview",
    "models/gemini-3.8-live",
    "models/gemini-4-live",
    LIVE_MODEL_FALLBACK,
    "models/gemini-2.5-flash-native-audio-preview-12-2025",
    "models/gemini-2.5-flash-native-audio-preview-09-2025",
]


def _err_text(e: BaseException) -> str:
    """All messages inside an error, including TaskGroup sub-errors."""
    if isinstance(e, BaseExceptionGroup):
        return " | ".join(_err_text(x) for x in e.exceptions)
    return f"{type(e).__name__}: {e}"


def _is_quota_error(e: BaseException) -> bool:
    low = _err_text(e).lower()
    return any(w in low for w in ("429", "resource_exhausted", "quota", "exceeded your",
                                  "rate limit", "billing"))
CHANNELS            = 1
SEND_SAMPLE_RATE    = 16000
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE          = 1024

def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


def _get_mic_gain() -> float:
    """Software amplification for quiet microphones (config 'mic_gain').
    The Architect's external mic delivers speech at ~2% of full scale —
    far below Gemini's voice-activity threshold. This is GAIN, not a gate:
    the stream stays continuous, so server-side VAD keeps working."""
    try:
        with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
            return float(json.load(f).get("mic_gain", 1.0)) or 1.0
    except Exception:
        return 1.0


MIC_GAIN = _get_mic_gain()

# Set by the dashboard's mic picker — tells the listen loop to close and
# reopen the input stream so a newly chosen device takes effect instantly.
MIC_RESTART_EVENT = threading.Event()

# Set the moment a shutdown is ordered. The listen loop sees it within
# ~100ms and CLOSES the mic stream (Windows shows the mic released right
# away), and run() stops reconnecting. The process itself exits a few
# seconds later once the goodbye has played and the session is saved.
SHUTDOWN_EVENT = threading.Event()


class _GoAway(Exception):
    """Raised on purpose to end a Live session Google is about to close."""


# Legacy virtual / passthrough inputs that OPEN fine but deliver silence
# (peak ~0). "Microsoft Sound Mapper - Input" following a dead Windows
# default is exactly what left JARVIS deaf after a device re-enumeration,
# so these must never be auto-selected over a real microphone.
_VIRTUAL_MIC_NAMES = (
    "sound mapper", "primary sound capture", "stereo mix", "pc speaker",
    "wave out mix", "what u hear",
)


def _probe_mic_peak(idx, dur=0.12):
    """Briefly open a device and return its peak sample level, or -1 if it
    errors. Used to reject dead/silent inputs instead of binding them blind."""
    try:
        import numpy as _np2
        rec = sd.rec(int(dur * SEND_SAMPLE_RATE), samplerate=SEND_SAMPLE_RATE,
                     channels=CHANNELS, dtype="int16", device=idx)
        sd.wait()
        return int(_np2.abs(rec).max())
    except Exception:
        return -1


def _resolve_mic_device():
    """Pick the microphone BY NAME (config 'mic_device_name'), never by the
    raw Windows default. The default flaps between the real external mic and
    the DEAD Intel array / silent Sound Mapper whenever devices re-enumerate,
    so binding it blind is what made JARVIS go deaf after the Python update.

    Strategy, re-resolved on every open so reconnects self-heal:
      1. Configured name on the MME host API (MME resamples to 16 kHz; WASAPI
         shared refuses our rate) — the fast path when the mic is present.
      2. If that name is missing, PROBE every real MME input and bind the
         liveliest one, skipping known virtual/passthrough devices.
      3. Only fall back to the system default if nothing real answered.
    Returns a device index, or None for the system default."""
    try:
        with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
            want = json.load(f).get("mic_device_name", "External Microphone")
    except Exception:
        want = "External Microphone"
    want = (want or "").strip().lower()

    try:
        devices = list(enumerate(sd.query_devices()))
    except Exception as e:
        print(f"[Mic] device scan failed: {e} — using system default")
        return None

    def _is_mme_input(dev):
        if dev["max_input_channels"] <= 0:
            return False
        try:
            return "MME" in sd.query_hostapis(dev["hostapi"])["name"]
        except Exception:
            return False

    # 1) Configured name, MME, not a virtual passthrough — the fast path.
    if want:
        for idx, dev in devices:
            name = dev["name"].lower()
            if (_is_mme_input(dev) and want in name
                    and not any(v in name for v in _VIRTUAL_MIC_NAMES)):
                print(f"[Mic] locked to device {idx}: {dev['name']} (MME)")
                return idx

    # 2) No named match — probe real MME inputs, pick the liveliest.
    print(f"[Mic] no live device matching '{want or '(unset)'}' — probing inputs...")
    best_idx, best_peak = None, 0
    for idx, dev in devices:
        name = dev["name"].lower()
        if not _is_mme_input(dev):
            continue
        if any(v in name for v in _VIRTUAL_MIC_NAMES):
            continue
        peak = _probe_mic_peak(idx)
        print(f"[Mic]   probe device {idx} {dev['name']}: peak {peak}")
        if peak > best_peak:
            best_idx, best_peak = idx, peak
    if best_idx is not None and best_peak > 3:
        chosen = dict(devices)[best_idx]
        print(f"[Mic] auto-selected liveliest input {best_idx}: "
              f"{chosen['name']} (peak {best_peak})")
        return best_idx

    print("[Mic] no live named input found — using system default")
    return None


def _load_system_prompt() -> str:
    try:
        return PROMPT_PATH.read_text(encoding="utf-8")
    except Exception:
        return (
            "You are JARVIS, Tony Stark's AI assistant. "
            "Be concise, direct, and always use the provided tools to complete tasks. "
            "Never simulate or guess results — always call the appropriate tool."
        )

_CTRL_RE = re.compile(r"<ctrl\d+>", re.IGNORECASE)

def _clean_transcript(text: str) -> str:    
    text = _CTRL_RE.sub("", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f]", "", text)
    return text.strip()

TOOL_DECLARATIONS = [
    {
        "name": "open_app",
        "description": (
            "Opens a DESKTOP APPLICATION (Spotify, Discord, VS Code, Steam, Notepad, Word, "
            "Claude Code, etc.) — or focuses it if already running (never duplicates). "
            "'Open a browser / your browser / Brave' = YOUR OWN window: use browser_control "
            "action='show', not this. Only 'open MY Brave / my own browser' comes here. "
            "To open/switch to Claude Code (the desktop app), call this with app_name='Claude Code' "
            "— this opens the Claude Code app, NOT Visual Studio Code. "
            "Do NOT use for websites or YouTube: for a website use browser_control (go_to); "
            "for YouTube use youtube_video. "
            "MULTI-MONITOR: only pass 'screen' when the user EXPLICITLY names one (e.g. 'on my "
            "second screen'). If no screen is mentioned, OMIT it and just open — do NOT ask."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "app_name": {
                    "type": "STRING",
                    "description": "Exact name of the desktop app (e.g. 'WhatsApp', 'Spotify', 'VS Code')"
                },
                "screen": {
                    "type": "STRING",
                    "description": "ONLY if the user named a screen: '1' = main/laptop, '2' = second/external. Omit otherwise."
                }
            },
            "required": ["app_name"]
        }
    },
    {
        "name": "web_search",
        "description": "Searches the web for any information. For news or headlines use mode=news and put only the subject in query ('world', 'technology', 'France', 'Reuters'); then sum up the main stories in a few sentences.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query":  {"type": "STRING", "description": "Search query"},
                "mode":   {"type": "STRING", "description": "search (default) | news | compare"},
                "items":  {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Items to compare"},
                "aspect": {"type": "STRING", "description": "price | specs | reviews"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "weather_report",
        "description": "Gives the weather report to user",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "city": {"type": "STRING", "description": "City name"}
            },
            "required": ["city"]
        }
    },
    {
        "name": "send_message",
        "description": "Sends a text message via WhatsApp, Telegram, or other messaging platform.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "receiver":     {"type": "STRING", "description": "Recipient contact name"},
                "message_text": {"type": "STRING", "description": "The message to send"},
                "platform":     {"type": "STRING", "description": "Platform: WhatsApp, Telegram, etc."}
            },
            "required": ["receiver", "message_text", "platform"]
        }
    },
    {
        "name": "reminder",
        "description": "Sets a timed reminder using Task Scheduler.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "date":    {"type": "STRING", "description": "Date in YYYY-MM-DD format"},
                "time":    {"type": "STRING", "description": "Time in HH:MM format (24h)"},
                "message": {"type": "STRING", "description": "Reminder message text"}
            },
            "required": ["date", "time", "message"]
        }
    },
    {
        "name": "youtube_video",
        "description": (
            "THE tool for anything YouTube. Use it whenever the user mentions YouTube — "
            "'open YouTube', 'play <song/video> on YouTube', 'put on <video>', 'youtube <x>'. "
            "action='play' finds the video and opens it in your own browser window "
            "(replacing the previous video, so two never play at once). "
            "action='control' controls the video that is ALREADY playing: pause, resume, "
            "mute, unmute, next, fullscreen, captions, forward, back — use it when the user "
            "says 'pause/mute/skip the video'. This mutes the VIDEO PLAYER, not the computer. "
            "Also: summarize a video, get info, show trending. NEVER use open_app for YouTube."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":  {"type": "STRING", "description": "play | control | summarize | get_info | trending (default: play)"},
                "command": {"type": "STRING", "description": "For action='control': pause | play | mute | unmute | next | fullscreen | captions | forward | back | volume_up | volume_down"},
                "query":   {"type": "STRING", "description": "Search query for play action"},
                "save":    {"type": "BOOLEAN", "description": "Save summary to Notepad (summarize only)"},
                "region":  {"type": "STRING", "description": "Country code for trending e.g. TR, US"},
                "url":     {"type": "STRING", "description": "Video URL for get_info action"},
            },
            "required": []
        }
    },
    {
        "name": "screen_process",
        "description": (
            "Captures and analyzes the screen or webcam image. "
            "MUST be called when user asks what is on screen, what you see, "
            "analyze my screen, look at camera, etc. "
            "You have NO visual ability without this tool. "
            "The user has MULTIPLE displays: pass screen='1' for the MAIN "
            "(laptop) display, screen='2' when they say secondary/second/"
            "external/other display, screen='all' for everything at once. "
            "Call it IMMEDIATELY with no preamble — it returns the analysis as "
            "TEXT within seconds; deliver that answer naturally in your own voice."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "angle":  {"type": "STRING", "description": "'screen' to capture display, 'camera' for webcam. Default: 'screen'"},
                "screen": {"type": "STRING", "description": "Which display: '1'/'main' = main laptop display (default), '2'/'secondary' = the secondary/external display, 'all' = all displays combined"},
                "text":   {"type": "STRING", "description": "The question or instruction about the captured image"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "voice_id",
        "description": (
            "Your voice recognition (tells the Architect apart from other people). "
            "action='enroll' when the Architect says 'learn my voice' / 'remember my voice'. "
            "action='that_was_me' when he says you mistook HIM for someone else ('that was me', "
            "'it's me, the Architect'). action='remember_guest' with name when a non-Architect "
            "voice tells you their name or he says 'this is Sam' / 'remember her voice as Sarah'. "
            "action='set_gender' with gender (and name if they mean a named person) when anyone "
            "corrects how someone should be addressed ('I'm a man', 'she's a woman'). "
            "action='forget_guest' with name. action='status' for 'who's talking' / 'do you know my voice'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "enroll | that_was_me | remember_guest | set_gender | forget_guest | status"},
                "name":   {"type": "STRING", "description": "The guest's name for remember_guest / set_gender / forget_guest"},
                "gender": {"type": "STRING", "description": "male or female, only when someone said so: for set_gender and remember_guest"}
            },
            "required": ["action"]
        }
    },
    {
        "name": "click_on_screen",
        "description": (
            "CLICK a visible on-screen element by describing it. This moves the "
            "REAL mouse using vision, so it works on ANY app or website and "
            "succeeds where in-page selector clicking fails. Use it whenever the "
            "user wants to click/press/tap something they can SEE, especially in "
            "the browser: 'skip the ad', 'click the Login button', 'press Allow', "
            "'close this popup', 'click the blue Post button'. The element must be "
            "visible on screen right now. Set double=true for a double-click."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "description": {"type": "STRING", "description": "What to click, as the user would describe it on screen (e.g. 'Skip Ad button', 'the X to close the dialog', 'Log In')"},
                "double":      {"type": "BOOLEAN", "description": "true for a double-click (default false)"}
            },
            "required": ["description"]
        }
    },
    {
        "name": "computer_settings",
        "description": (
            "Controls the computer: volume, brightness, window management, keyboard shortcuts, "
            "typing text on screen, closing apps, fullscreen, dark mode, WiFi, restart, shutdown, "
            "scrolling, tab management, zoom, screenshots, lock screen, refresh/reload page. "
            "Use for ANY single computer control command. NEVER route to agent_task. "
            "SCREEN BRIGHTNESS (the laptop's own screen, same effect as the Fn keys): "
            "action='brightness' with value='80' (set), '+20' / '-20' (change), 'max' / 'min', "
            "or no value to read the current level; action='brightness_up' / 'brightness_down' "
            "steps 10%. The result states the real new level: report that number. "
            "Never try brightness through computer_control hotkeys."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "The action to perform"},
                "description": {"type": "STRING", "description": "Natural language description of what to do"},
                "value":       {"type": "STRING", "description": "Optional value: volume level, brightness level (0-100, +N, -N, max, min), text to type, etc."}
            },
            "required": []
        }
    },
    {
        "name": "browser_control",
        "description": (
            "YOUR OWN BROWSER WINDOW (a dedicated Brave with its own tabs and logins, "
            "separate from the Architect's personal Brave) plus control of web pages. "
            "Use for: 'open <website>', 'open a browser / your browser', 'what tabs are open', 'switch to the <x> tab', 'close that tab', "
            "'save these tabs as <name>', 'open my <name> tabs', 'restore my tabs', and "
            "clicking/typing/scrolling/reading the page. Opening a page = action='go_to' (url or "
            "search words; opens a new tab in your window). MAPS, PLACES AND DIRECTIONS: use the "
            "map_window tool instead, never this one. action='show' brings your window up "
            "(reopening last session's tabs if it was closed). Tabs are remembered across restarts. "
            "Pass browser='mine' ONLY if the user explicitly says THEIR OWN browser; pass another "
            "browser only if they name one ('in Edge'). For YouTube use youtube_video instead."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "go_to | search | map | show | list_tabs | switch_tab | close_tab | new_tab | save_tabs | open_saved_tabs | restore_tabs | saved_tabs | close | click | type | scroll | fill_form | smart_click | smart_type | get_text | get_url | press | screenshot | back | forward | reload | switch | list_browsers | close_all"},
                "browser":     {"type": "STRING", "description": "Omit = your own window (default). 'mine' = the Architect's personal Brave (only when he says so). Or: chrome | edge | firefox | opera | vivaldi."},
                "screen":      {"type": "STRING", "description": "Display for go_to/map/show: '1' = main laptop screen, '2' = secondary. Only when the user names one."},
                "tab":         {"type": "STRING", "description": "switch_tab/close_tab: a number from list_tabs, or words from the tab's title/site (e.g. 'maps', 'gmail'). Omit = current tab."},
                "name":        {"type": "STRING", "description": "Tab group name for save_tabs / open_saved_tabs (e.g. 'research')"},
                "destination": {"type": "STRING", "description": "map: where to get directions TO"},
                "origin":      {"type": "STRING", "description": "map: directions FROM (omit = current location)"},
                "mode":        {"type": "STRING", "description": "map: driving | walking | bicycling | transit"},
                "url":         {"type": "STRING", "description": "URL (or plain words to search) for go_to / new_tab"},
                "query":       {"type": "STRING", "description": "Search words for search, or the place for map"},
                "engine":      {"type": "STRING", "description": "Search engine: google | bing | duckduckgo | yandex (default: google)"},
                "selector":    {"type": "STRING", "description": "CSS selector for click/type"},
                "text":        {"type": "STRING", "description": "Text to click or type"},
                "description": {"type": "STRING", "description": "Element description for smart_click/smart_type"},
                "direction":   {"type": "STRING", "description": "up | down for scroll"},
                "amount":      {"type": "INTEGER", "description": "Scroll amount in pixels (default: 500)"},
                "key":         {"type": "STRING", "description": "Key name for press action (e.g. Enter, Escape, F5)"},
                "path":        {"type": "STRING", "description": "Save path for screenshot"},
                "incognito":   {"type": "BOOLEAN", "description": "Open in private/incognito mode"},
                "clear_first": {"type": "BOOLEAN", "description": "Clear field before typing (default: true)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "file_controller",
        "description": "Manages files and folders: list, create, delete, move, copy, rename, read, write, find, disk usage.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "list | create_file | create_folder | delete | move | copy | rename | read | write | find | largest | disk_usage | organize_desktop | info"},
                "path":        {"type": "STRING", "description": "File/folder path or shortcut: desktop, downloads, documents, home"},
                "destination": {"type": "STRING", "description": "Destination path for move/copy"},
                "new_name":    {"type": "STRING", "description": "New name for rename"},
                "content":     {"type": "STRING", "description": "Content for create_file/write"},
                "name":        {"type": "STRING", "description": "File name to search for"},
                "extension":   {"type": "STRING", "description": "File extension to search (e.g. .pdf)"},
                "count":       {"type": "INTEGER", "description": "Number of results for largest"},
                "overwrite":   {"type": "BOOLEAN", "description": "Set true to replace an existing file on write/create_file (only after the user confirms)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "desktop_control",
        "description": "Controls the desktop: wallpaper, organize, clean, list, stats.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "wallpaper | wallpaper_url | organize | clean | list | stats | task"},
                "path":   {"type": "STRING", "description": "Image path for wallpaper"},
                "url":    {"type": "STRING", "description": "Image URL for wallpaper_url"},
                "mode":   {"type": "STRING", "description": "by_type or by_date for organize"},
                "task":   {"type": "STRING", "description": "Natural language desktop task"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "code_helper",
        "description": "Writes, edits, explains, runs, or builds code files.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "write | edit | explain | run | build | auto (default: auto)"},
                "description": {"type": "STRING", "description": "What the code should do or what change to make"},
                "language":    {"type": "STRING", "description": "Programming language (default: python)"},
                "output_path": {"type": "STRING", "description": "Where to save the file"},
                "file_path":   {"type": "STRING", "description": "Path to existing file for edit/explain/run/build"},
                "code":        {"type": "STRING", "description": "Raw code string for explain"},
                "args":        {"type": "STRING", "description": "CLI arguments for run/build"},
                "timeout":     {"type": "INTEGER", "description": "Execution timeout in seconds (default: 30)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "dev_agent",
        "description": "Builds complete multi-file projects from scratch: plans, writes files, installs deps, opens VSCode, runs and fixes errors.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "description":  {"type": "STRING", "description": "What the project should do"},
                "language":     {"type": "STRING", "description": "Programming language (default: python)"},
                "project_name": {"type": "STRING", "description": "Optional project folder name"},
                "timeout":      {"type": "INTEGER", "description": "Run timeout in seconds (default: 30)"},
            },
            "required": ["description"]
        }
    },
    {
        "name": "agent_task",
        "description": (
            "Executes complex multi-step tasks requiring multiple different tools. "
            "Examples: 'research X and save to file', 'find and organize files'. "
            "DO NOT use for single commands. NEVER use for Steam/Epic — use game_updater."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "goal":     {"type": "STRING", "description": "Complete description of what to accomplish"},
                "priority": {"type": "STRING", "description": "low | normal | high (default: normal)"}
            },
            "required": ["goal"]
        }
    },
    {
        "name": "computer_control",
        "description": "Direct computer control: type, click, hotkeys, scroll, move mouse, screenshots, find elements on screen.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "type | smart_type | click | double_click | right_click | hotkey | press | scroll | move | copy | paste | screenshot | wait | clear_field | focus_window | screen_find | screen_click | random_data | user_data"},
                "text":        {"type": "STRING", "description": "Text to type or paste"},
                "x":           {"type": "INTEGER", "description": "X coordinate"},
                "y":           {"type": "INTEGER", "description": "Y coordinate"},
                "keys":        {"type": "STRING", "description": "Key combination e.g. 'ctrl+c'"},
                "key":         {"type": "STRING", "description": "Single key e.g. 'enter'"},
                "direction":   {"type": "STRING", "description": "up | down | left | right"},
                "amount":      {"type": "INTEGER", "description": "Scroll amount (default: 3)"},
                "seconds":     {"type": "NUMBER",  "description": "Seconds to wait"},
                "title":       {"type": "STRING",  "description": "Window title for focus_window"},
                "description": {"type": "STRING",  "description": "Element description for screen_find/screen_click"},
                "type":        {"type": "STRING",  "description": "Data type for random_data"},
                "field":       {"type": "STRING",  "description": "Field for user_data: name|email|city"},
                "clear_first": {"type": "BOOLEAN", "description": "Clear field before typing (default: true)"},
                "path":        {"type": "STRING",  "description": "Save path for screenshot"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "game_updater",
        "description": (
            "THE ONLY tool for ANY Steam or Epic Games request. "
            "Use for: installing, downloading, updating games, listing installed games, "
            "checking download status, scheduling updates. "
            "ALWAYS call directly for any Steam/Epic/game request. "
            "NEVER use agent_task, browser_control, or web_search for Steam/Epic."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":    {"type": "STRING",  "description": "update | install | list | download_status | schedule | cancel_schedule | schedule_status (default: update)"},
                "platform":  {"type": "STRING",  "description": "steam | epic | both (default: both)"},
                "game_name": {"type": "STRING",  "description": "Game name (partial match supported)"},
                "app_id":    {"type": "STRING",  "description": "Steam AppID for install (optional)"},
                "hour":      {"type": "INTEGER", "description": "Hour for scheduled update 0-23 (default: 3)"},
                "minute":    {"type": "INTEGER", "description": "Minute for scheduled update 0-59 (default: 0)"},
                "shutdown_when_done": {"type": "BOOLEAN", "description": "Shut down PC when download finishes"},
            },
            "required": []
        }
    },
    {
        "name": "flight_finder",
        "description": "Searches Google Flights and speaks the best options.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origin":      {"type": "STRING",  "description": "Departure city or airport code"},
                "destination": {"type": "STRING",  "description": "Arrival city or airport code"},
                "date":        {"type": "STRING",  "description": "Departure date (any format)"},
                "return_date": {"type": "STRING",  "description": "Return date for round trips"},
                "passengers":  {"type": "INTEGER", "description": "Number of passengers (default: 1)"},
                "cabin":       {"type": "STRING",  "description": "economy | premium | business | first"},
                "save":        {"type": "BOOLEAN", "description": "Save results to Notepad"},
            },
            "required": ["origin", "destination", "date"]
        }
    },
    {
        "name": "shutdown_jarvis",
        "description": (
            "Shuts down the assistant completely. "
            "Call this when the user expresses intent to end the conversation, "
            "close the assistant, say goodbye, or stop Jarvis. "
            "The user can say this in ANY language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        }
    },
    {
    "name": "file_processor",
    "description": (
        "Processes any file that the user has uploaded or dropped onto the interface. "
        "Use this when the user refers to an uploaded file and wants an action on it. "
        "Supports: images (describe/ocr/resize/compress/convert), "
        "PDFs (summarize/extract_text/to_word), "
        "Word docs & text files (summarize/fix/reformat/translate), "
        "CSV/Excel (analyze/stats/filter/sort/convert), "
        "JSON/XML (validate/format/analyze), "
        "code files (explain/review/fix/optimize/run/document/test), "
        "audio (transcribe/trim/convert/info), "
        "video (trim/extract_audio/extract_frame/compress/transcribe/info), "
        "archives (list/extract), "
        "presentations (summarize/extract_text). "
        "ALWAYS call this tool when a file has been uploaded and the user gives a command about it. "
        "If the user's command is ambiguous, pick the most logical action for that file type."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "file_path": {
                "type": "STRING",
                "description": "Full path to the uploaded file. Leave empty to use the currently uploaded file."
            },
            "action": {
                "type": "STRING",
                "description": (
                    "What to do with the file. Examples by type:\n"
                    "image: describe | ocr | resize | compress | convert | info\n"
                    "pdf: summarize | extract_text | to_word | info\n"
                    "docx/txt: summarize | fix | reformat | translate_hint | word_count | to_bullet\n"
                    "csv/excel: analyze | stats | filter | sort | convert | info\n"
                    "json: validate | format | analyze | to_csv\n"
                    "code: explain | review | fix | optimize | run | document | test\n"
                    "audio: transcribe | trim | convert | info\n"
                    "video: trim | extract_audio | extract_frame | compress | transcribe | info | convert\n"
                    "archive: list | extract\n"
                    "pptx: summarize | extract_text | analyze"
                )
            },
            "instruction": {
                "type": "STRING",
                "description": "Free-form instruction if action doesn't cover it. E.g. 'translate this to Turkish', 'find all email addresses'"
            },
            "format": {
                "type": "STRING",
                "description": "Target format for conversion. E.g. 'mp3', 'pdf', 'csv', 'png'"
            },
            "width":     {"type": "INTEGER", "description": "Target width for image resize"},
            "height":    {"type": "INTEGER", "description": "Target height for image resize"},
            "scale":     {"type": "NUMBER",  "description": "Scale factor for image resize (e.g. 0.5)"},
            "quality":   {"type": "INTEGER", "description": "Quality 1-100 for image/video compress"},
            "start":     {"type": "STRING",  "description": "Start time for trim: seconds or HH:MM:SS"},
            "end":       {"type": "STRING",  "description": "End time for trim: seconds or HH:MM:SS"},
            "timestamp": {"type": "STRING",  "description": "Timestamp for video frame extraction HH:MM:SS"},
            "column":    {"type": "STRING",  "description": "Column name for CSV filter/sort"},
            "value":     {"type": "STRING",  "description": "Filter value for CSV filter"},
            "condition": {"type": "STRING",  "description": "Filter condition: equals|contains|gt|lt"},
            "ascending": {"type": "BOOLEAN", "description": "Sort order for CSV sort (default: true)"},
            "save":      {"type": "BOOLEAN", "description": "Save result to file (default: true)"},
            "destination": {"type": "STRING", "description": "Output folder for archive extract"},
        },
        "required": []
    }
},
    {
        "name": "save_memory",
        "description": (
            "Save an important personal fact about the user to long-term memory. "
            "Call this silently whenever the user reveals something worth remembering: "
            "name, age, city, job, preferences, hobbies, relationships, projects, or future plans. "
            "Do NOT call for: weather, reminders, searches, or one-time commands. "
            "Do NOT announce that you are saving — just call it silently. "
            "Values must be in English regardless of the conversation language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {
                    "type": "STRING",
                    "description": (
                        "identity — name, age, birthday, city, job, language, nationality | "
                        "preferences — favorite food/color/music/film/game/sport, hobbies | "
                        "projects — active projects, goals, things being built | "
                        "relationships — friends, family, partner, colleagues | "
                        "wishes — future plans, things to buy, travel dreams | "
                        "notes — habits, schedule, anything else worth remembering"
                    )
                },
                "key":   {"type": "STRING", "description": "Short snake_case key (e.g. name, favorite_food, sister_name)"},
                "value": {"type": "STRING", "description": "Concise value in English (e.g. Alex, pizza, older sister)"},
            },
            "required": ["category", "key", "value"]
        }
    },
    {
        "name": "obsidian_vault",
        "description": (
            "Access the Architect's Obsidian vault — the command center for all his businesses. "
            "Use when he asks about projects, tasks, business status, progress, what's next, "
            "or wants insights from his notes. Its top-level folders are his projects. "
            "Use 'briefing' for a full status overview + insights. Use 'tasks' for open to-dos. "
            "Use 'search' to find anything by keyword. "
            "FULL EDITING: read (whole note, or one heading via section), headings (outline), "
            "create (new note), append (end of note, or under a heading via section), "
            "replace (find -> replace exact text), edit_section (rewrite/append/prepend under a heading), "
            "add_task, complete_task, write (rewrite the WHOLE note: only after reading it), "
            "move (rename or move: new_path), delete (goes to the vault trash; first call returns a "
            "confirmation request, call again with confirmed='yes' only after he says yes), "
            "make_folder, undo (reverts your last vault change), history (your recent changes). "
            "Every change is backed up and the result names the exact note: tell him which note you changed."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":    {"type": "STRING", "description": "read | list | search | headings | tasks | briefing | projects | create | append | replace | edit_section | add_task | complete_task | write | move | delete | make_folder | undo | history"},
                "path":      {"type": "STRING", "description": "Note path or name ('Projects/Plan', 'Plan'). For create: 'Folder/Name'."},
                "query":     {"type": "STRING", "description": "Search query (for search)"},
                "content":   {"type": "STRING", "description": "Markdown text to write, append, put in a section, or the new task"},
                "task_text": {"type": "STRING", "description": "Task text to mark done or to add"},
                "section":   {"type": "STRING", "description": "Heading name to read or edit under (read, append, edit_section, add_task)"},
                "mode":      {"type": "STRING", "description": "edit_section mode: replace | append | prepend"},
                "find":      {"type": "STRING", "description": "replace: exact existing text to find (copy it from a read)"},
                "replace":   {"type": "STRING", "description": "replace: the new text"},
                "replace_all": {"type": "STRING", "description": "replace: 'yes' to change every occurrence"},
                "new_path":  {"type": "STRING", "description": "move: new name, or Folder/Name"},
                "confirmed": {"type": "STRING", "description": "delete: 'yes' ONLY after the Architect confirmed"},
                "start":     {"type": "STRING", "description": "read: character offset for the next page of a long note"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "map_window",
        "description": (
            "THE MAP WINDOW: a separate Google Maps window that stays open and that you drive "
            "fully by voice. Use it IMMEDIATELY, with no follow-up questions, whenever the Architect "
            "says 'show me / open / where is / take me to / map of <place>' (action='open', query=the "
            "place exactly as he said it, add city/country only if he said it) or asks for directions "
            "(action='directions', destination, optional origin and mode). A new place reuses the same "
            "window. Then: zoom_in / zoom_out (amount = levels, default 1), pan (direction north/south/"
            "east/west/up/down/left/right, amount 'a little' or 'a lot'), satellite / terrain / roadmap, "
            "where (what the map is showing), fullscreen, exit_fullscreen, maximize, minimize, show, "
            "left_half, right_half, small, medium, large, size (value='40 percent'), bigger, smaller, "
            "corner, screen (value='2' moves it to another monitor), close."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "open | directions | zoom_in | zoom_out | pan | satellite | terrain | roadmap | where | fullscreen | exit_fullscreen | maximize | minimize | show | left_half | right_half | small | medium | large | size | bigger | smaller | corner | screen | close"},
                "query":       {"type": "STRING", "description": "open: the place, exactly as he said it ('Eiffel Tower', 'Central Park New York')"},
                "destination": {"type": "STRING", "description": "directions: where to"},
                "origin":      {"type": "STRING", "description": "directions: from where (omit = current location)"},
                "mode":        {"type": "STRING", "description": "directions: driving | walking | bicycling | transit"},
                "direction":   {"type": "STRING", "description": "pan: north | south | east | west | up | down | left | right"},
                "amount":      {"type": "STRING", "description": "zoom: number of levels. pan: 'a little' | 'a lot'"},
                "value":       {"type": "STRING", "description": "size: '40 percent' etc. screen: monitor number"},
                "screen":      {"type": "STRING", "description": "open/directions: monitor to show it on, only if he names one"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "ai_brains",
        "description": (
            "Which AI models (LLMs) you think with for tools, planning, vision and summaries: "
            "Gemini, Groq, Cerebras, OpenRouter, Mistral, GitHub Models, Claude, Claude Code, "
            "OpenAI, Grok, DeepSeek, local Ollama. Use when the Architect asks which brain/model "
            "you are using, says 'use Claude / use Groq / go local', 'use the fastest', 'use the "
            "best', 'automatic', or 'test Groq'. Your own voice always stays Gemini Live."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "status | mode | use | backup | enable | disable | test"},
                "value":  {"type": "STRING", "description": "mode: auto | best | fastest. use/enable/disable/test: brain name ('claude', 'groq', 'local'). backup: on | off"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "camera_control",
        "description": (
            "Shows or hides a LIVE camera preview inside the JARVIS interface. "
            "Use when the user says: 'open the camera', 'show the camera', "
            "'let me see myself', 'turn on the webcam' → action=on. "
            "'close the camera', 'camera off' → action=off. "
            "It opens FULL (fills the whole animation area). "
            "'make the camera small / smaller / corner' → action=small. "
            "'camera full screen / bigger / fill the screen' → action=full. "
            "This only displays the feed in the UI — use screen_process with "
            "angle='camera' when the user wants you to ANALYZE what the camera sees."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "on | off | full | small"}
            },
            "required": ["action"]
        }
    },
    {
        "name": "claude_code",
        "description": (
            "Relays an instruction to the Architect's Claude Code desktop app so it works on his code. "
            "ONLY call this when he EXPLICITLY directs an instruction AT Claude Code — e.g. "
            "'tell Claude Code to add X', 'have Claude Code fix Y', 'send to my <project> session: Z', "
            "'on the <project> project, make...'. "
            "Do NOT call this when he is just talking TO YOU, describing a problem, venting about "
            "an error, or mentioning Claude Code / Ollama / Llama / a bug in passing — that is "
            "ordinary conversation, answer it yourself. If it is at all unclear whether he wants "
            "something SENT to Claude Code, ASK him first ('Shall I send that to Claude Code, sir?') "
            "and do NOT call the tool until he confirms. "
            "Put the FULL technical request in 'instruction' (clear English), and the project he "
            "names in 'session' (omit for the active window)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "instruction": {"type": "STRING", "description": "The full build/fix/change request to send to Claude Code, in clear English"},
                "session":     {"type": "STRING", "description": "Project/session name to target (matched against the Claude Code window title). Omit for the active window."},
            },
            "required": ["instruction"]
        }
    },
    {
        "name": "gmail_control",
        "description": (
            "Reads, searches and sends the Architect's Gmail. Use when he asks about "
            "his email, inbox, unread mail, a message from someone, or wants to send "
            "an email. action='inbox' lists recent, 'unread' lists unseen, "
            "'search' uses Gmail search syntax (from:, subject:, newer_than:2d...), "
            "'read' reads one message by number from the last listing, "
            "'send' sends (gather to/subject/body from him first, confirm before sending)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":  {"type": "STRING", "description": "inbox | unread | search | read | send"},
                "query":   {"type": "STRING", "description": "Gmail search query (search only)"},
                "count":   {"type": "INTEGER", "description": "How many emails to list (default 5)"},
                "index":   {"type": "INTEGER", "description": "Email number from last listing (read only)"},
                "to":      {"type": "STRING", "description": "Recipient address (send only)"},
                "subject": {"type": "STRING", "description": "Subject line (send only)"},
                "body":    {"type": "STRING", "description": "Message body (send only)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "night_shift",
        "description": (
            "The overnight work queue — JARVIS runs these tasks autonomously while the "
            "Architect sleeps and prepares a morning report. Use when he says 'tonight, do X', "
            "'while I sleep, ...', 'add to the night shift', or in the morning asks "
            "'what did you do last night?' (action='report'). "
            "runner='claude' sends a coding task to the Claude Code CLI in a project folder; "
            "default runner='jarvis' uses my own agent. "
            "action='run_now' starts the shift immediately."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":  {"type": "STRING", "description": "add | list | remove | clear | schedule | enable | disable | run_now | report"},
                "goal":    {"type": "STRING", "description": "The task to run tonight (add only)"},
                "runner":  {"type": "STRING", "description": "jarvis (default) or claude — claude is for coding tasks"},
                "project": {"type": "STRING", "description": "Project folder path for claude runner"},
                "index":   {"type": "INTEGER", "description": "Task number to remove"},
                "hour":    {"type": "INTEGER", "description": "Shift start hour 0-23 (schedule only)"},
                "minute":  {"type": "INTEGER", "description": "Shift start minute 0-59 (schedule only)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "dashboard_control",
        "description": (
            "Opens the JARVIS web dashboard (command deck with emails, vault, projects, "
            "system stats and my neural core visual). Use when the Architect says "
            "'open the dashboard', 'show me the command deck', 'put the dashboard on screen 2', etc. "
            "This dashboard IS your own window (the JARVIS window). Also use it for "
            "'move yourself / your window to the second screen', 'make yourself bigger / full screen', "
            "'shrink your window'. If the window is already open it is MOVED and RESIZED, "
            "never opened a second time. Do not use open_app for your own window."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "screen": {"type": "STRING", "description": "Target display: '1', '2' or '3'. Omit to stay on the current one."},
                "size":   {"type": "STRING", "description": "full (maximized) | large | normal | small. Omit to keep the current size."}
            },
            "required": []
        }
    },
]

class JarvisLive:

    def __init__(self, ui: JarvisUI):
        self.ui             = ui
        self.session        = None
        self.audio_in_queue = None
        self.out_queue      = None
        self._loop          = None
        self._is_speaking   = False
        self._speaking_lock = threading.Lock()
        self._local_voice   = None     # the free backup voice, while it runs
        self._resume_handle = None     # Gemini Live session-resumption handle
        self._rotating      = False    # a GoAway handover is pending
        self._tg            = None
        self.ui.on_text_command = self._on_text_command
        self._turn_done_event: asyncio.Event | None = None
        self._has_greeted   = False   # Architect greeting fires once per launch
        # ── Claude Code control: pending auto-submit (cancellable by voice) ──
        self._cc_pending      = False
        self._cc_cancel       = threading.Event()
        self._cc_target_title = ""
        # Voice recognition: notes go into the live session, enrollment
        # results are spoken by JARVIS.
        VOICE.note_sink  = self._voice_note
        VOICE.speak_sink = self.speak

    def _voice_note(self, text: str):
        """Slip a [VOICE ID] note into the live session as realtime text, so
        it joins the person's CURRENT turn instead of starting a new one."""
        if not self._loop or not self.session:
            return
        asyncio.run_coroutine_threadsafe(
            self.session.send_realtime_input(text=text), self._loop
        )

    def _on_text_command(self, text: str):
        lv = getattr(self, "_local_voice", None)
        if lv is not None:                 # backup voice is active
            lv.submit_text(text, typed=True)
            return
        if not self._loop or not self.session:
            return
        if VOICE.heard_typed_command():
            text = "[VOICE ID: the Architect himself typed this] " + text
        asyncio.run_coroutine_threadsafe(
            self.session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part(text=text)]),
                turn_complete=True
            ),
            self._loop
        )

    def set_speaking(self, value: bool):
        # Called for EVERY audio chunk JARVIS plays. Only act when it actually
        # changes: re-announcing "SPEAKING" per chunk printed a log line and
        # pushed a dashboard message each time (2000+ per few answers), right
        # in front of the speaker write, which made his voice stutter/lag.
        with self._speaking_lock:
            changed = self._is_speaking != value
            self._is_speaking = value
        if not changed:
            return
        VOICE.on_speaking(value)
        if value:
            self.ui.set_state("SPEAKING")
        elif self.ui.muted:
            self.ui.set_state("MUTED")    # don't leave the HUD stuck on SPEAKING
        else:
            self.ui.set_state("LISTENING")

    def speak(self, text: str):
        lv = getattr(self, "_local_voice", None)
        if lv is not None:
            lv.submit_text(text, typed=False)
            return
        if not self._loop or not self.session:
            return
        asyncio.run_coroutine_threadsafe(
            self.session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part(text=text)]),
                turn_complete=True
            ),
            self._loop
        )

    def speak_error(self, tool_name: str, error: str):
        short = str(error)[:120]
        self.ui.write_log(f"ERR: {tool_name} — {short}")
        self.speak(f"Sir, {tool_name} encountered an error. {short}")

    def _build_config(self) -> types.LiveConnectConfig:
        from datetime import datetime

        memory     = load_memory()
        mem_str    = format_memory_for_prompt(memory)
        sys_prompt = _load_system_prompt()

        try:
            history_str = load_history_for_prompt()
        except Exception:
            history_str = ""

        try:
            lessons_str = load_lessons_for_prompt()
        except Exception:
            lessons_str = ""

        now      = datetime.now()
        time_str = now.strftime("%A, %B %d, %Y — %I:%M %p")
        time_ctx = (
            f"[CURRENT DATE & TIME]\n"
            f"Right now it is: {time_str}\n"
            f"Use this to calculate exact times for reminders.\n\n"
        )

        parts = [time_ctx]
        if mem_str:
            parts.append(mem_str)
        if history_str:
            parts.append(history_str)
        if lessons_str:
            parts.append(lessons_str)
        parts.append(sys_prompt)

        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            output_audio_transcription={},
            input_audio_transcription={},
            system_instruction="\n".join(parts),
            tools=[{"function_declarations": TOOL_DECLARATIONS}],
            # Resume the SAME conversation after Google rotates the connection
            # (GoAway), and compress old context so a long chat never hits the
            # session limit that used to kill the link with error 1008.
            session_resumption=types.SessionResumptionConfig(handle=getattr(self, "_resume_handle", None)),
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()),
            # Default voice-activity detection — the known-good setting.
            # (A custom END_SENSITIVITY_LOW + long silence window combined
            # with the old mic gate is what made JARVIS deaf; both removed.)
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        # Deep male voices worth auditioning for the JARVIS
                        # timbre: Charon (default), Orus, Iapetus, Alnilam.
                        # Swap without code edits:  set JARVIS_VOICE_NAME=Orus
                        voice_name=os.environ.get("JARVIS_VOICE_NAME", "Charon")
                    )
                )
            ),
        )

    # ── Claude Code control ───────────────────────────────────────────
    def _claude_window_titles(self) -> set:
        """Titles of windows owned by the Claude Code app PROCESS (claude.exe).
        Matching by process — not title text — avoids false hits on Obsidian's
        Obsidian vault window, Brave tabs, etc. (the app titles every window
        just 'Claude', so the title alone is ambiguous)."""
        titles = set()
        try:
            import win32gui, win32process, psutil
            def _cb(hwnd, _):
                if not win32gui.IsWindowVisible(hwnd):
                    return
                try:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    pname = psutil.Process(pid).name().lower()
                except Exception:
                    return
                if pname in ("claude.exe", "claude"):
                    t = win32gui.GetWindowText(hwnd)
                    if t:
                        titles.add(t)
            win32gui.EnumWindows(_cb, None)
        except Exception:
            pass
        return titles

    def _find_claude_window(self, session_hint: str = ""):
        """Return the Claude Code app window to type into. Prefers the
        currently-active Claude window; the app titles every window 'Claude',
        so the project hint can only refine if a future title includes it."""
        try:
            import pygetwindow as gw
        except Exception:
            return None

        cc_titles = self._claude_window_titles()
        wins = [w for w in gw.getAllWindows() if w.title and w.visible]

        if cc_titles:
            claude_wins = [w for w in wins if w.title in cc_titles]
        else:
            # Fallback if pywin32 lookup failed: title must contain 'claude'
            # but exclude known impostors.
            _bad = ("vault", "obsidian", "brave", "chrome", "youtube",
                    "visual studio", "- code")
            claude_wins = [w for w in wins
                           if "claude" in w.title.lower()
                           and not any(b in w.title.lower() for b in _bad)]
        if not claude_wins:
            return None

        hint = (session_hint or "").lower().strip()
        # If a future title actually carries the project name, honour the hint
        if hint:
            for w in claude_wins:
                if hint in w.title.lower():
                    return w
        # Otherwise prefer the window that's already in front
        try:
            active = gw.getActiveWindow()
            if active and active.title in {w.title for w in claude_wins}:
                return active
        except Exception:
            pass
        return claude_wins[0]

    def _send_to_claude_code(self, instruction: str, session: str = "") -> str:
        """Focus the target Claude Code window and paste the instruction,
        then arm a cancellable auto-submit. Returns a result that tells
        Gemini to read the instruction back to the Architect."""
        try:
            import pygetwindow as gw   # noqa: F401
            import pyperclip
            import pyautogui
        except Exception as e:
            return f"I can't drive Claude Code — automation libraries are missing ({e})."

        import time as _t
        win = self._find_claude_window(session)
        if win is None:
            # Claude Code isn't open — launch it, then wait for its window.
            try:
                from actions.open_app import launch_claude_code
                if launch_claude_code():
                    self.ui.write_log("Claude Code wasn't open — launching it…")
                    for _ in range(16):   # up to ~8s for the window to appear
                        _t.sleep(0.5)
                        win = self._find_claude_window(session)
                        if win is not None:
                            break
            except Exception as e:
                print(f"[claude_code] auto-launch failed: {e}")
        if win is None:
            where = f" matching '{session}'" if session else ""
            return (f"I couldn't find or open a Claude Code window{where}, sir. "
                    f"Is the Claude Code app installed?")

        try:
            if win.isMinimized:
                win.restore()
            win.activate()
        except Exception:
            pass
        _t.sleep(0.45)   # let focus settle on the prompt box

        try:
            pyperclip.copy(instruction)
            pyautogui.hotkey("ctrl", "v")
        except Exception as e:
            return f"I focused {win.title[:40]} but couldn't type the instruction ({e})."

        # Arm the cancellable auto-submit
        self._cc_cancel.clear()
        self._cc_pending      = True
        self._cc_target_title = win.title
        threading.Thread(
            target=self._cc_autosubmit, args=(win.title,), daemon=True
        ).start()

        where = f"the {session} session" if session else "your Claude Code session"
        self.ui.write_log(f"Claude Code → typed into '{win.title[:40]}'")
        return (
            f"I've typed it into {where}. Read this instruction back to the "
            f"Architect word-for-word, then tell him you'll send it in a moment unless he "
            f"says stop:\n\"{instruction}\""
        )

    def _cc_autosubmit(self, title: str):
        """Wait until JARVIS finishes reading the instruction back, then give
        a short 'say stop' window before pressing Enter on the target window."""
        import time as _t
        try:
            # Let the read-back start, then wait until JARVIS stops speaking
            # (the mic is muted while he speaks, so the cancel window must
            #  open only AFTER he finishes).
            _t.sleep(0.8)
            waited = 0.0
            while self._is_speaking and waited < 18.0:
                _t.sleep(0.2); waited += 0.2

            # ~3.5s live "say stop" window
            for _ in range(35):
                if self._cc_cancel.is_set():
                    self._cc_pending = False
                    self.ui.write_log("Claude Code: submit cancelled.")
                    self.ui.clear_activity()
                    return
                _t.sleep(0.1)

            if self._cc_cancel.is_set():
                self._cc_pending = False
                self.ui.clear_activity()
                return

            # Re-focus the exact target window, then submit
            import pygetwindow as gw
            import pyautogui
            wins = [w for w in gw.getAllWindows() if w.title == title]
            if wins:
                try:
                    if wins[0].isMinimized:
                        wins[0].restore()
                    wins[0].activate()
                except Exception:
                    pass
                _t.sleep(0.35)
            pyautogui.press("enter")
            self.ui.write_log("Claude Code: instruction sent. ✅")
        except Exception as e:
            self.ui.write_log(f"Claude Code submit failed: {e}")
        finally:
            self._cc_pending = False
            self.ui.clear_activity()

    async def _execute_tool(self, fc) -> types.FunctionResponse:
        name = fc.name
        args = dict(fc.args or {})

        print(f"[JARVIS] 🔧 {name}  {args}")
        self.ui.set_state("THINKING")

        if name == "save_memory":
            category = args.get("category", "notes")
            key      = args.get("key", "")
            value    = args.get("value", "")
            if key and value:
                update_memory({category: {key: {"value": value}}})
                print(f"[Memory] 💾 save_memory: {category}/{key} = {value}")
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": "ok", "silent": True}
            )

        loop   = asyncio.get_event_loop()
        result = "Done."

        # ── Show what JARVIS is doing on the HUD (animated banner) ──
        _ACTIVITY_LABELS = {
            "open_app":          "Opening application",
            "web_search":        "Searching the web",
            "weather_report":    "Checking the weather",
            "browser_control":   "Controlling the browser",
            "file_controller":   "Working with files",
            "file_processor":    "Processing your file",
            "send_message":      "Sending the message",
            "reminder":          "Setting the reminder",
            "youtube_video":     "Working with YouTube",
            "screen_process":    "Analyzing what I see",
            "click_on_screen":   "Clicking on screen",
            "voice_id":          "Recognising voices",
            "computer_settings": "Adjusting settings",
            "desktop_control":   "Controlling the desktop",
            "code_helper":       "Writing code",
            "dev_agent":         "Building the project",
            "agent_task":        "Planning the task",
            "computer_control":  "Controlling the computer",
            "game_updater":      "Updating games",
            "flight_finder":     "Searching for flights",
            "obsidian_vault":    "Reading your vault",
            "map_window":        "Working the map",
            "ai_brains":         "Switching brains",
            "claude_code":       "Sending to Claude Code",
            "gmail_control":     "Checking your email",
            "night_shift":       "Managing the night shift",
            "dashboard_control": "Opening the dashboard",
        }
        # Agent + claude_code keep working AFTER this returns — they
        # clear the banner themselves when the real work finishes.
        _defer_clear = name in ("agent_task", "claude_code")
        _label = _ACTIVITY_LABELS.get(name)
        if _label:
            self.ui.set_activity(_label)

        try:
            if name == "open_app":
                r = await loop.run_in_executor(None, lambda: open_app(parameters=args, response=None, player=self.ui))
                result = r or f"Opened {args.get('app_name')}."

            elif name == "weather_report":
                r = await loop.run_in_executor(None, lambda: weather_action(parameters=args, player=self.ui))
                result = r or "Weather delivered."

            elif name == "map_window" or (name == "browser_control" and
                                          str(args.get("action", "")).lower() in ("map", "maps", "directions")):
                if name == "browser_control":   # old habit: maps now live in their own window
                    args = dict(args, action="directions" if args.get("destination") else "open")
                r = await loop.run_in_executor(None, lambda: map_window(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "ai_brains":
                r = await loop.run_in_executor(None, lambda: ai_brains(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "browser_control":
                r = await loop.run_in_executor(None, lambda: browser_control(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "file_controller":
                r = await loop.run_in_executor(None, lambda: file_controller(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "send_message":
                r = await loop.run_in_executor(None, lambda: send_message(parameters=args, response=None, player=self.ui, session_memory=None))
                result = r or f"Message sent to {args.get('receiver')}."

            elif name == "reminder":
                r = await loop.run_in_executor(None, lambda: reminder(parameters=args, response=None, player=self.ui))
                result = r or "Reminder set."

            elif name == "youtube_video":
                r = await loop.run_in_executor(None, lambda: youtube_video(parameters=args, response=None, player=self.ui))
                result = r or "Done."

            elif name == "screen_process":
                # v2: one fast vision call; the answer text returns here and
                # the MAIN session speaks it (one voice, full context).
                r = await loop.run_in_executor(
                    None, lambda: screen_process(parameters=args, response=None,
                                                 player=self.ui, session_memory=None)
                )
                result = r or "The vision analysis returned nothing, sir."

            elif name == "click_on_screen":
                r = await loop.run_in_executor(
                    None, lambda: click_on_screen(parameters=args, player=self.ui)
                )
                result = r or "Done."
            elif name == "voice_id":
                r = await loop.run_in_executor(
                    None, lambda: voice_id_action(parameters=args, player=self.ui)
                )
                result = r or "Done."

            elif name == "computer_settings":
                r = await loop.run_in_executor(None, lambda: computer_settings(parameters=args, response=None, player=self.ui))
                result = r or "Done."

            elif name == "desktop_control":
                r = await loop.run_in_executor(None, lambda: desktop_control(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "code_helper":
                r = await loop.run_in_executor(None, lambda: code_helper(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."

            elif name == "dev_agent":
                r = await loop.run_in_executor(None, lambda: dev_agent(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."

            elif name == "agent_task":
                from agent.task_queue import get_queue, TaskPriority
                priority_map = {"low": TaskPriority.LOW, "normal": TaskPriority.NORMAL, "high": TaskPriority.HIGH}
                priority = priority_map.get(args.get("priority", "normal").lower(), TaskPriority.NORMAL)
                # Live step-by-step progress on the HUD; clear when done.
                task_id  = get_queue().submit(
                    goal=args.get("goal", ""), priority=priority, speak=self.speak,
                    status_cb=lambda m: self.ui.set_activity(m),
                    on_done=lambda: self.ui.clear_activity(),
                )
                result   = f"Task started (ID: {task_id})."

            elif name == "web_search":
                r = await loop.run_in_executor(None, lambda: web_search_action(parameters=args, player=self.ui))
                result = r or "Done."
            elif name == "file_processor":
                if not args.get("file_path") and self.ui.current_file:
                    args["file_path"] = self.ui.current_file
                r = await loop.run_in_executor(
                    None,
                    lambda: file_processor(parameters=args, player=self.ui, speak=self.speak)
                )
                result = r or "Done."

            elif name == "computer_control":
                r = await loop.run_in_executor(None, lambda: computer_control(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "game_updater":
                r = await loop.run_in_executor(None, lambda: game_updater(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."

            elif name == "flight_finder":
                r = await loop.run_in_executor(None, lambda: flight_finder(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "camera_control":
                act = (args.get("action") or "").lower().strip()
                size = {"full": "full", "big": "full", "bigger": "full", "fullscreen": "full",
                        "small": "small", "smaller": "small", "corner": "small", "mini": "small"}.get(act)
                cam_on = act != "off"
                if dashboard_bus is not None:
                    # size first, so the panel opens at the right size
                    dashboard_bus.publish("camerasize", size or ("full" if act == "on" else dashboard_bus.camera_size))
                self.ui.show_camera(cam_on)
                if not cam_on:
                    result = "Camera preview closed, sir."
                elif size == "small":
                    result = "Camera moved to the corner, sir."
                else:
                    result = "Camera is live across the display, sir."

            elif name == "obsidian_vault":
                r = await loop.run_in_executor(None, lambda: obsidian_vault(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "gmail_control":
                r = await loop.run_in_executor(None, lambda: gmail_control(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "night_shift":
                r = await loop.run_in_executor(None, lambda: night_shift(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."

            elif name == "dashboard_control":
                if DASHBOARD_AVAILABLE:
                    screen = str(args.get("screen") or "")
                    size   = str(args.get("size") or "")
                    r = await loop.run_in_executor(None, lambda: open_dashboard(screen, size=size))
                    result = r or "Dashboard opened."
                else:
                    result = ("The dashboard module isn't installed, sir — "
                              "fastapi and uvicorn are missing.")

            elif name == "claude_code":
                instruction = (args.get("instruction") or "").strip()
                session     = (args.get("session") or "").strip()
                if not instruction:
                    result = "What would you like me to tell Claude Code to do, sir?"
                    _defer_clear = False
                else:
                    result = await loop.run_in_executor(
                        None, lambda: self._send_to_claude_code(instruction, session)
                    )

            elif name == "shutdown_jarvis":
                # FIRST thing, before anything that could possibly raise:
                # free the microphone — the listen loop sees this within
                # ~100ms and closes the input stream, so the mic is visibly
                # released while the goodbye is still playing. Also stops
                # run() from reconnecting during the exit window.
                SHUTDOWN_EVENT.set()
                self.ui.write_log("SYS: Shutdown requested.")
                self.speak("Goodbye, sir.")
                def _shutdown():
                    import time
                    # HARD BACKSTOP: the process dies within 8s no matter
                    # what the save/close steps do. Shutdown must ALWAYS work.
                    def _hard_kill():
                        time.sleep(8)
                        os._exit(0)
                    threading.Thread(target=_hard_kill, daemon=True).start()

                    t0 = time.monotonic()
                    # Session summary + lessons run IN PARALLEL with the
                    # goodbye speech (not after it) with a strict time budget
                    # — a slow Gemini call can't stretch the shutdown.
                    def _save():
                        try:
                            summarize_and_save()
                        except Exception as e:
                            print(f"[SessionHistory] shutdown save failed: {e}")
                        try:
                            extract_and_save_lessons()
                        except Exception as e:
                            print(f"[Lessons] shutdown extract failed: {e}")
                    saver = threading.Thread(target=_save, daemon=True)
                    saver.start()
                    time.sleep(2.2)   # let "Goodbye, sir" finish playing
                    saver.join(timeout=max(0.5, 4.5 - (time.monotonic() - t0)))
                    # Total shutdown: take the dashboard window down too —
                    # nothing of JARVIS stays on screen.
                    if DASHBOARD_AVAILABLE:
                        try:
                            dashboard_bus.publish("shutdown", True)
                            time.sleep(0.3)
                            from dashboard.server import close_dashboard_windows
                            close_dashboard_windows()
                        except Exception as e:
                            print(f"[Shutdown] window close failed: {e}")
                    os._exit(0)
                threading.Thread(target=_shutdown, daemon=True).start()

            else:
                result = f"Unknown tool: {name}"

        except Exception as e:
            result = f"Tool '{name}' failed: {e}"
            traceback.print_exc()
            self.speak_error(name, e)
            _defer_clear = False   # a failed tool must clear its banner

        if not self.ui.muted:
            self.ui.set_state("LISTENING")
        if not _defer_clear:
            self.ui.clear_activity()

        print(f"[JARVIS] 📤 {name} → {str(result)[:80]}")
        return types.FunctionResponse(
            id=fc.id, name=name,
            response={"result": result}
        )

    async def _send_realtime(self):
        # audio= is the modern wire format; the old media= (media_chunks)
        # is rejected by gemini-3.1-flash-live with close code 1007.
        while True:
            msg = await self.out_queue.get()
            try:
                # A half-closed websocket makes send hang forever, freezing the
                # mic path. Time-box it so a stuck socket triggers reconnect.
                await asyncio.wait_for(
                    self.session.send_realtime_input(
                        audio=types.Blob(data=msg["data"],
                                         mime_type="audio/pcm;rate=16000")
                    ),
                    timeout=10,
                )
            except asyncio.TimeoutError:
                print("[JARVIS] audio send timed out — forcing reconnect")
                raise   # TaskGroup tears down → run() reconnects cleanly

    async def _listen_audio(self):
        print("[JARVIS] 🎤 Mic started")
        loop = asyncio.get_event_loop()

        # Stream ALL audio to Gemini while JARVIS isn't speaking. Do NOT add a
        # client-side noise gate here: Gemini's server-side voice-activity
        # detection needs the continuous stream (INCLUDING your trailing
        # silence) to know you've stopped talking. Dropping silent frames
        # made JARVIS deaf — it never detected end-of-turn. Leave this simple.
        import numpy as _np
        _mic_window = {"peak": 0, "sent": 0, "last_print": 0.0}

        def _enqueue(msg):
            # Runs on the event loop. Drop a 64ms block if Gemini can't keep up
            # rather than let QueueFull flood asyncio's exception handler ~16x/s.
            try:
                self.out_queue.put_nowait(msg)
            except asyncio.QueueFull:
                pass

        def callback(indata, frames, time_info, status):
            import time as _t
            with self._speaking_lock:
                jarvis_speaking = self._is_speaking
            if not jarvis_speaking and not self.ui.muted:
                if MIC_GAIN != 1.0:
                    # Soft limiter, not a hard clip: at gain 6 about a third
                    # of the 5 s windows slammed into full scale, and flat-
                    # topped speech wrecks transcription and voice matching.
                    arr = (_np.tanh(indata.astype(_np.float32)
                                    * (MIC_GAIN / 32768.0)) * 32767.0).astype(_np.int16)
                else:
                    arr = indata
                # Who is talking? Gets the unlimited signal (cheap: queues
                # for a worker).
                VOICE.feed(indata, MIC_GAIN)
                # While recording the Architect for voice enrollment, keep it
                # away from Gemini so JARVIS doesn't answer his sample talk.
                if not VOICE.capturing:
                    data = arr.tobytes()
                    loop.call_soon_threadsafe(
                        _enqueue, {"data": data, "mime_type": "audio/pcm"}
                    )
                # ── Live mic meter: dashboard bar + a log line every 5s so
                #    "is my voice even reaching JARVIS?" is never a mystery.
                peak = int(_np.abs(arr).max())
                _mic_window["peak"] = max(_mic_window["peak"], peak)
                _mic_window["sent"] += 1
                if dashboard_bus is not None:
                    try:
                        dashboard_bus.publish("miclevel", min(1.0, peak / 22000.0))
                    except Exception:
                        pass
                now = _t.time()
                if now - _mic_window["last_print"] >= 5.0:
                    print(f"[Mic] 5s window: peak {_mic_window['peak']} "
                          f"({_mic_window['peak'] * 100 // 32767}%), "
                          f"{_mic_window['sent']} chunks sent to Gemini")
                    _mic_window["peak"] = 0
                    _mic_window["sent"] = 0
                    _mic_window["last_print"] = now

        # A dead microphone must NOT kill the session: the Gemini link and
        # typed dashboard commands still work without it. PortAudio keeps a
        # frozen device snapshot from process start, so when the external
        # mic hiccups/re-enumerates, every open in THIS process fails
        # (-9999 MME) until the table is refreshed — which run() does
        # between sessions. Here: retry a few times, then raise so the
        # reconnect path can do that refresh.
        mic_failures = 0
        while True:
            if SHUTDOWN_EVENT.is_set():
                return
            try:
                with sd.InputStream(
                    device=_resolve_mic_device(),
                    samplerate=SEND_SAMPLE_RATE,
                    channels=CHANNELS,
                    dtype="int16",
                    blocksize=CHUNK_SIZE,
                    callback=callback,
                ):
                    print("[JARVIS] 🎤 Mic stream open")
                    if mic_failures:
                        mic_failures = 0
                        self.ui.write_log("SYS: Microphone recovered.")
                    while True:
                        if SHUTDOWN_EVENT.is_set():
                            print("[JARVIS] 🎤 Mic released (shutdown)")
                            return   # exits the with-block → stream closed
                        if MIC_RESTART_EVENT.is_set():
                            MIC_RESTART_EVENT.clear()
                            print("[JARVIS] Mic restart requested — reopening with new device")
                            break
                        await asyncio.sleep(0.1)
                continue   # stream closed — reopen with a fresh device resolution
            except sd.PortAudioError as e:
                mic_failures += 1
                print(f"[JARVIS] ❌ Mic open failed ({mic_failures}/6): {e}")
                if mic_failures == 1:
                    self.ui.write_log(
                        "ERR: Microphone unavailable — retrying. "
                        "Typed commands still work."
                    )
                if mic_failures >= 6:
                    raise   # run() refreshes the audio device table and reconnects
                await asyncio.sleep(5)
            except Exception as e:
                print(f"[JARVIS] ❌ Mic: {e}")
                raise

    async def _rotate_connection(self, go_away):
        """Google warned the connection is about to close. Let the current
        sentence finish, then end this session on purpose; run() reconnects
        at once with the resumption handle, so the conversation carries on."""
        left = 10.0
        try:
            tl = getattr(go_away, "time_left", None)
            if hasattr(tl, "total_seconds"):
                left = tl.total_seconds()
            elif tl:
                left = float(str(tl).rstrip("s"))
        except Exception:
            pass
        print(f"[JARVIS] 🔁 Google is rotating the voice link ({left:.0f}s left), handing over cleanly")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.5, min(left - 2.0, 25.0))
        while loop.time() < deadline:
            with self._speaking_lock:
                busy = self._is_speaking
            q = self.audio_in_queue
            if not busy and (q is None or q.empty()):
                break
            await asyncio.sleep(0.2)
        raise _GoAway()

    async def _receive_audio(self):
        print("[JARVIS] 👂 Recv started")
        out_buf, in_buf = [], []

        try:
            while True:
                async for response in self.session.receive():

                    # Dashboard Gemini meter: tokens the live session used.
                    if getattr(response, "usage_metadata", None) is not None:
                        GEMINI_USAGE.record(
                            getattr(self, "_live_model", LIVE_MODEL),
                            usage=response.usage_metadata, count=False)

                    upd = getattr(response, "session_resumption_update", None)
                    if upd is not None and upd.resumable and upd.new_handle:
                        self._resume_handle = upd.new_handle

                    ga = getattr(response, "go_away", None)
                    if ga is not None and not self._rotating and self._tg is not None:
                        self._rotating = True
                        self._tg.create_task(self._rotate_connection(ga))

                    if response.data:
                        if self._turn_done_event and self._turn_done_event.is_set():
                            self._turn_done_event.clear()
                        self.audio_in_queue.put_nowait(response.data)

                    if response.server_content:
                        sc = response.server_content

                        if sc.output_transcription and sc.output_transcription.text:
                            txt = _clean_transcript(sc.output_transcription.text)
                            if txt:
                                out_buf.append(txt)

                        if sc.input_transcription and sc.input_transcription.text:
                            txt = _clean_transcript(sc.input_transcription.text)
                            if txt:
                                in_buf.append(txt)
                                # Learn from mistakes: flag corrections so the
                                # end-of-session pass turns them into lessons.
                                try:
                                    if looks_like_correction(txt):
                                        note_possible_correction(txt)
                                except Exception:
                                    pass
                                # Cancel a pending Claude Code submit if the
                                # Architect objects during the "say stop" window.
                                if self._cc_pending:
                                    _low = txt.lower()
                                    if any(w in _low for w in (
                                        "stop", "cancel", "wait", "abort",
                                        "don't send", "do not send", "no don't",
                                    )):
                                        self._cc_cancel.set()
                                        self.ui.write_log("Claude Code: cancel heard.")

                        if sc.turn_complete:
                            if self._turn_done_event:
                                self._turn_done_event.set()
                            GEMINI_USAGE.record(
                                getattr(self, "_live_model", LIVE_MODEL), count=True)

                            full_in = " ".join(in_buf).strip()
                            if full_in:
                                self.ui.write_log(f"You: {full_in}")
                            in_buf = []

                            full_out = " ".join(out_buf).strip()
                            if full_out:
                                self.ui.write_log(f"Jarvis: {full_out}")
                            out_buf = []

                            # Cross-session memory: record the exchange
                            if full_in or full_out:
                                log_exchange(full_in, full_out)

                    if response.tool_call:
                        fn_responses = []
                        for fc in response.tool_call.function_calls:
                            print(f"[JARVIS] 📞 {fc.name}")
                            fr = await self._execute_tool(fc)
                            fn_responses.append(fr)
                        await self.session.send_tool_response(
                            function_responses=fn_responses
                        )
        except Exception as e:
            print(f"[JARVIS] ❌ Recv: {e}")
            traceback.print_exc()
            raise

    async def _play_audio(self):
        print("[JARVIS] 🔊 Play started")

        stream = sd.RawOutputStream(
            samplerate=RECEIVE_SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=CHUNK_SIZE,
        )
        stream.start()

        def _chunk_level(data: bytes) -> float:
            """Peak amplitude of a PCM chunk, normalized 0-1 (fast 32-point scan)."""
            n = len(data) // 2
            if n == 0:
                return 0.0
            step = max(1, n // 32)
            peak = 0
            for i in range(0, n, step):
                v = abs(int.from_bytes(data[i*2:i*2+2], "little", signed=True))
                if v > peak:
                    peak = v
            return min(1.0, peak / 22000.0)   # 22000 ≈ loud speech ceiling

        # Watchdog: if the Gemini turn stalls mid-speech (connection hiccup,
        # server never sends turn_complete), the speaking flag would stay True
        # FOREVER — mic muted, JARVIS deaf until restart (the "gets stuck and
        # the mic shows no activity" bug). If we are 'speaking' but no audio
        # chunk has arrived for this long, the turn is dead: force-unmute.
        _SPEAK_STALL_S = 20.0
        _silent_for    = 0.0

        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        self.audio_in_queue.get(),
                        timeout=0.1
                    )
                except asyncio.TimeoutError:
                    try:
                        self.ui.set_speech_level(0.0)
                    except Exception:
                        pass
                    if (
                        self._turn_done_event
                        and self._turn_done_event.is_set()
                        and self.audio_in_queue.empty()
                    ):
                        self.set_speaking(False)
                        self._turn_done_event.clear()
                        _silent_for = 0.0
                        continue
                    # Stall watchdog — only ticks while flagged as speaking.
                    with self._speaking_lock:
                        _still_speaking = self._is_speaking
                    if _still_speaking:
                        _silent_for += 0.1
                        if _silent_for >= _SPEAK_STALL_S:
                            print(f"[JARVIS] ⚠️ Speaking watchdog: no audio for "
                                  f"{int(_SPEAK_STALL_S)}s — force-unmuting the mic")
                            self.set_speaking(False)
                            if self._turn_done_event:
                                self._turn_done_event.clear()
                            try:
                                self.ui.set_state("LISTENING")
                            except Exception:
                                pass
                            _silent_for = 0.0
                    else:
                        _silent_for = 0.0
                    continue
                _silent_for = 0.0
                # UI updates must NEVER break audio playback — guard them.
                try:
                    self.set_speaking(True)
                    # Drive the HUD with the ACTUAL voice amplitude of this chunk
                    self.ui.set_speech_level(_chunk_level(chunk))
                except Exception:
                    pass
                await asyncio.to_thread(stream.write, chunk)
        except Exception as e:
            print(f"[JARVIS] ❌ Play: {e}")
            raise
        finally:
            self.set_speaking(False)
            stream.stop()
            stream.close()

    async def _run_local_voice(self, announce: str = ""):
        """Free backup voice: local speech recognition + the AI brains chain
        (with tools) + the Windows voice. Returns after ~10 minutes when idle."""
        try:
            from local_voice import LocalVoice
            try:
                mem = format_memory_for_prompt(load_memory())
            except Exception:
                mem = ""
            try:
                hist = load_history_for_prompt()
            except Exception:
                hist = ""
            self._loop = asyncio.get_running_loop()
            lv = LocalVoice(self, TOOL_DECLARATIONS, _resolve_mic_device, SHUTDOWN_EVENT,
                            MIC_GAIN, history_text=hist, memory_text=mem)
            await lv.run(minutes=10, announce=announce)
        except Exception as e:
            print(f"[LocalVoice] ⚠️ backup voice failed: {e}")
            traceback.print_exc()
            self._local_voice = None
            await asyncio.sleep(10)
        finally:
            self._loop = None

    async def run(self):
        client = genai.Client(
            api_key=_get_api_key(),
            http_options={"api_version": "v1beta"}
        )
        chain       = list(dict.fromkeys([LIVE_MODEL] + LIVE_CHAIN))   # no duplicates
        idx         = 0
        model_fails = 0     # straight failures on the current voice model
        chain_fails = 0     # voice models given up on in a row
        force_local = os.environ.get("JARVIS_VOICE_MODE", "").lower() == "local"
        announced   = False

        while True:
            rotated = False
            if force_local or chain_fails >= len(chain):
                # Every Gemini Live voice model is out (or forced): keep talking
                # on the free local pipeline, then retry the voice models.
                await self._run_local_voice(
                    "" if announced else
                    "Google's voice service has run dry for now, sir. I'm on my backup voice.")
                announced = True
                if SHUTDOWN_EVENT.is_set():
                    return
                idx, model_fails, chain_fails = 0, 0, 0
                self._resume_handle = None
                continue
            live_model  = chain[idx]
            t_connected = None
            try:
                print(f"[JARVIS] 🔌 Connecting... ({live_model.split('/')[-1]})")
                self._live_model = live_model
                self.ui.set_state("THINKING")
                config = self._build_config()

                async with (
                    client.aio.live.connect(model=live_model, config=config) as session,
                    asyncio.TaskGroup() as tg,
                ):
                    t_connected         = time.monotonic()
                    self._tg            = tg
                    self._rotating      = False
                    self.session        = session
                    self._loop          = asyncio.get_event_loop()
                    self.audio_in_queue = asyncio.Queue()
                    self.out_queue      = asyncio.Queue(maxsize=10)
                    self._turn_done_event = asyncio.Event()

                    print("[JARVIS] ✅ Connected.")
                    GEMINI_USAGE.live_session(live_model)
                    VOICE.reset_session()   # a fresh session assumes the Architect
                    self.ui.set_state("LISTENING")
                    self.ui.write_log("SYS: JARVIS online.")

                    # Architect greeting — once per launch, never on reconnects.
                    # Bonus: forces Gemini to process the system prompt NOW,
                    # so the first real response is faster.
                    if not self._has_greeted:
                        self._has_greeted = True
                        try:
                            await session.send_client_content(
                                turns=types.Content(role="user", parts=[types.Part(text=(
                                    "[SESSION_START] Greet the Architect now — "
                                    "ONE short, warm British sentence. Nothing else."
                                ))]),
                                turn_complete=True,
                            )
                        except Exception as _greet_err:
                            print(f"[JARVIS] Greeting nudge failed: {_greet_err}")

                    tg.create_task(self._send_realtime())
                    tg.create_task(self._listen_audio())
                    tg.create_task(self._receive_audio())
                    tg.create_task(self._play_audio())

            except Exception as e:
                rotated = isinstance(e, _GoAway) or (
                    isinstance(e, BaseExceptionGroup) and e.subgroup(_GoAway) is not None)
                if rotated:
                    print("[JARVIS] 🔁 Voice link handed over, resuming the same conversation")
                else:
                    print(f"[JARVIS] ⚠️ {e}")
                    traceback.print_exc()
                    GEMINI_USAGE.record_error(live_model, e)   # learns live quota limits
                    lasted = (time.monotonic() - t_connected) if t_connected else 0.0
                    if lasted > 90:
                        # it worked for a while: a normal drop, not a dead model
                        model_fails, chain_fails = 1, 0
                    else:
                        model_fails += 1
                    quota = _is_quota_error(e)
                    if model_fails >= 2 and self._resume_handle:
                        # a stale handle must never lock him out: start fresh
                        print("[JARVIS] Dropping the resume handle, starting a fresh session")
                        self._resume_handle = None
                    if quota or model_fails >= 3:
                        nxt = chain[(idx + 1) % len(chain)]
                        why = "is out of free quota" if quota else "keeps failing"
                        print(f"[JARVIS] voice model {live_model.split('/')[-1]} {why}"
                              f" — next: {nxt.split('/')[-1]}")
                        self.ui.write_log(f"SYS: Voice model {why}, switching to the next one.")
                        idx, model_fails = (idx + 1) % len(chain), 0
                        chain_fails += 1
                        self._resume_handle = None   # handles don't carry across models
            self._tg = None
            if SHUTDOWN_EVENT.is_set():
                print("[JARVIS] Shutting down — skipping reconnect.")
                return
            self.set_speaking(False)
            self.ui.set_state("THINKING")
            # Drop references to the now-dead session so anything the Architect
            # types during the reconnect window short-circuits (the guards in
            # _on_text_command / speak check these) instead of being sent to a
            # closed websocket and silently lost.
            self.session          = None
            self._loop            = None
            self.out_queue        = None
            self.audio_in_queue   = None
            self._turn_done_event = None
            if rotated:
                chain_fails = 0
                continue          # planned handover: reconnect at once, no 3s pause
            if model_fails == 0 and chain_fails:
                continue          # just moved to the next voice model: try it now
            # Refresh PortAudio's device snapshot between sessions — this is
            # the documented recipe for picking up a mic that vanished or
            # re-enumerated mid-process. Both audio streams are closed at
            # this point (TaskGroup exited), so the re-init is safe.
            try:
                sd._terminate()
            except Exception:
                pass
            try:
                sd._initialize()
            except Exception as _pa_err:
                print(f"[JARVIS] audio re-init failed: {_pa_err}")
            print("[JARVIS] 🔄 Reconnecting in 3s...")
            await asyncio.sleep(3)

_tee_guard = threading.local()


class _ConsoleTee:
    """Wrap a console stream so every line ALSO goes to a sink (the dashboard
    log), while still writing through to the console / jarvis.log. This lets the
    Architect watch the behind-the-scenes output — tool calls, reconnects,
    Gemini errors, tracebacks — live in the GUI when there's no terminal."""

    # Lines already represented elsewhere on the dashboard (state pill, mic
    # meter) — skip them so the console feed stays readable.
    _SPAM = ("] state: ", "[Mic] ", "miclevel")

    def __init__(self, stream, sink):
        self._stream = stream
        self._sink = sink
        self._buf = ""
        self._lock = threading.Lock()

    def write(self, s):
        try:
            if self._stream is not None:
                self._stream.write(s)
        except Exception:
            pass
        try:
            with self._lock:
                self._buf += s
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    self._emit(line)
        except Exception:
            pass
        return len(s)

    def _emit(self, line):
        line = line.rstrip("\r")
        if not line.strip() or any(tok in line for tok in self._SPAM):
            return
        # Re-entrancy guard (per-thread): the sink must never recurse into write
        if getattr(_tee_guard, "busy", False):
            return
        _tee_guard.busy = True
        try:
            self._sink(line)
        except Exception:
            pass
        finally:
            _tee_guard.busy = False

    def flush(self):
        try:
            if self._stream is not None:
                self._stream.flush()
        except Exception:
            pass

    def isatty(self):
        try:
            return self._stream.isatty()
        except Exception:
            return False

    def __getattr__(self, name):
        # Delegate everything else (encoding, fileno, ...) to the real stream
        return getattr(self._stream, name)


def _install_console_tee():
    """Route all console output into the dashboard 'log' feed (once)."""
    if dashboard_bus is None or isinstance(sys.stdout, _ConsoleTee):
        return

    def _sink(line):
        try:
            dashboard_bus.publish("console", line)   # dedicated panel, keeps chat clean
        except Exception:
            pass

    sys.stdout = _ConsoleTee(sys.stdout, _sink)
    sys.stderr = _ConsoleTee(sys.stderr, _sink)


def _wire_dashboard(ui: JarvisUI):
    """Mirror HUD state/voice/logs onto the web dashboard. Wrapping the UI
    methods keeps the change additive — if the dashboard is down, the
    wrappers cost one no-op call and JARVIS behaves exactly as before."""
    if not DASHBOARD_AVAILABLE:
        return

    _state, _log = ui.set_state, ui.write_log
    _act, _clear = ui.set_activity, ui.clear_activity
    _level = ui.set_speech_level

    def set_state(s):
        _state(s)
        dashboard_bus.publish("state", s)

    def write_log(line):
        _log(line)
        dashboard_bus.publish("log", str(line))

    def set_activity(label):
        _act(label)
        dashboard_bus.publish("activity", label)

    def clear_activity():
        _clear()
        dashboard_bus.publish("activity", "")

    def set_speech_level(v):
        _level(v)
        dashboard_bus.publish("level", float(v))

    ui.set_state = set_state
    ui.write_log = write_log
    ui.set_activity = set_activity
    ui.clear_activity = clear_activity
    ui.set_speech_level = set_speech_level

    # Mirror ALL console output (prints, tracebacks, Gemini errors) into the
    # dashboard log so it's visible without a terminal.
    _install_console_tee()


def main():
    # Clicking the JARVIS icon while JARVIS is already running must NOT
    # start a second brain — it just brings up the dashboard window.
    if _another_instance_running():
        print("[JARVIS] Already running, sir — opening the dashboard instead.")
        if DASHBOARD_AVAILABLE:
            try:
                open_dashboard(os.environ.get("JARVIS_DASHBOARD_SCREEN", "1"))
            except Exception:
                pass
        return

    if HEADLESS:
        from headless_ui import HeadlessUI
        ui = HeadlessUI()
    else:
        ui = JarvisUI("face.png")
    _wire_dashboard(ui)

    # Dashboard controls → live JARVIS internals
    if DASHBOARD_AVAILABLE:
        def _dash_set_mute(on: bool):
            if not HEADLESS:
                ui.write_log("SYS: Use F4 to mute in windowed mode.")
                return
            ui.muted = bool(on)
            ui.write_log(f"SYS: Microphone {'MUTED' if on else 'live'} (dashboard).")
        dashboard_bus.mute_handler = _dash_set_mute
        dashboard_bus.mic_restart = MIC_RESTART_EVENT

        def _dash_set_file(path):
            try:
                ui.current_file = path
            except AttributeError:
                pass   # windowed JarvisUI exposes current_file read-only
        dashboard_bus.upload_handler = _dash_set_file

    if DASHBOARD_AVAILABLE:
        try:
            start_dashboard()
            ui.write_log("SYS: Dashboard -> http://127.0.0.1:8765")
            if HEADLESS:
                # The dashboard IS the interface — pop it open as an app
                # window once the server actually answers.
                _screen = os.environ.get("JARVIS_DASHBOARD_SCREEN", "1")
                threading.Timer(1.0, lambda: open_dashboard(_screen, wait=True)).start()
        except Exception as e:
            print(f"[Dashboard] failed to start: {e}")
            ui.write_log(f"ERR: Dashboard failed: {str(e)[:80]}")
            if HEADLESS:
                # No dashboard = no interface at all. Dying loudly beats
                # becoming an invisible voice-only zombie holding the mic.
                print("[JARVIS] FATAL: headless mode cannot run without the dashboard.")
                return
    else:
        ui.write_log("ERR: Dashboard module missing (pip install fastapi uvicorn)")
        if HEADLESS:
            print("[JARVIS] FATAL: headless mode needs the dashboard. "
                  "Run: pip install fastapi uvicorn")
            return
    try:
        start_night_shift_scheduler()
    except Exception as e:
        print(f"[NightShift] failed to start: {e}")

    try:
        VOICE.start()   # loads the voice-recognition model in the background
    except Exception as e:
        print(f"[VoiceID] failed to start: {e}")

    try:
        # Keeps memory/browser_tabs.json in sync with JARVIS's own browser window.
        from actions.jarvis_browser import start_tab_keeper
        start_tab_keeper()
    except Exception as e:
        print(f"[Browser] tab keeper failed to start: {e}")

    def runner():
        ui.wait_for_api_key()
        jarvis = JarvisLive(ui)
        if DASHBOARD_AVAILABLE:
            # Lets the dashboard's command box talk straight to the live session
            dashboard_bus.command_handler = jarvis._on_text_command
        try:
            asyncio.run(jarvis.run())
        except KeyboardInterrupt:
            print("\n🔴 Shutting down...")

    threading.Thread(target=runner, daemon=True).start()
    ui.root.mainloop()

if __name__ == "__main__":
    main()