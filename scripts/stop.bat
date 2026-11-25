@echo off
setlocal

rem ============================================================
rem  chatview stop script
rem    stop.bat              stop the supervisor and its server
rem    stop.bat --port 9000
rem
rem  Sends the stop signal file (runtime\control\stop); the supervisor reads it,
rem  kills its server child and exits. Falls back to killing server.py by port
rem  if no supervisor is present (e.g. it was started manually).
rem
rem  NOTE: no delayedexpansion. cmd fails to resolve labels after shift inside
rem  parenthesised blocks when it is on.
rem ============================================================

set "SCRIPTS=%~dp0"
pushd "%SCRIPTS%.." >nul 2>&1
set "ROOT=%CD%"
popd >nul 2>&1

set "PORT=8899"
if /i "%~1"=="--port" set "PORT=%~2"
if /i "%~2"=="--port" set "PORT=%~3"

if not exist "%ROOT%\runtime\control" mkdir "%ROOT%\runtime\control" >nul 2>&1

rem ---- ask the supervisor to exit ----
if exist "%ROOT%\runtime\supervisor.pid" (
    echo stop > "%ROOT%\runtime\control\stop"
    echo [SIGNAL] asked supervisor to stop
    rem give it up to 10s
    for /l %%i in (1,1,10) do (
        ping -n 2 127.0.0.1 >nul 2>&1
        if not exist "%ROOT%\runtime\supervisor.pid" goto gone
    )
    echo [WARN] supervisor still running, will force-kill below
) else (
    echo [INFO] no supervisor running
)

:gone
rem ---- fallback: kill whatever holds the port, only if it is server.py ----
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:%PORT% .*LISTENING"') do (
    for /f "delims=" %%c in ('powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId=%%p' -ErrorAction SilentlyContinue).CommandLine" 2^>nul ^| findstr /i "server.py"') do (
        taskkill /PID %%p /F >nul 2>&1
        echo [STOPPED] server.py PID %%p
    )
)

rem ---- also clear a stray supervisor.py if the pid file trick failed ----
for /f "tokens=2 delims=," %%p in ('tasklist /FI "IMAGENAME eq python.exe" /FO CSV /NH 2^>nul') do (
    for /f "delims=" %%c in ('powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId=%%~p' -ErrorAction SilentlyContinue).CommandLine" 2^>nul ^| findstr /i "supervisor.py"') do (
        taskkill /PID %%~p /F >nul 2>&1
        echo [STOPPED] supervisor PID %%~p
    )
)

echo [DONE]
exit /b 0
