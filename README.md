# JARVIS Personal Assistant

### An upgraded build of MARK XXXIX by [FatihMakes](https://github.com/FatihMakes)

A real-time voice AI for Windows that hears you, sees your screen, and controls your
computer. Talk to it like a person: open apps, search, check email, run maps, edit
your notes, and more. It runs on your own free AI keys, and keeps working when one
runs out.

The original assistant, MARK XXXIX, was created by **[FatihMakes](https://github.com/FatihMakes)**.
This repository upgrades his build with a web command deck, a multi-AI brain router,
a free offline backup voice and more. See [NOTICE.md](NOTICE.md) for the full list.

---

## What it can do

| Feature | What you say |
|---|---|
| Real-time voice | Talk naturally, in any language (Gemini Live) |
| Apps and system | "Open Spotify", "volume to 30", "close Chrome" |
| Screen and camera vision | "What's on my second screen?", "open the camera" |
| Web and YouTube | "Search the latest AI news", "play lo-fi on YouTube" |
| Maps window | "Show me the Eiffel Tower", "zoom in", "satellite", "move it to screen 2" |
| Email (Gmail) | "Any unread email?", "read the second one" |
| Notes (Obsidian vault) | "What are my open tasks?", "add this to my plan" |
| Night Shift | "Tonight, research X and write me a report" |
| Command deck | Dashboard at http://127.0.0.1:8765 with live stats and controls |
| Never out of quota | Swaps between many free AI models, plus a free offline backup voice |

## Quick start (Windows 10/11)

1. Install **Python 3.12** from https://python.org (tick "Add to PATH").
2. Download this project (green **Code** button, then **Download ZIP**), or:
   ```
   git clone https://github.com/PromoAI07/jarvis-personal-assistant.git
   cd jarvis-personal-assistant
   ```
3. Run the setup. It installs everything and asks for your own key:
   ```
   python setup.py
   ```
4. Start JARVIS:
   ```
   python main.py
   ```
   or `python main.py --headless` for the dashboard-only mode.

## Your AI keys (bring your own)

This project ships with **no keys**. Each user connects their own:

| Key | Needed? | Where to get it |
|---|---|---|
| Google Gemini | **Yes** (voice) | Free: https://aistudio.google.com/apikey |
| Claude (Anthropic) | Optional, smarter thinking | https://platform.claude.com/settings/keys |
| Groq, Cerebras, OpenRouter, Mistral, GitHub Models, NVIDIA, SambaNova | Optional, free extra brains | Add them in the dashboard: **BRAIN** button |
| Ollama | Optional, offline brain | https://ollama.com, then `ollama pull llama3.2:3b` |

Keys are stored only on your computer in `config/` (never uploaded; the folder is git-ignored).

## Optional extras

- **Gmail**: add `gmail_address` and a Google App Password to `config/api_keys.json`.
- **Obsidian notes**: set `obsidian_vault_path` in `config/api_keys.json`. Without it,
  JARVIS keeps its notes in a local `vault/` folder.
- **Microphone**: set `mic_device_name` (part of the name is enough) if JARVIS picks the wrong one.

## Privacy

Everything runs on your machine. Voice and thinking go to the AI providers whose keys
you add, under their terms. Memories, voice profiles and logs stay in local folders
that are git-ignored.

## License

[CC BY-NC 4.0](LICENSE), the original project's license: free to use, share and change
for non-commercial purposes, with credit to FatihMakes, the original creator.
