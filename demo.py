"""
Try the JARVIS command deck with demo data. No keys, no microphone, nothing
on your computer is touched.

    python demo.py            then open http://127.0.0.1:8765

Everything you see is sample data: a scripted conversation, a sample inbox,
notes and tasks in a temporary vault, and fake "demo" brain keys.
Press Ctrl+C to stop.
"""

from __future__ import annotations

import math
import os
import random
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
os.chdir(BASE)
URL = "http://127.0.0.1:8765"

# ── 1. a sample vault in a temp folder ─────────────────────────────────
TMP = Path(tempfile.mkdtemp(prefix="jarvis_demo_"))
VAULT = TMP / "vault"
NOTES = {
    "JARVIS/night-shift-reports.md": "# Night shift reports\n",
    "Work/Product Launch.md": "# Product launch\n- [ ] Finish the launch email\n- [ ] Record the demo video\n- [x] Book the venue\n",
    "Work/Q1 Budget.md": "# Q1 budget\n- [ ] Review marketing spend\n- [ ] Send numbers to Sarah\n",
    "Work/Meeting Notes.md": "# Monday sync\nDecisions: ship on the 20th.\n",
    "Personal/Errands.md": "# Errands\n- [ ] Book the dentist\n- [ ] Renew passport\n",
    "Personal/Trip to Lisbon.md": "# Lisbon trip\n- [ ] Pick a hotel in Alfama\n- [ ] Buy museum passes\n",
    "Learning/Python Ideas.md": "# Python ideas\n- [ ] Build a home dashboard\n",
    "Learning/Books.md": "# Reading list\n- Deep Work\n- Atomic Habits\n",
}
for rel, text in NOTES.items():
    p = VAULT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    time.sleep(0.01)

# ── 2. AI brains with obviously fake keys, in the temp folder ──────────
import llm_router as R

R.CONFIG_PATH = TMP / "llm_providers.json"
R.STATS_PATH = TMP / "llm_router_stats.json"
R.KEYS_PATH = TMP / "api_keys.json"
R.KEYS_PATH.write_text('{"gemini_api_key": "demo-gemini-key-0000"}', encoding="utf-8")
R._cfg_cache["cfg"] = None
R.ensure_ollama = lambda *a, **k: False          # the demo never starts anything
R.list_models = lambda name: [R._pcfg(name)["smart"], R._pcfg(name)["fast"]]
R.save_config({"mode": "auto", "paid": "last_resort", "providers": {
    "gemini": {"enabled": True},
    "groq": {"enabled": True, "key": "demo-groq-key-0000"},
    "cerebras": {"enabled": True, "key": "demo-cerebras-key-0000"},
    "openrouter": {"enabled": True, "key": "demo-openrouter-key-0000"},
    "anthropic": {"enabled": True, "key": "demo-claude-key-0000"},
    "ollama": {"enabled": False},
}})
for name, lat in (("groq", 0.6), ("cerebras", 0.5), ("gemini", 1.4), ("openrouter", 2.8), ("anthropic", 2.2)):
    R._stats_get()[name] = {"lat_smart": lat * 1.6, "lat_fast": lat, "last_ok": time.time(),
                            "days": {R._today(): {"ok": random.randint(20, 90), "fail": random.randint(0, 3)}}}

# ── 3. sample inbox, night shift, usage meter and microphones ──────────
import actions.gmail_control as gm
import agent.night_shift as ns
import gemini_usage as gu
import sounddevice as sd
from dashboard import server
from dashboard.bridge import bus

server.VAULT = VAULT
server.BUSINESSES = [(d.name, d.name) for d in sorted(VAULT.iterdir()) if d.is_dir() and d.name != "JARVIS"]
gm.gmail_configured = lambda: True
gm.get_cached_inbox = lambda: {"emails": [
    {"from_name": "Sarah Chen", "subject": "Tomorrow's call moved to 3 PM", "date": "09:12",
     "snippet": "Hi! Something came up, can we push the product call to 3 PM? Same link."},
    {"from_name": "SkyJet Airlines", "subject": "Check-in is open for your flight", "date": "08:47",
     "snippet": "Your flight to Lisbon departs Friday 10:40. Check in now to choose your seat."},
    {"from_name": "GitHub", "subject": "Your pull request was merged", "date": "Yesterday",
     "snippet": "Merged: add voice-controlled map window. 3 files changed."},
    {"from_name": "Bank Alerts", "subject": "Monthly statement ready", "date": "Mon",
     "snippet": "Your December statement is available in online banking."},
]}
NIGHT = {"enabled": True, "hour": 2, "minute": 30, "running": False, "last_run": "",
         "tasks": [{"goal": "Research the best budget laptops and write a report", "runner": "agent"}]}
