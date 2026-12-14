"""One-time setup: installs everything, then connects YOUR OWN AI keys.

    python setup.py

Your keys are saved only on this computer (config/ is git-ignored).
"""
import getpass
import json
import shutil
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
KEYS = BASE / "config" / "api_keys.json"

print("Installing requirements (a few minutes the first time)...")
subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(BASE / "requirements.txt")], check=True)
print("Installing the browser JARVIS drives...")
subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=False)

if not KEYS.exists():
    shutil.copy(BASE / "config" / "api_keys.example.json", KEYS)
cfg = json.loads(KEYS.read_text(encoding="utf-8"))

print("\n=== Connect your AI ===")
print("JARVIS's voice runs on Google Gemini. A free key takes 1 minute:")
print("  https://aistudio.google.com/apikey")
if not str(cfg.get("gemini_api_key", "")).startswith("AIza"):
    k = getpass.getpass("Paste your Gemini API key (hidden, Enter to skip): ").strip()
    if k:
        cfg["gemini_api_key"] = k
KEYS.write_text(json.dumps(cfg, indent=4), encoding="utf-8")

print("\nOptional: a Claude API key (https://platform.claude.com/settings/keys) makes the")
print("thinking smarter. Free extra brains (Groq, Cerebras, OpenRouter...) can be added")
print("any time from the dashboard's BRAIN button.")
c = getpass.getpass("Paste a Claude API key (hidden, Enter to skip): ").strip()
if c:
    sys.path.insert(0, str(BASE))
    import llm_router
    llm_router.save_config({"providers": {"anthropic": {"enabled": True, "key": c}}})
    print("Claude connected (used after the free brains, change it under BRAIN > PAID).")

print("\nDone. Start JARVIS with:  python main.py")
