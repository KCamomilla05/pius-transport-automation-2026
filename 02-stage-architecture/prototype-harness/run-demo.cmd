@echo off
setlocal
set "PY=%LOCALAPPDATA%\pius-transport\p1-venv\Scripts\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo Python environment missing. See README.md.
    pause
    exit /b 1
)
"%PY%" -B -X utf8 "%~dp0gui.py"
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" pause
exit /b %RESULT%
