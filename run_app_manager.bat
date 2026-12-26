@echo off
setlocal
title Emulator App Manager
cd /d "%~dp0"

where python >nul 2>&1
if %errorlevel%==0 (
    python "emulator_app_manager.py" %*
    goto :done
)

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 "emulator_app_manager.py" %*
    goto :done
)

echo [ERROR] Python not found in PATH. Please install Python 3.
pause
exit /b 1

:done
if not %errorlevel%==0 (
    echo.
    echo [!] Process exited with code %errorlevel%.
    pause
)
endlocal
