@echo off
setlocal

REM Check for virtualenv Python or system Python
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
) else (
    set "PYTHON_EXE=python"
)

echo ========================================================
echo ForeignCards Database Backup Operation
echo ========================================================

"%PYTHON_EXE%" "%~dp0src\db\backup_db.py" %*
set "EXIT_CODE=%ERRORLEVEL%"

if %EXIT_CODE% neq 0 (
    echo.
    echo [ERROR] Backup operation failed with exit code %EXIT_CODE%.
) else (
    echo.
    echo [SUCCESS] Backup operation finished.
)

exit /b %EXIT_CODE%
