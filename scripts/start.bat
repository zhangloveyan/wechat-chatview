@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1

rem ============================================================
rem  chatview launcher (foreground, shows log)
rem    start.bat              start; if running, just report
rem    start.bat --restart    stop then start
rem    start.bat --port 9000  use another port
rem ============================================================

set "SCRIPTS=%~dp0"
pushd "%SCRIPTS%.." >nul 2>&1
set "ROOT=%CD%"
popd >nul 2>&1

set "PORT=8899"
set "RESTART=0"

:parse
if "%~1"=="" goto parsed
if /i "%~1"=="--restart" ( set "RESTART=1" & shift & goto parse )
if /i "%~1"=="--port"    ( set "PORT=%~2"   & shift & shift & goto parse )
shift
goto parse
:parsed

if "%RESTART%"=="1" (
    call "%SCRIPTS%stop.bat" --quiet
    ping -n 2 127.0.0.1 >nul 2>&1
)

rem ---- locate python: prefer project .venv ----
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%ROOT%\..\studio\.venv\Scripts\python.exe"
if not exist "%PY%" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python not found.
        echo         Run scripts\setup-env.bat first.
        exit /b 1
    )
    set "PY=python"
)

rem ---- single instance: is the port already held by our server? ----
set "BUSY="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:%PORT% .*LISTENING"') do set "BUSY=%%p"

if defined BUSY (
    set "CMDLINE="
    for /f "tokens=*" %%c in ('powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId=%BUSY%' -ErrorAction SilentlyContinue).CommandLine" 2^>nul') do set "CMDLINE=%%c"
    echo !CMDLINE! | findstr /i "server.py" >nul
    if not errorlevel 1 (
        echo [INFO] Already running on port %PORT% ^(PID %BUSY%^).
        echo        Restart: scripts\start.bat --restart
        echo        Stop:    scripts\stop.bat
        exit /b 0
    ) else (
        echo [ERROR] Port %PORT% is held by another program ^(PID %BUSY%^).
        echo         Try: scripts\start.bat --port 9000
        exit /b 1
    )
)

if not exist "%ROOT%\runtime\logs" mkdir "%ROOT%\runtime\logs" >nul 2>&1
if not exist "%ROOT%\runtime\data" mkdir "%ROOT%\runtime\data" >nul 2>&1

echo ============================================================
echo  chatview   %ROOT%
echo  Python     %PY%
echo  Port       %PORT%
echo  Stop       scripts\stop.bat
echo ============================================================
echo.

cd /d "%ROOT%\backend"
"%PY%" -B -u server.py --port %PORT%
