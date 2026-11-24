@echo off
setlocal
chcp 65001 >nul 2>&1

rem ============================================================
rem  一次性环境准备：建 .venv 并装依赖
rem  已存在则跳过创建，只补装缺的包
rem ============================================================

set "ROOT=%~dp0.."
pushd "%ROOT%" >nul 2>&1
set "ROOT=%CD%"
popd >nul 2>&1

echo ============================================================
echo  准备 chatview 运行环境
echo  目录  %ROOT%
echo ============================================================
echo.

rem ---- 找一个可用的 Python 来创建 venv ----
set "BASEPY="
if exist "%ROOT%\..\studio\.venv\Scripts\python.exe" set "BASEPY=%ROOT%\..\studio\.venv\Scripts\python.exe"
if not defined BASEPY (
    where python >nul 2>&1 && set "BASEPY=python"
)
if not defined BASEPY (
    echo [错误] 系统里找不到 Python，请先安装 Python 3.10+
    exit /b 1
)

if exist "%ROOT%\.venv\Scripts\python.exe" (
    echo [跳过] .venv 已存在
) else (
    echo [1/2] 创建 .venv ...
    "%BASEPY%" -m venv "%ROOT%\.venv"
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败
        exit /b 1
    )
)

echo [2/2] 安装依赖 ...
"%ROOT%\.venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check ^
    "fastapi==0.165.0" "uvicorn==0.54.0" "pycryptodome==4.6.0" "zstandard==0.25.0"
if errorlevel 1 (
    echo [错误] 依赖安装失败，检查网络后重试
    exit /b 1
)

echo.
echo 完成。校验：
"%ROOT%\.venv\Scripts\python.exe" -c "import fastapi, uvicorn, zstandard; from Crypto.Cipher import AES; print('  fastapi', fastapi.__version__); print('  uvicorn', uvicorn.__version__); print('  zstandard', zstandard.__version__); print('  pycryptodome OK')"

echo.
echo 下一步：scripts\start.bat
