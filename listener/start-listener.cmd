@echo off
rem Starts the listener in the background with no window. Its messages go to listener.log.
cd /d "%~dp0"
start "" "%~dp0..\.venv\Scripts\pythonw.exe" listener.py
