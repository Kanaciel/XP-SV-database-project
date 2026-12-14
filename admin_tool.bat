@echo off
rem Opens the admin tool (rename data, manage scan targets).
rem Change FOLDER to scanner_stable once you copy admin_tool.py and data_edit.py there.
set FOLDER=scanner_testing
cd /d "%~dp0"
if not exist ".venv\Scripts\activate.bat" (
    echo No .venv found in %CD%
    pause
    exit /b 1
)
call ".venv\Scripts\activate.bat"
cd "%FOLDER%"
python admin_tool.py %*
if errorlevel 1 pause
