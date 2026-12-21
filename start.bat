@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
if errorlevel 1 goto directory_error

rem Pokud dashboard uz bezi, nepoustet druhy server na stejnem portu.
powershell.exe -NoProfile -Command "$listeners = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue; foreach ($listener in $listeners) { $process = Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -eq $listener.OwningProcess }; if ($process.CommandLine -match 'uvicorn' -and $process.CommandLine -match 'server:app') { exit 0 } }; exit 1"
if not errorlevel 1 (
    echo Dashboard uz bezi na http://127.0.0.1:8000 - oteviram prohlizec.
    start "" "http://127.0.0.1:8000"
    exit /b 0
)

if not exist ".venv\Scripts\python.exe" (
    echo Vytvarim virtualni prostredi .venv ...
    where py >nul 2>nul
    if errorlevel 1 (
        goto create_with_python
    ) else (
        py -3 -m venv ".venv"
        if errorlevel 1 goto create_with_python
        goto venv_created
    )
)
goto venv_created

:create_with_python
where python >nul 2>nul
if errorlevel 1 goto python_error
python -m venv ".venv"
if errorlevel 1 goto venv_error

:venv_created
if not exist ".venv\Scripts\python.exe" goto venv_error

echo Instaluji pozadovane balicky ...
".venv\Scripts\python.exe" -m pip install -r "requirements.txt"
if errorlevel 1 goto install_error

start "" /min powershell.exe -NoProfile -WindowStyle Hidden -Command "$ready=$false; for($i=0; $i -lt 30; $i++){try{$response=Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8000/api/state' -TimeoutSec 1; if($response.StatusCode -eq 200){$ready=$true; break}}catch{}; Start-Sleep -Milliseconds 500}; if($ready){Start-Process 'http://127.0.0.1:8000'}"
".venv\Scripts\python.exe" -m uvicorn server:app --host 127.0.0.1 --port 8000
if errorlevel 1 goto server_error
exit /b 0

:directory_error
echo CHYBA: Nelze prejit do adresare skriptu.
goto failure

:python_error
echo CHYBA: Python 3 nebyl nalezen. Nainstalujte Python 3 a zkuste to znovu.
goto failure

:venv_error
echo CHYBA: Virtualni prostredi se nepodarilo vytvorit.
goto failure

:install_error
echo CHYBA: Balicky se nepodarilo nainstalovat. Zkontrolujte pripojeni k internetu.
goto failure

:server_error
echo CHYBA: Server se nepodarilo spustit nebo byl ukoncen s chybou.
goto failure

:failure
pause
exit /b 1
