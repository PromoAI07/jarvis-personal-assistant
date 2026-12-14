@echo off
cd /d "%~dp0"
set "PYTHON=python"

REM ── CLOUD MODE (normal): Gemini handles everything; Ollama is only a ──
REM    silent safety net if Gemini rate-limits. This is the default revert.
set JARVIS_FORCE_LOCAL=

echo Launching JARVIS in CLOUD mode (Gemini)...
"%PYTHON%" main.py
pause
