@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1

rem ============================================================
rem  chatview stop script
rem    stop.bat              stop (verifies the process is ours)
rem    stop.bat --quiet      silent, used by start.bat --restart
rem    stop.bat --port 9000
rem ============================================================

set "QUIET=0"
set "PORT=8899"
:parse
if "%~1"=="" goto parsed
if /i "%~1"=="--quiet" ( set "QUIET=1" & shift & goto parse )
if /i "%~1"=="--port"  ( set "PORT=%~2" & shift & shift & goto parse )
shift
goto parse
:parsed

set "KILLED=0"

rem ---- stop whoever listens on the port, but only if it is server.py ----
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:%PORT% .*LISTENING"') do (
    set "CMDLINE="
    for /f "tokens=*" %%c in ('powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId=%%p' -ErrorAction SilentlyContinue).CommandLine" 2^>nul') do set "CMDLINE=%%c"
    echo !CMDLINE! | findstr /i "server.py" >nul
    if not errorlevel 1 (
        taskkill /PID %%p /F >nul 2>&1
        if "%QUIET%"=="0" echo [STOPPED] server.py  PID %%p
        set "KILLED=1"
    ) else (
        if "%QUIET%"=="0" echo [SKIP] PID %%p is not server.py, left alone
    )
)

rem ---- stop the watchdog by exact command line match ----
for /f "tokens=2 delims=," %%p in ('tasklist /FI "IMAGENAME eq pythonw.exe" /FO CSV /NH 2^>nul') do (
    set "CMD2="
    for /f "tokens=*" %%c in ('powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId=%%~p' -ErrorAction SilentlyContinue).CommandLine" 2^>nul') do set "CMD2=%%c"
    echo !CMD2! | findstr /i "chatview\\backend\\watchdog.py" >nul
    if not errorlevel 1 (
        taskkill /PID %%~p /F >nul 2>&1
        if "%QUIET%"=="0" echo [STOPPED] watchdog PID %%~p
        set "KILLED=1"
    )
)

if "%KILLED%"=="0" (
    if "%QUIET%"=="0" echo [INFO] No chatview service running on port %PORT%.
)
exit /b 0
