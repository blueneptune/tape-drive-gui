@echo off
REM Create "Tape Drive Manager" shortcuts (Desktop + Start menu) with the app icon.
cd /d "%~dp0"
uv sync --quiet || (echo uv not found or sync failed. & pause & exit /b 1)
uv run --quiet tapegui --install-shortcuts
pause
