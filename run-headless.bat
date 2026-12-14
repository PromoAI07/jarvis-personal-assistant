@echo off
REM JARVIS — browser-only mode WITH console (for debugging).
REM For the silent app experience use the JARVIS desktop shortcut instead.
cd /d "%~dp0"
"%LOCALAPPDATA%\Programs\Python\Python312\python.exe" main.py --headless
pause
