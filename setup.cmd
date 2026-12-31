@echo off
rem Horncall setup: hooks up your AI tools, pairs the phone and sends a test order.
rem It copies Horncall to %LOCALAPPDATA%\Horncall\app - this folder can be deleted afterwards.
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set PY=
rem Each candidate is run, not just looked up: the Microsoft Store's "python" alias is on PATH but is no Python.
for %%C in ("py -3" "python" "python3") do if not defined PY %%~C -c "import sys, venv; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set PY=%%~C
rem Installed without "Add python.exe to PATH": the standard folders.
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do if not defined PY "%%~D\python.exe" -c "import sys, venv; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set PY="%%~D\python.exe"
if not defined PY (
  echo Python 3.10 or newer is needed: https://www.python.org/downloads/
  echo Install it, then run setup.cmd again.
  pause
  exit /b 1
)
%PY% plugin\hooks\approver_launcher.py setup
rem The wizard waits for Enter itself; pause only if it stopped with an error.
if errorlevel 1 pause
