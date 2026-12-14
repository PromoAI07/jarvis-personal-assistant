"""Night Shift — JARVIS works while the Architect sleeps.

Tasks are queued by voice during the day ("tonight, research X and save it
to a file"). A scheduler thread fires at the configured hour (default 02:30),
drains the queue through the agent executor — or through the Claude Code CLI
for code tasks — and writes a morning report to the vault.

Queue file: memory/night_shift.json
Report:     <vault>/JARVIS/night-shift-reports.md (newest on top)
"""

import json
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

_BASE_DIR = Path(getattr(sys, "frozen", False) and Path(sys.executable).parent
                 or Path(__file__).resolve().parent.parent)
_QUEUE_PATH = _BASE_DIR / "memory" / "night_shift.json"
from vault_path import vault_dir
_VAULT_REPORT = vault_dir() / "JARVIS" / "night-shift-reports.md"

_DEFAULTS = {
    "enabled": True,
    "hour": 2,
    "minute": 30,
    "tasks": [],
    "last_run": "",
    "last_report": "",
}

_lock = threading.Lock()
_running = threading.Event()        # a shift is currently executing
_scheduler_started = False
_CLAUDE_TIMEOUT = 30 * 60           # 30 min per Claude Code task


def _load() -> dict:
    try:
        with open(_QUEUE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k, v in _DEFAULTS.items():
            data.setdefault(k, v)
        return data
    except Exception:
        return dict(_DEFAULTS)


def _save(data: dict):
    _QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _QUEUE_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(_QUEUE_PATH)


def _publish_update():
    try:
        from dashboard.bridge import bus
        bus.publish("night", get_status())
    except Exception:
        pass


def get_status() -> dict:
    with _lock:
        data = _load()
    return {
        "enabled": data["enabled"],
        "hour": data["hour"],
        "minute": data["minute"],
        "running": _running.is_set(),
        "last_run": data["last_run"],
        "tasks": [{"id": t["id"], "goal": t["goal"], "runner": t.get("runner", "jarvis")}
                  for t in data["tasks"]],
    }


# ── Runners ────────────────────────────────────────────────────────────

def _run_with_jarvis(goal: str, log) -> tuple[bool, str]:
    from agent.executor import AgentExecutor
    try:
        result = AgentExecutor().execute(
            goal=goal,
            speak=None,                     # silence — the Architect is asleep
            cancel_flag=threading.Event(),
            status_cb=lambda m: log(f"    {m}"),
        )
        return True, str(result)[:1500]
    except Exception as e:
        return False, f"failed: {str(e)[:300]}"


def _run_with_claude(goal: str, project_dir: str, log) -> tuple[bool, str]:
    # Prefer the .exe — running a goal through the .cmd shim sends it via
    # cmd.exe, which mangles quotes/&/^/% in free-text goals.
    exe = shutil.which("claude.exe") or shutil.which("claude")
    if not exe:
        return False, "Claude Code CLI not found on PATH — task skipped."
    cwd = project_dir if project_dir and Path(project_dir).is_dir() else str(Path.home())
    try:
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x08000000   # CREATE_NO_WINDOW
        proc = subprocess.run(
            [exe, "-p", goal, "--permission-mode", "acceptEdits"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=cwd, timeout=_CLAUDE_TIMEOUT, shell=False, **kwargs,
        )
        tail = (proc.stdout or "").strip()[-1500:]
        if proc.returncode == 0:
            return True, tail or "completed (no output)"
        return False, f"exit {proc.returncode}: {((proc.stderr or '') + tail)[-600:]}"
    except subprocess.TimeoutExpired:
        return False, f"timed out after {_CLAUDE_TIMEOUT // 60} minutes."
    except Exception as e:
        return False, f"failed to launch: {str(e)[:200]}"


# ── The shift itself ──────────────────────────────────────────────────

def run_shift(trigger: str = "scheduled") -> str:
    if _running.is_set():
        return "A night shift is already running, sir."

    with _lock:
        data = _load()
        tasks = list(data["tasks"])
    if not tasks:
        return "The night shift queue is empty, sir — nothing to run."

    _running.set()
    _publish_update()
    lines: list[str] = []

    def log(msg: str):
        print(f"[NightShift] {msg}")
        try:
            from dashboard.bridge import bus
            bus.publish("log", f"NIGHT: {msg}")
        except Exception:
            pass

    started = datetime.now()
    log(f"Shift started ({trigger}) — {len(tasks)} task(s).")
    results = []
    try:
        for i, task in enumerate(tasks, 1):
            goal = task["goal"]
            runner = task.get("runner", "jarvis")
            log(f"[{i}/{len(tasks)}] ({runner}) {goal[:80]}")
            t0 = time.time()
            if runner == "claude":
                ok, detail = _run_with_claude(goal, task.get("project", ""), log)
            else:
                ok, detail = _run_with_jarvis(goal, log)
            mins = (time.time() - t0) / 60
            results.append((goal, runner, ok, detail, mins))
            log(f"[{i}/{len(tasks)}] {'done' if ok else 'FAILED'} in {mins:.1f} min")
    finally:
        _running.clear()

    # ── Morning report ────────────────────────────────────────────────
    done = sum(1 for r in results if r[2])
    stamp = started.strftime("%Y-%m-%d %H:%M")
    report_md = [f"## Night Shift — {stamp} ({trigger})",
                 f"**{done}/{len(results)} tasks succeeded.**", ""]
    spoken = [f"Night shift report: {done} of {len(results)} tasks succeeded."]
    for goal, runner, ok, detail, mins in results:
        mark = "✅" if ok else "❌"
        report_md.append(f"- {mark} **{goal[:120]}** _({runner}, {mins:.1f} min)_")
        report_md.append(f"  - {detail[:600]}")
        spoken.append(f"{'Done' if ok else 'Failed'}: {goal[:90]}.")
    report_text = "\n".join(report_md)

    try:
        _VAULT_REPORT.parent.mkdir(parents=True, exist_ok=True)
        old = _VAULT_REPORT.read_text(encoding="utf-8") if _VAULT_REPORT.exists() else "# Night Shift Reports\n"
        head, _, rest = old.partition("\n")
        _VAULT_REPORT.write_text(f"{head}\n\n{report_text}\n{rest}", encoding="utf-8")
    except Exception as e:
        log(f"vault report write failed: {e}")

    with _lock:
        data = _load()
        # Drop only the tasks this shift actually ran — anything queued
        # WHILE the shift was running stays for the next one.
        ran_ids = {t["id"] for t in tasks}
        data["tasks"] = [t for t in data["tasks"] if t["id"] not in ran_ids]
        data["last_run"] = stamp
        data["last_report"] = " ".join(spoken)[:1800]
        _save(data)
    _publish_update()
    log("Shift complete.")
    return " ".join(spoken)


# ── Scheduler thread ──────────────────────────────────────────────────

def start_night_shift_scheduler():
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def loop():
        last_fire_day = ""
        while True:
            try:
                with _lock:
                    data = _load()
                now = datetime.now()
                due = (data["enabled"] and data["tasks"]
                       and now.hour == int(data["hour"])
                       and now.minute == int(data["minute"])
                       and now.strftime("%Y-%m-%d") != last_fire_day)
                if due:
                    last_fire_day = now.strftime("%Y-%m-%d")
                    threading.Thread(target=run_shift, args=("scheduled",),
                                     daemon=True, name="NightShiftRun").start()
            except Exception as e:
                print(f"[NightShift] scheduler error: {e}")
            time.sleep(30)

    threading.Thread(target=loop, daemon=True, name="NightShiftScheduler").start()
    print("[NightShift] Scheduler armed.")


# ── Tool entry point ──────────────────────────────────────────────────

def night_shift(parameters: dict, player=None, speak=None) -> str:
    action = (parameters.get("action") or "list").lower().strip()

    with _lock:
        data = _load()

    if action == "add":
        goal = (parameters.get("goal") or "").strip()
        if not goal:
            return "What shall I work on tonight, sir?"
        runner = (parameters.get("runner") or "jarvis").lower()
        if runner not in ("jarvis", "claude"):
            runner = "jarvis"
        task = {"id": str(uuid.uuid4())[:8], "goal": goal, "runner": runner,
                "project": (parameters.get("project") or "").strip(),
                "added": datetime.now().isoformat(timespec="minutes")}
        with _lock:
            data = _load()
            data["tasks"].append(task)
            _save(data)
        _publish_update()
        n = len(data["tasks"])
        return (f"Queued for tonight's shift at {data['hour']:02d}:{data['minute']:02d}, sir — "
                f"{n} task{'s' if n != 1 else ''} on the docket.")

    if action == "list":
        if not data["tasks"]:
            return (f"The night shift queue is empty, sir. The shift is set for "
                    f"{data['hour']:02d}:{data['minute']:02d}.")
        items = [f"{i}. {t['goal'][:90]} ({t.get('runner', 'jarvis')})"
                 for i, t in enumerate(data["tasks"], 1)]
        return (f"Tonight at {data['hour']:02d}:{data['minute']:02d} I'll run "
                f"{len(items)} task{'s' if len(items) != 1 else ''}: " + " ".join(items))

    if action == "remove":
        idx = int(parameters.get("index") or 0)
        with _lock:
            data = _load()
            if not 1 <= idx <= len(data["tasks"]):
                return f"There are {len(data['tasks'])} tasks queued, sir — which number?"
            removed = data["tasks"].pop(idx - 1)
            _save(data)
        _publish_update()
        return f"Removed from tonight's queue: {removed['goal'][:80]}."

    if action == "clear":
        with _lock:
            data = _load()
            count = len(data["tasks"])
            data["tasks"] = []
            _save(data)
        _publish_update()
        return f"Cleared {count} task{'s' if count != 1 else ''} from the night shift queue, sir."

    if action == "schedule":
        hour = parameters.get("hour")
        minute = parameters.get("minute")
        with _lock:
            data = _load()
            if hour is not None:
                data["hour"] = max(0, min(23, int(hour)))
            if minute is not None:
                data["minute"] = max(0, min(59, int(minute)))
            data["enabled"] = True
            _save(data)
        _publish_update()
        return f"Night shift scheduled for {data['hour']:02d}:{data['minute']:02d}, sir."

    if action in ("enable", "disable"):
        with _lock:
            data = _load()
            data["enabled"] = action == "enable"
            _save(data)
        _publish_update()
        return f"Night shift {'armed' if data['enabled'] else 'disarmed'}, sir."

    if action == "run_now":
        if _running.is_set():
            return "The night shift is already running, sir."
        threading.Thread(target=run_shift, args=("manual",), daemon=True).start()
        return "Very good, sir — starting the night shift now. I'll log everything for the morning report."

    if action == "report":
        if _running.is_set():
            return "The shift is still in progress, sir."
        if data["last_report"]:
            return f"From {data['last_run']}: {data['last_report']}"
        return "No night shift has run yet, sir."

    return ("Unknown night shift action. I can: add, list, remove, clear, "
            "schedule, enable, disable, run_now, report.")
