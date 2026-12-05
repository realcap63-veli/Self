@echo off
rem Starts the "Hey Self" listener in the background.
rem Keep this file next to wake_launcher_vosk.py and put a SHORTCUT to it in shell:startup.
cd /d "%~dp0"
where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw wake_launcher_vosk.py
) else (
    start "" /min python wake_launcher_vosk.py
)
