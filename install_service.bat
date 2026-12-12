@echo off
setlocal EnableExtensions

rem ============================================================
rem  Register Finance Web as a Windows background service
rem  (auto-start on boot, auto-restart on crash).
rem  Requires NSSM (https://nssm.cc): put nssm.exe next to this
rem  script, in a tools\ subfolder, or anywhere on the system PATH.
rem  Usage: right-click and choose "Run as administrator".
rem  Optional environment variables:
rem    SERVICE_NAME  (default: FinanceWeb)
rem    PYTHON_EXE    (default: the first python found on PATH)
rem ============================================================

set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
if not defined SERVICE_NAME set "SERVICE_NAME=FinanceWeb"

net session >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Administrator privileges are required. Right-click this script and choose "Run as administrator".
    pause
    exit /b 1
)

set "NSSM_EXE="
if exist "%APP_DIR%\nssm.exe" set "NSSM_EXE=%APP_DIR%\nssm.exe"
if not defined NSSM_EXE if exist "%APP_DIR%\tools\nssm.exe" set "NSSM_EXE=%APP_DIR%\tools\nssm.exe"
if not defined NSSM_EXE (
    for /f "delims=" %%i in ('where nssm 2^>nul') do if not defined NSSM_EXE set "NSSM_EXE=%%i"
)
if not defined NSSM_EXE (
    echo [ERROR] nssm.exe not found. Download it from https://nssm.cc and place it in "%APP_DIR%" or "%APP_DIR%\tools", then retry.
    pause
    exit /b 1
)

if not defined PYTHON_EXE (
    for /f "delims=" %%i in ('where python 2^>nul') do if not defined PYTHON_EXE set "PYTHON_EXE=%%i"
)
if not defined PYTHON_EXE (
    echo [ERROR] python not found. Install Python 3.10+ and add it to PATH, or set the PYTHON_EXE environment variable.
    pause
    exit /b 1
)

echo Installing dependencies...
"%PYTHON_EXE%" -m pip install -r "%APP_DIR%\requirements.txt"
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies.
    pause
    exit /b 1
)

"%NSSM_EXE%" status "%SERVICE_NAME%" >nul 2>&1
if not errorlevel 1 (
    echo [INFO] Service %SERVICE_NAME% already exists. Run uninstall_service.bat first, then install again.
    pause
    exit /b 1
)

if not exist "%APP_DIR%\logs" mkdir "%APP_DIR%\logs"

"%NSSM_EXE%" install "%SERVICE_NAME%" "%PYTHON_EXE%" "%APP_DIR%\app.py"
"%NSSM_EXE%" set "%SERVICE_NAME%" AppDirectory "%APP_DIR%"
"%NSSM_EXE%" set "%SERVICE_NAME%" DisplayName "Finance Web"
"%NSSM_EXE%" set "%SERVICE_NAME%" Description "Finance reconciliation system (waitress, listens on 127.0.0.1:5000 by default)"
"%NSSM_EXE%" set "%SERVICE_NAME%" Start SERVICE_AUTO_START
"%NSSM_EXE%" set "%SERVICE_NAME%" AppExit Default Restart
"%NSSM_EXE%" set "%SERVICE_NAME%" AppRestartDelay 5000
"%NSSM_EXE%" set "%SERVICE_NAME%" AppEnvironmentExtra PYTHONUTF8=1 PYTHONUNBUFFERED=1
"%NSSM_EXE%" set "%SERVICE_NAME%" AppStdout "%APP_DIR%\logs\service_stdout.log"
"%NSSM_EXE%" set "%SERVICE_NAME%" AppStderr "%APP_DIR%\logs\service_stderr.log"
"%NSSM_EXE%" set "%SERVICE_NAME%" AppRotateFiles 1
"%NSSM_EXE%" set "%SERVICE_NAME%" AppRotateBytes 10485760

"%NSSM_EXE%" start "%SERVICE_NAME%"
if errorlevel 1 (
    echo [ERROR] Service was registered but failed to start. See "%APP_DIR%\logs\service_stderr.log".
    pause
    exit /b 1
)

echo.
echo [DONE] Service %SERVICE_NAME% is installed and running. It will start automatically on boot.
echo        URL: http://127.0.0.1:5000
echo        For LAN access, put an Nginx reverse proxy in front, or set HOST in the service environment.
pause
endlocal
