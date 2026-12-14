@echo off
cd /d "%~dp0"
set "PYTHON=python"

REM ── LOCAL MODE: text/agent reasoning runs on Ollama (llama3.2:3b) ──
REM    Voice (hearing + speaking) still runs on Gemini Live — that cannot
REM    be local on this hardware. To revert, just run  run-cloud.bat.
set JARVIS_FORCE_LOCAL=1
set JARVIS_LOCAL_KEEPALIVE=30m

echo ===================================================
echo   JARVIS  -  LOCAL MODE  (Ollama for text + agent)
echo   Voice still runs on Gemini Live.
echo   Revert anytime: run  run-cloud.bat
echo ===================================================
echo.

REM Make sure the Ollama server is running (local mode needs it).
tasklist /FI "IMAGENAME eq ollama.exe" 2>NUL | find /I "ollama.exe" >NUL
if errorlevel 1 (
  echo Starting Ollama server...
  start "" "%LOCALAPPDATA%\Programs\Ollama\ollama app.exe"
  timeout /t 4 /nobreak >nul
)

echo Warming up the local model ^(first load ~30-45s, one time^)...
"%PYTHON%" -c "import local_client; local_client.warm_up()"
echo.

echo Launching JARVIS in LOCAL mode...
"%PYTHON%" main.py
pause
