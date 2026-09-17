@echo off
setlocal
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PROJECT_ROOT=%~dp0"
set "WORKBENCH_PYTHON=%PROJECT_ROOT%.venv\Scripts\python.exe"
set "ADMIN_PASSWORD_FILE=%PROJECT_ROOT%deployment\cloudflare\studio_admin_password.txt"
set "STUDIO_ADMIN_USER=admin"

if not exist "%WORKBENCH_PYTHON%" (
  echo Workbench Python environment is missing.
  echo Create .venv and install requirements.txt first.
  pause
  exit /b 1
)

if not exist "%PROJECT_ROOT%douyin_translate_app\app.py" (
  echo Workbench application files are incomplete.
  pause
  exit /b 1
)

if not exist "%ADMIN_PASSWORD_FILE%" (
  powershell -NoProfile -Command "$p='%ADMIN_PASSWORD_FILE%'; $d=Split-Path -Parent $p; New-Item -ItemType Directory -Force -Path $d | Out-Null; $a='abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789-_'; $v=-join (1..28 | ForEach-Object {$a[(Get-Random -Maximum $a.Length)]}); Set-Content -LiteralPath $p -Value $v -Encoding ascii -NoNewline"
)
set /p STUDIO_ADMIN_PASSWORD=<"%ADMIN_PASSWORD_FILE%"

if /i "%~1"=="--check" (
  "%WORKBENCH_PYTHON%" -B -c "import fastapi, uvicorn, edge_tts, faster_whisper; from douyin_translate_app.app import app; print('STARTUP_CHECK=SUCCESS VERSION=' + app.version)"
  if errorlevel 1 exit /b 1
  exit /b 0
)

cd /d "%PROJECT_ROOT%"
powershell -NoProfile -Command "$listeners=@(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue); if($listeners.Count -eq 0){exit 1}; try{$r=Invoke-WebRequest 'http://127.0.0.1:8765/healthz' -UseBasicParsing -TimeoutSec 3;if($r.StatusCode -eq 200){exit 0}}catch{}; $owners=($listeners.OwningProcess|Sort-Object -Unique)-join ','; Write-Host ('Port 8765 is occupied by an unhealthy process. PID=' + $owners); exit 2"
if errorlevel 2 (
  echo Workbench did not start because port 8765 already has an unhealthy listener.
  echo Close the process shown above, then run this file again.
  pause
  exit /b 2
)
if not errorlevel 1 (
  echo Workbench is already running. Opening the browser...
  echo Username: admin
  echo Password: %STUDIO_ADMIN_PASSWORD%
  start "" "http://127.0.0.1:8765/studio"
  exit /b 0
)

echo ====================================================
echo  Video Translation Workbench v1.9.3
echo  URL: http://127.0.0.1:8765/studio
echo  Username: admin
echo  Password: %STUDIO_ADMIN_PASSWORD%
echo  Closing this window stops the local workbench.
echo ====================================================
echo.

start "" powershell -NoProfile -WindowStyle Hidden -Command "for($i=0;$i -lt 30;$i++){try{$r=Invoke-WebRequest 'http://127.0.0.1:8765/healthz' -UseBasicParsing -TimeoutSec 2;if($r.StatusCode -eq 200){Start-Process 'http://127.0.0.1:8765/studio';break}}catch{};Start-Sleep -Seconds 1}"
"%WORKBENCH_PYTHON%" -B -m uvicorn douyin_translate_app.app:app --host 127.0.0.1 --port 8765

echo.
echo Workbench process has stopped.
pause
endlocal
