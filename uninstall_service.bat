@echo off
setlocal EnableExtensions

rem ============================================================
rem  Remove the Windows service registered by install_service.bat.
rem  Only the service itself is removed; nothing under data\,
rem  backups\ or uploads\ is deleted.
rem  Usage: right-click and choose "Run as administrator".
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
    echo [ERROR] nssm.exe not found.
    pause
    exit /b 1
)

"%NSSM_EXE%" status "%SERVICE_NAME%" >nul 2>&1
if errorlevel 1 (
    echo [INFO] Service %SERVICE_NAME% was not found. Nothing to uninstall.
    pause
    exit /b 0
)

"%NSSM_EXE%" stop "%SERVICE_NAME%" >nul 2>&1
"%NSSM_EXE%" remove "%SERVICE_NAME%" confirm
if errorlevel 1 (
    echo [ERROR] Uninstall failed. Check the service name and administrator privileges.
    pause
    exit /b 1
)

echo [DONE] Service %SERVICE_NAME% has been removed. Your business data was not touched.
pause
endlocal
