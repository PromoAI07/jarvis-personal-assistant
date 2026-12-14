import os
import re
import time
import subprocess
import platform
import shutil
import threading

# App names come from the LLM — never let shell metacharacters through a
# launcher (e.g. "calc & del x"). Anything matching this is rejected.
_SHELL_META = re.compile(r'[&|;<>^"`$()\n\r%]')

try:
    import psutil
    _PSUTIL = True
except ImportError:
    _PSUTIL = False

_SYSTEM = platform.system()


def find_brave() -> str | None:
    """Locate the Brave executable on Windows (the Architect's browser)."""
    if _SYSTEM != "Windows":
        return shutil.which("brave-browser") or shutil.which("brave")
    candidates = [
        os.path.expandvars(r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\BraveSoftware\Brave-Browser\Application\brave.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return shutil.which("brave")


def open_url_in_brave(url: str) -> bool:
    """Open a URL in Brave (new tab if running, new window if not).

    This is the RELIABLE way to open a page — a plain process launch with the
    URL as an argument. No Playwright / CDP / debug port needed, so it can't
    leave an empty browser. Falls back to the OS default browser if Brave is
    not found. Returns True on a successful launch attempt.
    """
    if not url:
        return False
    brave = find_brave()
    try:
        if brave:
            subprocess.Popen([brave, url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        # Brave not found — fall back to the OS default browser
        if _SYSTEM == "Windows":
            subprocess.Popen(["cmd", "/c", "start", "", url], shell=False)
        elif _SYSTEM == "Darwin":
            subprocess.Popen(["open", url])
        else:
            subprocess.Popen(["xdg-open", url])
        return True
    except Exception as e:
        print(f"[open_app] open_url_in_brave failed: {e}")
        return False


# ── Claude Code desktop app ───────────────────────────────────────
# It's a Microsoft Store (MSIX) app: the exe lives under the protected
# C:\Program Files\WindowsApps\... and CANNOT be launched by path. It must be
# launched via its AppUserModelID through the shell AppsFolder. The family part
# (Claude_pzs8sxrjxfjjc) is derived from the publisher and is stable across
# version updates.
_CLAUDE_AUMID = "Claude_pzs8sxrjxfjjc!Claude"


def _focus_claude_window() -> bool:
    """Bring the Claude Code desktop app to the front if it's already open.
    Matches by PROCESS (claude.exe) — never by title — so it can't grab
    Obsidian's vault window or a Brave 'claude.ai' tab."""
    try:
        import win32gui
        import win32process
        import psutil
        import pygetwindow as gw

        titles: set[str] = set()

        def _cb(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd):
                return
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if psutil.Process(pid).name().lower() in ("claude.exe", "claude"):
                    t = win32gui.GetWindowText(hwnd)
                    if t:
                        titles.add(t)
            except Exception:
                pass

        win32gui.EnumWindows(_cb, None)
        for w in gw.getAllWindows():
            if w.title in titles and w.visible:
                if w.isMinimized:
                    w.restore()
                w.activate()
                return True
    except Exception:
        pass
    return False


def launch_claude_code() -> bool:
    """Open the Claude Code DESKTOP APP — never VS Code, never the CLI.

    Focuses it if already running; otherwise launches the Store app via its
    AppUserModelID. Returns True on a successful focus/launch attempt.
    """
    if _SYSTEM != "Windows":
        # Best effort elsewhere (Claude desktop is Windows/mac; mac handled by
        # the normal launcher via the 'Claude' app name).
        return False
    if _focus_claude_window():
        print("[open_app] Claude Code already open — focused it")
        return True
    try:
        subprocess.Popen(
            ["explorer.exe", f"shell:AppsFolder\\{_CLAUDE_AUMID}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        time.sleep(1.5)
        print("[open_app] Launched Claude Code via AppUserModelID")
        return True
    except Exception as e:
        print(f"[open_app] launch_claude_code failed: {e}")
        return False


_APP_ALIASES: dict[str, dict[str, str]] = {

    "chrome":             {"Windows": "chrome",                  "Darwin": "Google Chrome",        "Linux": "google-chrome"},
    "google chrome":      {"Windows": "chrome",                  "Darwin": "Google Chrome",        "Linux": "google-chrome"},
    "firefox":            {"Windows": "firefox",                 "Darwin": "Firefox",              "Linux": "firefox"},
    "edge":               {"Windows": "msedge",                  "Darwin": "Microsoft Edge",       "Linux": "microsoft-edge"},
    "brave":              {"Windows": "brave",                   "Darwin": "Brave Browser",        "Linux": "brave-browser"},
    "safari":             {"Windows": "msedge",                  "Darwin": "Safari",               "Linux": "firefox"},
    "opera":              {"Windows": "opera",                   "Darwin": "Opera",                "Linux": "opera"},
    "whatsapp":           {"Windows": "WhatsApp",                "Darwin": "WhatsApp",             "Linux": "whatsapp"},
    "telegram":           {"Windows": "Telegram",                "Darwin": "Telegram",             "Linux": "telegram"},
    "discord":            {"Windows": "Discord",                 "Darwin": "Discord",              "Linux": "discord"},
    "slack":              {"Windows": "Slack",                   "Darwin": "Slack",                "Linux": "slack"},
    "zoom":               {"Windows": "Zoom",                    "Darwin": "zoom.us",              "Linux": "zoom"},
    "teams":              {"Windows": "msteams",                 "Darwin": "Microsoft Teams",      "Linux": "teams"},
    "skype":              {"Windows": "skype",                   "Darwin": "Skype",                "Linux": "skype"},
    "signal":             {"Windows": "signal",                  "Darwin": "Signal",               "Linux": "signal"},
    "spotify":            {"Windows": "Spotify",                 "Darwin": "Spotify",              "Linux": "spotify"},
    "vlc":                {"Windows": "vlc",                     "Darwin": "VLC",                  "Linux": "vlc"},
    "netflix":            {"Windows": "Netflix",                 "Darwin": "Netflix",              "Linux": "firefox"},
    "vscode":             {"Windows": "code",                    "Darwin": "Visual Studio Code",   "Linux": "code"},
    "visual studio code": {"Windows": "code",                    "Darwin": "Visual Studio Code",   "Linux": "code"},
    "code":               {"Windows": "code",                    "Darwin": "Visual Studio Code",   "Linux": "code"},
    "terminal":           {"Windows": "wt",                      "Darwin": "Terminal",             "Linux": "gnome-terminal"},
    "cmd":                {"Windows": "cmd.exe",                 "Darwin": "Terminal",             "Linux": "bash"},
    "powershell":         {"Windows": "powershell.exe",          "Darwin": "Terminal",             "Linux": "bash"},
    "postman":            {"Windows": "Postman",                 "Darwin": "Postman",              "Linux": "postman"},
    "git":                {"Windows": "git-bash",                "Darwin": "Terminal",             "Linux": "bash"},
    "figma":              {"Windows": "Figma",                   "Darwin": "Figma",                "Linux": "figma"},
    "blender":            {"Windows": "blender",                 "Darwin": "Blender",              "Linux": "blender"},
    "word":               {"Windows": "winword",                 "Darwin": "Microsoft Word",       "Linux": "libreoffice --writer"},
    "excel":              {"Windows": "excel",                   "Darwin": "Microsoft Excel",      "Linux": "libreoffice --calc"},
    "powerpoint":         {"Windows": "powerpnt",                "Darwin": "Microsoft PowerPoint", "Linux": "libreoffice --impress"},
    "libreoffice":        {"Windows": "soffice",                 "Darwin": "LibreOffice",          "Linux": "libreoffice"},
    "notepad":            {"Windows": "notepad.exe",             "Darwin": "TextEdit",             "Linux": "gedit"},
    "textedit":           {"Windows": "notepad.exe",             "Darwin": "TextEdit",             "Linux": "gedit"},
    "explorer":           {"Windows": "explorer.exe",            "Darwin": "Finder",               "Linux": "nautilus"},
    "file explorer":      {"Windows": "explorer.exe",            "Darwin": "Finder",               "Linux": "nautilus"},
    "finder":             {"Windows": "explorer.exe",            "Darwin": "Finder",               "Linux": "nautilus"},
    "task manager":       {"Windows": "taskmgr.exe",             "Darwin": "Activity Monitor",     "Linux": "gnome-system-monitor"},
    "settings":           {"Windows": "ms-settings:",            "Darwin": "System Preferences",   "Linux": "gnome-control-center"},
    "calculator":         {"Windows": "calc.exe",                "Darwin": "Calculator",           "Linux": "gnome-calculator"},
    "paint":              {"Windows": "mspaint.exe",             "Darwin": "Preview",              "Linux": "gimp"},
    "instagram":          {"Windows": "Instagram",               "Darwin": "Instagram",            "Linux": "firefox"},
    "tiktok":             {"Windows": "TikTok",                  "Darwin": "TikTok",               "Linux": "firefox"},
    "notion":             {"Windows": "Notion",                  "Darwin": "Notion",               "Linux": "notion"},
    "obsidian":           {"Windows": "Obsidian",                "Darwin": "Obsidian",             "Linux": "obsidian"},
    "capcut":             {"Windows": "CapCut",                  "Darwin": "CapCut",               "Linux": "capcut"},
    "steam":              {"Windows": "steam",                   "Darwin": "Steam",                "Linux": "steam"},
    "epic":               {"Windows": "EpicGamesLauncher",       "Darwin": "Epic Games Launcher",  "Linux": "legendary"},
    "epic games":         {"Windows": "EpicGamesLauncher",       "Darwin": "Epic Games Launcher",  "Linux": "legendary"},
}


def _normalize(raw: str) -> str:
    key = raw.lower().strip()

    if key in _APP_ALIASES:
        return _APP_ALIASES[key].get(_SYSTEM, raw)

    for alias_key, os_map in _APP_ALIASES.items():
        if alias_key in key or key in alias_key:
            return os_map.get(_SYSTEM, raw)

    return raw  

def _resolve_app_path(name: str) -> str | None:
    """Resolve an app to a real executable path via PATH or the Windows
    'App Paths' registry — WITHOUT invoking a shell. Returns None if unknown."""
    p = shutil.which(name) or shutil.which(name.split(".")[0])
    if p:
        return p
    try:
        import winreg
        exe = name if name.lower().endswith(".exe") else name + ".exe"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(
                    hive,
                    rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe}",
                ) as k:
                    val, _ = winreg.QueryValueEx(k, None)
                    val = (val or "").strip('"')
                    if val and os.path.exists(val):
                        return val
            except FileNotFoundError:
                continue
    except Exception:
        pass
    return None


def _launch_windows(app_name: str) -> bool:
    # Block shell-injection: app_name is LLM-chosen and must never carry
    # shell metacharacters into ANY launch path.
    if _SHELL_META.search(app_name):
        print(f"[open_app] rejected unsafe app name: {app_name!r}")
        return False

    exe = _resolve_app_path(app_name)
    if exe:
        try:
            subprocess.Popen(
                [exe],
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(1.5)
            return True
        except Exception as e:
            print(f"[open_app] subprocess failed: {e}")

    if ":" in app_name:
        # Protocol/URI (e.g. ms-settings:) — safe via an argv list (no shell),
        # and metacharacters were already rejected above.
        try:
            subprocess.Popen(["cmd", "/c", "start", "", app_name], shell=False)
            time.sleep(1.0)
            return True
        except Exception:
            pass

    try:
        import pyautogui
        pyautogui.PAUSE = 0.1
        pyautogui.press("win")
        time.sleep(0.7)
        pyautogui.write(app_name, interval=0.05)
        time.sleep(0.9)
        pyautogui.press("enter")
        time.sleep(2.5)
        return True
    except Exception as e:
        print(f"[open_app] Start Menu search failed: {e}")

    return False


def _launch_macos(app_name: str) -> bool:

    try:
        result = subprocess.run(
            ["open", "-a", app_name],
            capture_output=True, timeout=8
        )
        if result.returncode == 0:
            time.sleep(1.0)
            return True
    except Exception:
        pass

    try:
        result = subprocess.run(
            ["open", "-a", f"{app_name}.app"],
            capture_output=True, timeout=8
        )
        if result.returncode == 0:
            time.sleep(1.0)
            return True
    except Exception:
        pass

    binary = shutil.which(app_name) or shutil.which(app_name.lower())
    if binary:
        try:
            subprocess.Popen(
                [binary],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            time.sleep(1.0)
            return True
        except Exception:
            pass

    try:
        import pyautogui
        pyautogui.hotkey("command", "space")
        time.sleep(0.6)
        pyautogui.write(app_name, interval=0.05)
        time.sleep(0.8)
        pyautogui.press("enter")
        time.sleep(1.5)
        return True
    except Exception as e:
        print(f"[open_app] Spotlight failed: {e}")

    return False


def _launch_linux(app_name: str) -> bool:

    binary = (
        shutil.which(app_name) or
        shutil.which(app_name.lower()) or
        shutil.which(app_name.lower().replace(" ", "-")) or
        shutil.which(app_name.lower().replace(" ", "_"))
    )
    if binary:
        try:
            subprocess.Popen(
                [binary],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            time.sleep(1.0)
            return True
        except Exception:
            pass

    try:
        subprocess.run(
            ["xdg-open", app_name],
            capture_output=True, timeout=5
        )
        return True
    except Exception:
        pass

    for desktop_name in [
        app_name.lower(),
        app_name.lower().replace(" ", "-"),
        app_name.lower().replace(" ", ""),
    ]:
        try:
            result = subprocess.run(
                ["gtk-launch", desktop_name],
                capture_output=True, timeout=5
            )
            if result.returncode == 0:
                return True
        except Exception:
            pass

    return False


_OS_LAUNCHERS = {
    "Windows": _launch_windows,
    "Darwin":  _launch_macos,
    "Linux":   _launch_linux,
}

def get_monitors() -> list[dict]:
    """List physical displays: [{'rect': (l,t,r,b), 'primary': bool}, ...],
    ordered MAIN-FIRST: index 0 = the primary display, so 'screen 1' is the
    user's MAIN screen (the laptop / Windows primary) and 'screen 2' is the
    secondary display, regardless of which side each sits on physically. Any
    extra displays follow, ordered left-to-right."""
    import win32api
    mons = []
    for hmon, _hdc, _rect in win32api.EnumDisplayMonitors():
        info = win32api.GetMonitorInfo(hmon)
        mons.append({
            "rect":    info["Monitor"],
            "primary": bool(info.get("Flags", 0) & 1),
        })
    mons.sort(key=lambda m: (not m["primary"], m["rect"][0]))   # main first
    return mons


def _screen_index(screen: str) -> int:
    """Map a screen description to a monitor index. Index 0 is the MAIN
    (primary) display = 'screen 1'; 'screen 2' is the secondary display.
    'left'/'right' pick by physical position; 'external' = the non-primary."""
    mons = get_monitors()   # main-first
    n = max(1, len(mons))
    s = str(screen).strip().lower()
    if s.isdigit():                       # "1"->main, "2"->secondary, ...
        return max(0, min(int(s) - 1, n - 1))
    if s in ("first", "main", "primary", "laptop"):
        return 0
    if s in ("second", "secondary", "external", "tv", "other"):
        return min(1, n - 1)
    if s in ("third", "tertiary"):
        return min(2, n - 1)
    if s == "left":
        return min(range(n), key=lambda i: mons[i]["rect"][0])
    if s == "right":
        return max(range(n), key=lambda i: mons[i]["rect"][0])
    return 0   # default = main


def _move_window_to_screen(app_name: str, screen: str, timeout: float = 10.0):
    """Wait for the app's window to appear, then move it onto the target
    monitor (centered, generous size). Runs in a background thread."""
    try:
        import pygetwindow as gw
        mons = get_monitors()
        idx = _screen_index(screen)
        if idx >= len(mons):
            print(f"[open_app] Screen {screen} not found — only {len(mons)} display(s)")
            return
        L, T, R, B = mons[idx]["rect"]
        w_avail, h_avail = R - L, B - T

        needle = app_name.lower()
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                wins = [w for w in gw.getAllWindows()
                        if w.title and needle in w.title.lower() and w.visible]
            except Exception:
                wins = []
            if wins:
                w = wins[0]
                try:
                    if w.isMaximized:
                        w.restore()
                    new_w = min(int(w_avail * 0.85), max(w.width, 1100))
                    new_h = min(int(h_avail * 0.85), max(w.height, 700))
                    w.resizeTo(new_w, new_h)
                    w.moveTo(L + (w_avail - new_w) // 2, T + (h_avail - new_h) // 2)
                    w.activate()
                    print(f"[open_app] Moved '{w.title[:40]}' to screen {idx + 1}")
                except Exception as e:
                    print(f"[open_app] Window move failed: {e}")
                return
            time.sleep(0.5)
        print(f"[open_app] No window matching '{app_name}' appeared within {timeout}s")
    except Exception as e:
        print(f"[open_app] Screen targeting error: {e}")


def _find_existing_window(app_name: str):
    """Return the first visible window whose title contains the app name."""
    try:
        import pygetwindow as gw
        needle = app_name.lower()
        for w in gw.getAllWindows():
            if w.title and needle in w.title.lower() and w.visible:
                return w
    except Exception:
        pass
    return None


def open_app(
    parameters=None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    app_name = (parameters or {}).get("app_name", "").strip()
    screen   = str((parameters or {}).get("screen", "") or "").strip()

    if not app_name:
        return "No application name provided."

    # ── JARVIS's own window: move it, never launch a second copy ──
    if any(k in app_name.lower() for k in ("jarvis", "dashboard", "command deck")):
        try:
            from dashboard.server import open_dashboard
            return open_dashboard(screen, size=str((parameters or {}).get("size", "") or ""))
        except Exception as e:
            return f"I couldn't reach my own window, sir: {str(e)[:120]}"

    # ── Claude Code desktop app — special-cased (MUST come first) ──
    # "claude" / "claude code" must NEVER reach the generic launcher: the
    # fuzzy "code" alias would open Visual Studio Code instead. And it's a
    # Store/MSIX app that needs AppUserModelID launching.
    if _SYSTEM == "Windows" and "claude" in app_name.lower():
        if player:
            player.write_log("[open_app] Claude Code"
                             + (f" → screen {screen}" if screen else ""))
        ok = launch_claude_code()
        if ok and screen:
            threading.Thread(
                target=_move_window_to_screen, args=("Claude", screen),
                daemon=True,
            ).start()
            which = "second" if _screen_index(screen) == 1 else "main"
            return f"Opening Claude Code on the {which} screen, sir."
        return ("Opening Claude Code, sir." if ok
                else "I'm afraid I couldn't open Claude Code, sir.")

    launcher = _OS_LAUNCHERS.get(_SYSTEM)
    if launcher is None:
        return f"Unsupported operating system: {_SYSTEM}"

    # ── Already running? Focus it — never launch a duplicate. ──
    if _SYSTEM == "Windows":
        existing = _find_existing_window(app_name)
        if existing is not None:
            try:
                if existing.isMinimized:
                    existing.restore()
                existing.activate()
                if screen:
                    threading.Thread(
                        target=_move_window_to_screen, args=(app_name, screen),
                        daemon=True,
                    ).start()
                    which = "second" if _screen_index(screen) == 1 else "main"
                    print(f"[open_app] '{app_name}' already running — focused + moving to {which} screen")
                    return f"{app_name} is already running — moved it to the {which} screen."
                print(f"[open_app] '{app_name}' already running — focused existing window")
                return f"{app_name} is already running — brought it into focus."
            except Exception as e:
                print(f"[open_app] Focus-existing failed ({e}) — launching normally")

    normalized = _normalize(app_name)
    print(f"[open_app] Launching: '{app_name}' → '{normalized}' ({_SYSTEM})"
          + (f" on screen {screen}" if screen else ""))

    if player:
        player.write_log(f"[open_app] {app_name}" + (f" → screen {screen}" if screen else ""))

    def _launched_ok() -> str:
        if screen and _SYSTEM == "Windows":
            threading.Thread(
                target=_move_window_to_screen, args=(app_name, screen),
                daemon=True,
            ).start()
            which = "second" if _screen_index(screen) == 1 else "main"
            return f"Opened {app_name} on the {which} screen."
        return f"Opened {app_name}."

    try:
        if launcher(normalized):
            return _launched_ok()
        if normalized.lower() != app_name.lower():
            if launcher(app_name):
                return _launched_ok()
        return (
            f"Could not confirm that {app_name} launched. "
            f"It may still be loading, or it might not be installed."
        )
    except Exception as e:
        print(f"[open_app] Error: {e}")
        return f"Failed to open {app_name}: {e}"