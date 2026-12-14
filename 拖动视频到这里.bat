@echo off
setlocal
set "DIR=%~dp0"
set "PYW=%ProgramFiles%\Python313\pythonw.exe"
if exist "%PYW%" (
  start "" "%PYW%" -X utf8 "%DIR%tvsync.py" %*
  exit /b 0
)
set "PY=%ProgramFiles%\Python313\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -X utf8 "%DIR%tvsync.py" %*
if errorlevel 1 pause
