@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0viewer.py"
) else (
    where pyw >nul 2>nul
    if errorlevel 1 (
        echo Python was not found. Please install Python with Tkinter.
        pause
    ) else (
        start "" pyw -3 "%~dp0viewer.py"
    )
)
