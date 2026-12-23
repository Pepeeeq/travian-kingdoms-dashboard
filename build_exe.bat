@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    py -3.11 -m venv ".venv" 2>nul || py -3 -m venv ".venv" 2>nul || python -m venv ".venv"
    if errorlevel 1 goto error
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt -r requirements-desktop.txt
if errorlevel 1 goto error
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed --name TravianDashboard --icon "%~dp0assets\app.ico" --add-data "%~dp0static;static" --hidden-import server --hidden-import optimizer --hidden-import transport --hidden-import night_plan --hidden-import webview.platforms.winforms --hidden-import webview.platforms.edgechromium --exclude-module playwright --exclude-module tkinter --distpath "%~dp0dist" --workpath "%~dp0build\pyinstaller" --specpath "%~dp0build" "%~dp0desktop.py"
if errorlevel 1 goto error
copy /Y "dist\TravianDashboard.exe" "TravianDashboard.exe" >nul
echo Hotovo: TravianDashboard.exe
exit /b 0
:error
echo CHYBA: EXE se nepodarilo sestavit.
exit /b 1
