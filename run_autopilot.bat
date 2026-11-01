@echo off
setlocal
cd /d "%~dp0app"
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" launcher.py
) else (
    echo Missing .venv. Run: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    pause
)
