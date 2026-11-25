@echo off
setlocal

rem ============================================================
rem  One-time environment setup: create .venv and install deps.
rem  If .venv already exists, skip creation and just verify packages.
rem
rem  Keep this file pure ASCII with CRLF endings (see start.bat notes).
rem ============================================================

set "SCRIPTS=%~dp0"
pushd "%SCRIPTS%.." >nul 2>&1
set "ROOT=%CD%"
popd >nul 2>&1

echo ============================================================
echo  Preparing chatview runtime
echo  Dir  %ROOT%
echo ============================================================
echo.

rem ---- find a python interpreter to create the venv ----
set "BASEPY="
if exist "%ROOT%\..\studio\.venv\Scripts\python.exe" set "BASEPY=%ROOT%\..\studio\.venv\Scripts\python.exe"
if not defined BASEPY (
    where python >nul 2>&1 && set "BASEPY=python"
)
if not defined BASEPY (
    echo [ERROR] No Python found on this system. Install Python 3.10+ first.
    exit /b 1
)

if exist "%ROOT%\.venv\Scripts\python.exe" (
    echo [SKIP] .venv already exists
) else (
    echo [1/2] Creating .venv ...
    "%BASEPY%" -m venv "%ROOT%\.venv"
    if errorlevel 1 (
        echo [ERROR] Failed to create the virtual environment
        exit /b 1
    )
)

echo [2/2] Installing dependencies ...
"%ROOT%\.venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check ^
    "fastapi==0.165.0" "uvicorn==0.54.0" "pycryptodome==4.6.0" "zstandard==0.25.0"
if errorlevel 1 (
    echo [ERROR] Dependency install failed. Check the network and retry.
    exit /b 1
)

echo.
echo Done. Verifying:
"%ROOT%\.venv\Scripts\python.exe" -c "import fastapi, uvicorn, zstandard; from Crypto.Cipher import AES; print('  fastapi', fastapi.__version__); print('  uvicorn', uvicorn.__version__); print('  zstandard', zstandard.__version__); print('  pycryptodome OK')"

echo.
echo Next: scripts\start.bat