ns.get_status = lambda: NIGHT

_real_usage = gu.USAGE.snapshot          # the meter itself (gu.snapshot calls it)
def _demo_usage():
    s = _real_usage()
    s["totals"] = {"requests": 318, "tokens": 1_240_000, "in": 1_010_000, "out": 230_000, "blocked": 0, "local": 4}
    for m, (req, tok) in zip(s["models"], ((24, 980_000), (61, 190_000), (233, 70_000))):
        m.update(requests=req, tokens=tok, **{"in": int(tok * .8), "out": int(tok * .2)})
    for i, d in enumerate(s["week"]):
        d.update(requests=180 + i * 25, tokens=int(600_000 + 140_000 * math.sin(i) ** 2 + i * 50_000))
    return s
gu.snapshot = _demo_usage
gu.USAGE.snapshot = _demo_usage

sd.query_devices = lambda *a, **k: [
    {"name": "Microphone (USB Audio Device)", "max_input_channels": 1, "hostapi": 0},
    {"name": "Headset Microphone (Bluetooth)", "max_input_channels": 1, "hostapi": 0},
    {"name": "Laptop Microphone Array", "max_input_channels": 2, "hostapi": 0}]
sd.query_hostapis = lambda *a, **k: {"name": "MME"}

# ── 4. a scripted conversation that drives the live neural core ────────
TURNS = [
    ("Jarvis, what's on my plate today?", "Reading your vault", "obsidian_vault",
     "Good morning, sir. Three things stand out: finish the launch email, book the dentist, "
     "and review the Q1 budget. Shall I start with the email?"),
    ("Show me the Eiffel Tower on the map.", "Working the map", "map_window",
     "The Eiffel Tower is on your map, sir. Shall I switch to satellite view?"),
    ("Any important emails?", "Checking your email", "gmail_control",
     "Two worth your attention, sir. Sarah moved tomorrow's call to 3 PM, "
     "and check-in is open for your Lisbon flight."),
    ("Which brain are you using?", "Switching brains", "ai_brains",
     "Cerebras for quick thinking right now, sir, with Groq, Gemini and Claude behind it. "
     "If one runs out, I swap automatically."),
    ("Tonight, research the best budget laptops and write me a report.", "Managing the night shift",
     "night_shift", "Queued for tonight, sir. The report will be waiting in your vault by morning."),
    ("Open Spotify and play something relaxing.", "Opening application", "open_app",
     "Spotify is open and playing a relaxing mix, sir."),
]


def _speak(text: str):
    bus.publish("state", "SPEAKING")
    t_end = time.time() + max(2.5, len(text) / 16)
    while time.time() < t_end:
        lvl = abs(math.sin(time.time() * 7.3)) * 0.6 + random.random() * 0.4
        bus.publish("level", round(lvl, 3))
        time.sleep(0.07)
    bus.publish("level", 0.0)


def _listen(text: str):
    bus.publish("state", "LISTENING")
    t_end = time.time() + 1.6
    while time.time() < t_end:
        bus.publish("miclevel", round(0.25 + random.random() * 0.55, 3))
        time.sleep(0.08)
    bus.publish("miclevel", 0.0)
    bus.publish("log", f"You: {text}")


def _turn(you, label, tool, reply):
    _listen(you)
    bus.publish("state", "THINKING")
    bus.publish("activity", label)
    bus.publish("console", f"[JARVIS] 📞 {tool}")
    bus.publish("console", f"[Brain] answered by {random.choice(['Cerebras', 'Groq', 'Google Gemini'])}")
    time.sleep(1.4)
    bus.publish("console", f"[JARVIS] 📤 {tool} -> done")
    bus.publish("activity", "")
    bus.publish("log", f"Jarvis: {reply}")
    _speak(reply)
    bus.publish("state", "LISTENING")
    time.sleep(2.2)


def _typed(text: str):
    """Typed commands in the demo get a friendly canned answer."""
    def run():
        _turn(text, "Thinking", "demo",
              "This is the demo, sir, so I can't act on that. Run setup.py with your own key "
              "and I'll do it for real.")
    threading.Thread(target=run, daemon=True).start()


def _script():
    time.sleep(2.0)
    bus.publish("log", "SYS: JARVIS online. (demo mode: sample data, no keys)")
    while True:
        for t in TURNS:
            _turn(*t)


if __name__ == "__main__":
    bus.command_handler = _typed
    bus.mute_handler = lambda muted: bus.publish("mutestate", bool(muted))
    server.start_dashboard()
    threading.Thread(target=_script, daemon=True).start()
    print(f"JARVIS demo running at {URL}  (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv:
        time.sleep(1.5)
        webbrowser.open(URL)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Demo stopped.")
