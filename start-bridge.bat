@echo off
rem Starts the Claude browser bridge (127.0.0.1:8766) in the background if it is not running, then shows its status.
rem Docs: tools\BRIDGE.md. Stop it: python -I tools\browser_bridge.py stop
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -I tools\browser_bridge.py start
if errorlevel 1 (
  echo.
  echo Bridge did not start, see automation\logs\browser-bridge.log
)
echo.
pause
