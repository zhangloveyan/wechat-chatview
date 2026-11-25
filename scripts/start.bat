@echo off
setlocal
rem ============================================================
rem  chatview launcher -- ONE entry point for both the user and the agent.
rem
rem    start.bat              start (foreground; Ctrl+C or stop.bat to end)
rem    start.bat --port 9000  use another port
rem
rem  What it does: runs scripts\supervisor.py in the foreground. The supervisor
rem  owns the server process and exposes restart/stop through signal files
rem  (runtime\control\), so restarting never spawns extra background tasks.
rem
rem  Constraints learned the hard way:
rem   1) Pure ASCII only. Chinese comments garble when the console codepage
rem      differs, and a bad byte shifts cmd's parser.
rem   2) CRLF line endings. Windows cmd mis-parses .bat saved as LF.
rem   3) No delayedexpansion. With it on, cmd fails to resolve labels after
rem      shift inside parenthesised blocks.
rem ============================================================

set "SCRIPTS=%~dp0"
pushd "%SCRIPTS%.." >nul 2>&1
set "ROOT=%CD%"
popd >nul 2>&1

set "PORT=8899"
if /i "%~1"=="--port" set "PORT=%~2"
if /i "%~2"=="--port" set "PORT=%~3"
if "%PORT%"=="" (
    echo [ERROR] --port needs a value, e.g.  scripts\start.bat --port 9000
    exit /b 1
)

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

if not exist "%ROOT%\runtime\logs" mkdir "%ROOT%\runtime\logs" >nul 2>&1
if not exist "%ROOT%\runtime\control" mkdir "%ROOT%\runtime\control" >nul 2>&1

echo ============================================================
echo  chatview   %ROOT%
echo  Python     %PY%
echo  Port       %PORT%
echo  Stop       scripts\stop.bat
echo  Restart    scripts\restart.bat
echo ============================================================
echo.

cd /d "%ROOT%\backend"
"%PY%" -B -u "%ROOT%\scripts\supervisor.py" --port %PORT%
