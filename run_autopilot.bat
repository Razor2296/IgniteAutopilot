@echo off
setlocal
rem The venv lives outside OneDrive: .NET Framework (pythonnet/pywebview) refuses to load
rem Python.Runtime.dll from a OneDrive folder, and OneDrive should not sync a venv anyway.
set "VENV=%LOCALAPPDATA%\IgniteAutopilot\venv"
set "PY311=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"

if not exist "%VENV%\Scripts\pythonw.exe" (
    echo Preparando Ignite Autopilot por primera vez...
    if not exist "%PY311%" (
        echo No se encontro Python 3.11 x64 en %PY311%
        pause
        exit /b 1
    )
    "%PY311%" -m venv "%VENV%" || (pause & exit /b 1)
    "%VENV%\Scripts\python.exe" -m pip install --upgrade pip
    "%VENV%\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt" || (pause & exit /b 1)
)

cd /d "%~dp0app"
start "" "%VENV%\Scripts\pythonw.exe" -m desktop.launcher
