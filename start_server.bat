@echo off
title Personal Status Service

cd /d "D:\myserver\sleepy"
if not exist "local.env.bat" (
    echo [ERROR] Missing local.env.bat
    echo Copy local.env.bat.example to local.env.bat and fill in your private values.
    pause
    exit /b 1
)
call "local.env.bat"

if not defined SLEEPY_PYTHON (
    echo [ERROR] SLEEPY_PYTHON is not configured in local.env.bat
    pause
    exit /b 1
)
if not defined SLEEPY_SERVER_URL (
    echo [ERROR] SLEEPY_SERVER_URL is not configured in local.env.bat
    pause
    exit /b 1
)
if not defined SLEEPY_STATUS_SECRET (
    echo [ERROR] SLEEPY_STATUS_SECRET is not configured in local.env.bat
    pause
    exit /b 1
)
echo Current dir: %cd%
echo Python: %SLEEPY_PYTHON%
echo.

:: Statistics never block foreground status. Credentials stay in the environment.
if defined SLEEPY_ADMIN_SECRET (
    echo [%time%] Starting agent stats in the background...
    start "" /b /belownormal "%SLEEPY_PYTHON%" upload_agent_stats.py
    if errorlevel 1 echo [WARN] Could not start agent activity upload.
) else (
    echo [WARN] SLEEPY_ADMIN_SECRET not configured. Skipping agent stats.
)
echo [%time%] Starting device status reporter...
echo Press Ctrl+C to stop, or close this window
echo.
"%SLEEPY_PYTHON%" report_app.py

:: If report_app.py exits unexpectedly, pause
echo.
echo ========================================
echo [%time%] Script exited unexpectedly!
pause
