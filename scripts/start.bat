@echo off
setlocal
rem ============================================================
rem  chatview launcher (foreground, shows log)
rem    start.bat              start; if running, just report
rem    start.bat --restart    stop then start
rem    start.bat --port 9000  use another port
rem
rem  Constraints learned the hard way:
rem   1) Keep this file pure ASCII. Chinese comments garbled once the
rem      console codepage differs, and a bad byte shifts cmd's parser.
rem   2) Keep CRLF line endings. Windows cmd mis-parses .bat saved as LF.
rem   3) Do NOT enable delayedexpansion: with it on, cmd fails to resolve
rem      labels after shift inside parenthesised blocks.
rem ============================================================

set "SCRIPTS=%~dp0"
pushd "%SCRIPTS%.." >nul 2>&1
set "ROOT=%CD%"
popd >nul 2>&1

set "PORT=8899"
set "RESTART=0"

rem ---- arguments: scan once, no goto loop ----
for %%A in (%*) do (
    if /i "%%~A"=="--restart" set "RESTART=1"
)
if /i "%~1"=="--port" set "PORT=%~2"
if /i "%~2"=="--port" set "PORT=%~3"
if "%PORT%"=="" (
    echo [ERROR] --port needs a value, e.g.  scripts\start.bat --port 9000
    exit /b 1
)

rem ---- restart: stop first, then wait for the port to really free ----
if "%RESTART%"=="1" (
    call "%SCRIPTS%stop.bat" --quiet
    call :waitport 1
)

rem ---- locate python: project .venv first, then studio's, then PATH ----
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%ROOT%\..\studio\.venv\Scripts\python.exe"
if not exist "%PY%" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python not found. Run scripts\setup-env.bat first.
        exit /b 1
    )
    set "PY=python"
)

rem ---- single instance: is the port held by OUR server? ----
set "BUSY="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:%PORT% .*LISTENING"') do set "BUSY=%%p"

if not "%BUSY%"=="" (
    set "OURS="
    for /f "delims=" %%c in ('powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId=%BUSY%' -ErrorAction SilentlyContinue).CommandLine" 2^>nul ^| findstr /i "server.py"') do set "OURS=1"
    if defined OURS (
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
exit /b 0

rem ---- :waitport N  poll until the port is free, max 10 tries ----
:waitport
set "TRY=%~1"
ping -n 2 127.0.0.1 >nul 2>&1
set "STILL="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:%PORT% .*LISTENING"') do set "STILL=%%p"
if not defined STILL exit /b 0
if %TRY% GEQ 10 exit /b 1
set /a NEXT=TRY+1
call :waitport %NEXT%
exit /b 0
