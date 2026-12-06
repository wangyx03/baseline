@echo off
rem DoorDash tracking check for Windows Task Scheduler (hourly). Log: tracking\dstracking.log
set PYTHONIOENCODING=utf-8
cd /d "%~dp0.."
echo ==== %date% %time% >> "%~dp0dstracking.log"
python "%~dp0dstracking.py" >> "%~dp0dstracking.log" 2>&1
