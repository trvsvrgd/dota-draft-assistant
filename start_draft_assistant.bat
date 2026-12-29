@echo off
setlocal
title Dota 2 Live Draft Assistant (Legend - Turbo)

REM Always run from the project root directory
cd /d "%~dp0"

REM Ensure UTF-8 encoding for console output
set PYTHONUTF8=1
chcp 65001 >nul 2>&1

REM Detect virtual environment Python if present, otherwise use system Python
set "PYTHON_EXE=python"
if exist ".venv\Scripts\python.exe" (
    set "PYTHON_EXE=.venv\Scripts\python.exe"
) else if exist "venv\Scripts\python.exe" (
    set "PYTHON_EXE=venv\Scripts\python.exe"
)

echo ============================================================================
echo   DOTA 2 LIVE DRAFT ASSISTANT  ^|  TURBO  ^|  LEGEND TIER
echo ============================================================================
echo [1/2] Running startup update verification...
"%PYTHON_EXE%" main.py --check-only
if errorlevel 1 (
    echo.
    echo [ERROR] Startup check failed. Please verify Python and dependencies:
    echo         "%PYTHON_EXE%" -m pip install -r requirements.txt
    pause
    exit /b 1
)

echo.
echo [2/2] Launching Borderless Draft Assistant Overlay...
"%PYTHON_EXE%" main.py %*
if errorlevel 1 (
    echo.
    echo [ERROR] Application exited with an error.
    pause
    exit /b 1
)

endlocal
