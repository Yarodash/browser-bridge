@echo off
rem Starts the Claude browser bridge in the background (if not running) and shows its status. See tools\BRIDGE.md.
cd /d "%~dp0.."
python -I tools\browser_bridge.py start
pause
