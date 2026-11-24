@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1

rem ============================================================
rem  chatview background start (pythonw, silent)
rem    start-bg.bat [--port 8899]
rem  Stop with: stop.bat
rem ============================================================

set "SCRIPTS=%~dp0"
pushd "%SCRIPTS%.." >nul 2>&1
set "ROOT=%CD%"
popd >nul 2>&1

set "PORT=8899"
:parse
if "%~1"=="" goto parsed
if /i "%~1"=="--port" ( set "PORT=%~2" & shift & shift & goto parse )
shift
goto parse
:parsed

rem ---- locate pythonw (no console window) ----
set "PYW=%ROOT%\.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=%ROOT%\..\studio\.venv\Scripts\pythonw.exe"
if not exist "%PYW%" (
    echo [ERROR] pythonw.exe not found. Run scripts\setup-env.bat first.
    exit /b 1
)

rem ---- single instance check ----
set "BUSY="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:%PORT% .*LISTENING"') do set "BUSY=%%p"
if defined BUSY (
    echo [INFO] Port %PORT% already in use ^(PID %BUSY%^), not starting again.
    echo        Restart with: scripts\start.bat --restart
    exit /b 0
)

if not exist "%ROOT%\runtime\logs" mkdir "%ROOT%\runtime\logs" >nul 2>&1

rem ---- launch the watchdog in background; it starts and keeps server alive ----
start "" /b "%PYW%" -B "%ROOT%\backend\watchdog.py"

echo [STARTED] Running in background. Logs: runtime\logs\
echo           Open http://127.0.0.1:%PORT%/ in a few seconds.
echo           Stop with: scripts\stop.bat
