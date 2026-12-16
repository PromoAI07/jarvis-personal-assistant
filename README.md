<div align="center">

# J.A.R.V.I.S Personal Assistant

**A real-time voice AI for Windows that hears you, sees your screen and runs your computer.**

An upgraded build of [MARK XXXIX by FatihMakes](https://github.com/FatihMakes).

![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D6?logo=windows&logoColor=white)
![Gemini Live](https://img.shields.io/badge/voice-Gemini%20Live-8E75B2?logo=googlegemini&logoColor=white)
![AI brains](https://img.shields.io/badge/AI%20brains-15-ff3dbe)
![Voice tools](https://img.shields.io/badge/voice%20tools-30-00e5ff)
![License](https://img.shields.io/badge/license-CC%20BY--NC%204.0-lightgrey)
![No keys inside](https://img.shields.io/badge/keys%20inside-none-success)

<img src="docs/images/dashboard.png" alt="JARVIS command deck: live neural core, conversation, inbox, projects and system stats" width="100%">

<sub>The real JARVIS command deck, running <code>python demo.py</code> (sample data, no keys).</sub>

</div>

---

## See it before you install it

Want to look around first? The demo runs the real interface with sample data. No keys, no microphone,
nothing on your computer is touched:

```
git clone https://github.com/PromoAI07/jarvis-personal-assistant.git
cd jarvis-personal-assistant
pip install fastapi uvicorn psutil sounddevice python-multipart
python demo.py
```

It opens http://127.0.0.1:8765 with JARVIS holding a scripted conversation.

## At a glance

| | |
|---|---|
| Voice commands JARVIS can act on | **30 tools** (apps, web, maps, email, files, screen, camera, notes...) |
| AI brains it can think with | **15 providers**, **10 of them free** (Gemini, Groq, Cerebras, OpenRouter, Claude, local Ollama...) |
| Gemini voice models in its chain | **6**, each with its own free daily quota |
| Gemini text models it falls back through | **10** |
| When every cloud model is used up | Free **offline backup voice** (local speech recognition + Windows voice) |
| Code | **19,149 lines** of Python in **48 files** |
| Keys included | **None.** You connect your own. |

## The neural core

<div align="center">
<img src="docs/images/neural-core.gif" alt="Animated neural core reacting to JARVIS's voice" width="420">
</div>

The center of the deck reacts live to JARVIS's state: listening, thinking and speaking, pulsing with
his actual voice level.

## What it can do

<table>
<tr>
<td width="50%">

**Talk naturally, in any language**
Real-time conversation on Gemini Live. Interrupt, change your mind, switch languages.

**Run your computer**
"Open Spotify", "volume to 30", "brightness down", "close Chrome".

**See your screens and camera**
"What's on my second screen?", "click the Skip Ad button", "open the camera".

**News and web search, free**
"What's going on in the world?", "technology news", "Bitcoin price". Live headlines from BBC, Google News and Al Jazeera, with no key and no quota.

**Maps on command**
"Show me the Eiffel Tower", "zoom in", "satellite", "directions to the airport", "move it to screen 2".

</td>
<td width="50%">

**Email**
"Any unread email?", "read the second one", "email Sarah that I'll be there".

**Your notes (Obsidian)**
"What are my open tasks?", "add this to my plan", "what did I write about the budget?".

**Night Shift**
"Tonight, research the best budget laptops and write me a report." Done by morning.

**Never out of quota**
It swaps between many free AI models automatically, and falls back to a free offline voice.

</td>
</tr>
</table>

<div align="center">
<img src="docs/images/thinking.png" alt="JARVIS thinking, with the activity banner and live console" width="100%">
<sub>Thinking: the banner says what it's doing, the console shows every tool call and which AI brain answered.</sub>
</div>

## Pick your AI brains

<div align="center">
<img src="docs/images/ai-brains.png" alt="AI BRAINS panel: choose and rank Gemini, Groq, Cerebras, OpenRouter, Claude and more" width="100%">
<sub>The BRAIN button: add free keys, pick models, choose Auto, Best answer, Fastest or One brain. Shown with demo keys.</sub>
</div>

## How it never runs out

| Step | What happens |
|:---:|---|
| 1 | **You speak.** Gemini Live hears you. It has **6 voice models**, each with its own free daily quota; when one runs out, the next takes over. |
| 2 | **All voice models used up?** JARVIS switches to the **free offline backup voice** (speech recognition on your PC + the Windows voice) and retries Gemini every 10 minutes. |
| 3 | **Every thought goes to the AI brains router.** Free brains first (Groq, Cerebras, Gemini, OpenRouter...), ranked by speed and quality measured on your PC. |
| 4 | **A brain hits its limit?** The next one answers in the same moment. Gemini alone has **10 models** to fall back through. |
| 5 | **Paid brains** (Claude, OpenAI) are used only if you add them and allow it. **Local Ollama** is the last resort and works with no internet. |

## Quick start (Windows 10/11)

1. Install **Python 3.12** from https://python.org (tick "Add to PATH").
2. Get the code (green **Code** button, **Download ZIP**), or:
   ```
   git clone https://github.com/PromoAI07/jarvis-personal-assistant.git
   cd jarvis-personal-assistant
   ```
3. Run the setup. It installs everything and asks for **your own** key:
   ```
   python setup.py
   ```
4. Start JARVIS:
   ```
   python main.py
   ```
   or `python main.py --headless` to use only the web command deck.

### Requirements

| | Minimum | Recommended |
|---|---|---|
| System | Windows 10 | Windows 11 |
| Memory | 8 GB | 16 GB (for the offline brain) |
| Microphone | any | a headset or USB mic |
| Keys | a free Google Gemini key | plus any free extra brains |

## Your AI keys (bring your own)

This project ships with **no keys**. Each user connects their own:

| Key | Needed? | Where to get it |
|---|---|---|
| Google Gemini | **Yes** (voice) | Free: https://aistudio.google.com/apikey |
| Claude (Anthropic) | Optional, smarter thinking | https://platform.claude.com/settings/keys |
| Groq, Cerebras, OpenRouter, Mistral, GitHub Models, NVIDIA, SambaNova | Optional, free extra brains | Dashboard **BRAIN** button |
| Ollama | Optional, offline brain | https://ollama.com, then `ollama pull llama3.2:3b` |

Keys are stored only on your computer in `config/` (git-ignored, never uploaded).

## Optional extras

- **Gmail**: add `gmail_address` and a Google App Password to `config/api_keys.json`.
- **Obsidian notes**: set `obsidian_vault_path` in `config/api_keys.json`. Without it, JARVIS keeps notes in a local `vault/` folder.
- **Microphone**: set `mic_device_name` (part of the name is enough), or pick it in the deck's INPUT menu.
- **Force the offline voice**: set the environment variable `JARVIS_VOICE_MODE=local`.

## FAQ

**Is it free?** Yes. With a free Gemini key everything works, and the free extra brains raise your daily limits. Paid brains (Claude, OpenAI) are only used if you add them and allow it.

**Does it send my data anywhere?** Your voice and requests go to the AI providers whose keys you add. Web searches go to Exa (free, no key), with Gemini and Wikipedia as backups, and news topics to Google News. Memories, voice profiles, notes and logs stay on your computer.

**Mac or Linux?** It is built and tested on Windows. Many features use Windows APIs.

**JARVIS stopped talking.** If every voice model is out of quota it switches to the backup voice and retries Gemini every 10 minutes. Adding more free brains in the BRAIN panel helps most.

## Credits and license

- Original assistant: **MARK XXXIX by [FatihMakes](https://github.com/FatihMakes)**. This repository is an upgraded build of his work. See [NOTICE.md](NOTICE.md) for what changed.
- License: [CC BY-NC 4.0](LICENSE), the original project's license. Free to use, share and change for non-commercial purposes, with credit to FatihMakes.
- [anime.js](https://github.com/juliangarnier/anime) by Julian Garnier (MIT) powers the deck's animations.
- JARVIS is a fan name; this project is not affiliated with or endorsed by Marvel.
