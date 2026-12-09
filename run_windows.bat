@echo off
setlocal

cd /d "%~dp0"

echo =========================================
echo   Orb - Agentic
echo =========================================
echo.

if exist ".venv\Scripts\python.exe" goto validate_venv

python -c "import sys; raise SystemExit(sys.version_info < (3, 11))"
if errorlevel 1 goto unsupported_python

echo Creating virtual environment...
python -m venv .venv
if errorlevel 1 goto venv_creation_failed
goto venv_ready

:validate_venv
".venv\Scripts\python.exe" -c "import sys; raise SystemExit(sys.version_info < (3, 11))"
if errorlevel 1 goto stale_venv

:venv_ready

call .venv\Scripts\activate.bat
set "PIP_DISABLE_PIP_VERSION_CHECK=1"
REM Skip the index when the successfully installed requirements are unchanged.
fc /b requirements.txt .venv\runtime-requirements.txt >nul 2>&1
if errorlevel 1 goto install_deps
REM --stamp re-probes imports only after site-packages changed, so a warm start skips them.
python scripts\check_runtime.py --stamp .venv\runtime-requirements.txt
if errorlevel 1 goto install_deps
goto deps_ready

:install_deps
echo Installing dependencies...
REM An offline launch requires usable mandatory dependencies, without loading
REM the application, database or optional models.
pip install -q -r requirements.txt
if errorlevel 1 goto pip_degraded
copy /y requirements.txt .venv\runtime-requirements.txt >nul
goto deps_ready

:pip_degraded
python scripts\check_runtime.py
if errorlevel 1 goto pip_failed
echo Warning: could not install dependencies (offline?).
echo Starting with the versions already in .venv.

:deps_ready

if not exist "backend\data" mkdir backend\data

REM ORB_HOST narrows the listen address -- see the note in run_unix.sh.
if not defined ORB_HOST set "ORB_HOST=0.0.0.0"
set "URL_HOST=%ORB_HOST%"
if not "%URL_HOST%"=="%URL_HOST::=%" set "URL_HOST=[%URL_HOST%]"
if "%ORB_HOST%"=="0.0.0.0" set "URL_HOST=localhost"
if "%ORB_HOST%"=="::" set "URL_HOST=localhost"
set "URL=http://%URL_HOST%:8899"

echo.
echo Press Ctrl+C to stop
echo.

start "" /b python scripts\wait_for_server.py %URL%

REM Reload watches backend/ only; the default is the whole repo, .venv and
REM node_modules included. The frontend is static and needs no restart.
uvicorn backend.main:app --host %ORB_HOST% --port 8899 --no-server-header --reload --reload-dir backend
if errorlevel 1 goto uvicorn_failed
exit /b 0

:unsupported_python
echo.
echo [ERROR] Python 3.11 or newer is required.
goto end_error

:stale_venv
echo.
echo [ERROR] .venv uses Python older than 3.11 or is invalid.
echo Remove .venv and rerun this script with Python 3.11 or newer installed.
goto end_error

:venv_creation_failed
echo.
echo [ERROR] Failed to create virtual environment.
goto end_error

:pip_failed
echo.
echo [ERROR] Failed to install dependencies from requirements.txt.
goto end_error

:uvicorn_failed
echo.
echo [ERROR] Server terminated unexpectedly.
goto end_error

:end_error
echo.
echo Press any key to close this window...
pause >nul
exit /b 1
