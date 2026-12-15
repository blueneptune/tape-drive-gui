@echo off
REM Launch Tape Drive Manager elevated (needed for SCSI health/cartridge info).
cd /d "%~dp0"
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
REM Keep the environment in step with pyproject.toml / uv.lock.
where uv >nul 2>&1 && uv sync --quiet
if not exist ".venv\Scripts\pythonw.exe" (
    echo No .venv found. Install uv and run "uv sync" in this folder first.
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -m tapegui %*
