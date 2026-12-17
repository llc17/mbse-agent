@echo off
setlocal
chcp 65001 >nul
if defined V13_PYTHON (
    set "PY_BIN=%V13_PYTHON%"
) else if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY_BIN=%~dp0.venv\Scripts\python.exe"
) else if exist "%~dp0..\week11\.venv\Scripts\python.exe" (
    set "PY_BIN=%~dp0..\week11\.venv\Scripts\python.exe"
) else (
    set "PY_BIN=python"
)
set "V13_CLI_CMD=.\v13.cmd"
"%PY_BIN%" -X utf8 -B "%~dp0v13.py" %*
exit /b %errorlevel%
