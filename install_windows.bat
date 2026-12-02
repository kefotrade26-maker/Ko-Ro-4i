
@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title KoveerBridge - Install

echo ==========================================
echo KoveerBridge - Windows setup (Python 3.8)
echo ==========================================

where py >nul 2>nul
if errorlevel 1 (
    echo ERROR: Python Launcher not found.
    echo Install Python 3.8 and enable the launcher.
    goto failed
)

py -3.8 -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3,8) else 1)"
if errorlevel 1 (
    echo ERROR: Python 3.8 was not found.
    goto failed
)

if not exist "%~dp0requirements-windows-py38.txt" (
    echo ERROR: requirements-windows-py38.txt is missing.
    goto failed
)

py -3.8 -m pip install --upgrade "pip<25.0"
if errorlevel 1 goto failed

py -3.8 -m pip install -r "%~dp0requirements-windows-py38.txt"
if errorlevel 1 goto failed

py -3.8 -c "import websockets,msgpack,flask,psutil,certifi"
if errorlevel 1 goto failed

echo.
echo Dependencies installed successfully.
pause
exit /b 0

:failed
echo.
echo ERROR: Installation failed. Review the messages above.
pause
exit /b 1

