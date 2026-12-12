@echo off
REM Launch Tape Drive Manager elevated (needed for SCSI health/cartridge info).
cd /d "%~dp0"
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
start "" ".venv\Scripts\pythonw.exe" -m tapegui %*
