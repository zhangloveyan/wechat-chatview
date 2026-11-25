@echo off
setlocal

rem ============================================================
rem  chatview stop script
rem    stop.bat              stop (verifies the process is ours)
rem    stop.bat --quiet      silent, used by start.bat --restart
rem    stop.bat --port 9000
rem
rem  NOTE: no delayedexpansion here. cmd.exe fails to resolve labels after
rem  `shift` inside parenthesised blocks when it is on, and `!VAR!` in a
rem  loop body then silently reads the wrong value.
rem ============================================================

set "QUIET=0"
set "PORT=8899"

for %%A in (%*) do (
    if /i "%%~A"=="--quiet" set "QUIET=1"
)
if /i "%~1"=="--port" set "PORT=%~2"
if /i "%~2"=="--port" set "PORT=%~3"

set "KILLED=0"

rem ---- stop whoever listens on the port, but only if it is server.py ----
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:%PORT% .*LISTENING"') do (
    for /f "delims=" %%c in ('powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId=%%p' -ErrorAction SilentlyContinue).CommandLine" 2^>nul ^| findstr /i "server.py"') do (
        taskkill /PID %%p /F >nul 2>&1
        if "%QUIET%"=="0" echo [STOPPED] server.py  PID %%p
        set "KILLED=1"
    )
)

rem ---- stop the watchdog by exact command line match ----
for /f "tokens=2 delims=," %%p in ('tasklist /FI "IMAGENAME eq pythonw.exe" /FO CSV /NH 2^>nul') do (
    for /f "delims=" %%c in ('powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId=%%~p' -ErrorAction SilentlyContinue).CommandLine" 2^>nul ^| findstr /i "backend\\watchdog.py"') do (
        taskkill /PID %%~p /F >nul 2>&1
        if "%QUIET%"=="0" echo [STOPPED] watchdog PID %%~p
        set "KILLED=1"
    )
)

rem ---- also catch a plain python.exe running watchdog.py (foreground mode) ----
for /f "tokens=2 delims=," %%p in ('tasklist /FI "IMAGENAME eq python.exe" /FO CSV /NH 2^>nul') do (
    for /f "delims=" %%c in ('powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId=%%~p' -ErrorAction SilentlyContinue).CommandLine" 2^>nul ^| findstr /i "backend\\watchdog.py"') do (
        taskkill /PID %%~p /F >nul 2>&1
        if "%QUIET%"=="0" echo [STOPPED] watchdog PID %%~p
        set "KILLED=1"
    )
)

if "%KILLED%"=="0" (
    if "%QUIET%"=="0" echo [INFO] No chatview service running on port %PORT%.
)
exit /b 0
