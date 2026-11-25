@echo off
setlocal

rem ============================================================
rem  chatview restart script
rem    restart.bat              restart the server (supervisor stays up)
rem    restart.bat --port 9000
rem
rem  Writes the restart signal file; the supervisor reloads server.py for us.
rem  No new background task appears, which is the whole point.
rem ============================================================

set "SCRIPTS=%~dp0"
pushd "%SCRIPTS%.." >nul 2>&1
set "ROOT=%CD%"
popd >nul 2>&1

set "PORT=8899"
if /i "%~1"=="--port" set "PORT=%~2"
if /i "%~2"=="--port" set "PORT=%~3"

if not exist "%ROOT%\runtime\control" mkdir "%ROOT%\runtime\control" >nul 2>&1

if not exist "%ROOT%\runtime\supervisor.pid" (
    echo [ERROR] supervisor is not running. Start it first: scripts\start.bat
    exit /b 1
)

rem dev.py sends the signal, waits for the port to free and for /api/sessions
rem to answer -- all the retry logic lives there, not duplicated here.
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%ROOT%\scripts\dev.py" restart --port %PORT%
