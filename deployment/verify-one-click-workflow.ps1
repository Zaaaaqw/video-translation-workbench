[CmdletBinding()]
param(
    [switch]$DryRun,
    [int]$SimulatedOriginListeners = -1,
    [int]$SimulatedEnabledOriginTasks = -1,
    [int]$SimulatedTunnelConnectors = -1,
    [switch]$SkipTests
)

$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$DeployDir = Join-Path $Root 'deployment\cloudflare'

function Stop-Verification([string]$Code, [string]$Message) {
    Write-Host "$Code $Message" -ForegroundColor Red
    exit 1
}

function Test-Counts([int]$OriginListeners, [int]$EnabledOriginTasks, [int]$TunnelConnectors) {
    if ($OriginListeners -gt 1) { Stop-Verification 'DUPLICATE_ORIGIN' "listeners=$OriginListeners" }
    if ($EnabledOriginTasks -gt 1) { Stop-Verification 'DUPLICATE_ORIGIN_TASK' "tasks=$EnabledOriginTasks" }
    if ($TunnelConnectors -gt 1) { Stop-Verification 'DUPLICATE_TUNNEL' "connectors=$TunnelConnectors" }
    if ($OriginListeners -ne 1) { Stop-Verification 'ORIGIN_COUNT_INVALID' "listeners=$OriginListeners" }
    if ($EnabledOriginTasks -ne 1) { Stop-Verification 'ORIGIN_TASK_COUNT_INVALID' "tasks=$EnabledOriginTasks" }
    if ($TunnelConnectors -ne 1) { Stop-Verification 'TUNNEL_COUNT_INVALID' "connectors=$TunnelConnectors" }
}

if ($DryRun) {
    Test-Counts $SimulatedOriginListeners $SimulatedEnabledOriginTasks $SimulatedTunnelConnectors
    Write-Host 'SINGLE_INSTANCE=OK'
    exit 0
}

$listeners = @(
    Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue |
        Sort-Object OwningProcess -Unique
)
$originTasks = @(
    Get-ScheduledTask -ErrorAction SilentlyContinue |
        Where-Object {
            $_.State -ne 'Disabled' -and
            ($_.Actions | Where-Object { $_.Arguments -like '*run-workbench-origin.ps1*' })
        }
)
$config = Join-Path $DeployDir 'config.yml'
$escapedConfig = [Regex]::Escape($config)
$connectors = @(
    Get-CimInstance Win32_Process -Filter "Name='cloudflared.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match $escapedConfig }
)
Test-Counts $listeners.Count $originTasks.Count $connectors.Count
Write-Host 'SINGLE_INSTANCE=OK' -ForegroundColor Green

$health = Invoke-RestMethod 'http://127.0.0.1:8765/healthz' -TimeoutSec 10
if ($health.status -ne 'ok') { Stop-Verification 'HEALTH_FAILED' 'local health response was not ok' }
Write-Host 'LOCAL_HEALTH=OK' -ForegroundColor Green

$passwordFile = Join-Path $DeployDir 'studio_admin_password.txt'
if (-not (Test-Path -LiteralPath $passwordFile)) { Stop-Verification 'PASSWORD_MISSING' $passwordFile }
$password = (Get-Content -LiteralPath $passwordFile -Raw).Trim()
$basic = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("admin:$password"))
$studio = Invoke-WebRequest 'http://127.0.0.1:8765/studio' -Headers @{ Authorization = "Basic $basic" } -UseBasicParsing -TimeoutSec 15
if ($studio.StatusCode -ne 200 -or $studio.Content -notlike '*id="startWorkflow"*') {
    Stop-Verification 'STUDIO_FAILED' 'authenticated studio contract not found'
}
Write-Host 'AUTHENTICATED_STUDIO=OK' -ForegroundColor Green

$python = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { Stop-Verification 'PYTHON_MISSING' $python }
$temporaryDb = Join-Path $env:TEMP ("video-workflow-check-{0}.sqlite3" -f ([guid]::NewGuid().ToString('N')))
$jobFile = "$temporaryDb.job"
try {
    $env:WORKFLOW_CHECK_DB = $temporaryDb
    $env:WORKFLOW_CHECK_JOB = $jobFile
    & $python -B -c "import os; from pathlib import Path; from douyin_translate_app.job_store import WorkflowJobStore; s=WorkflowJobStore(Path(os.environ['WORKFLOW_CHECK_DB'])); j=s.create('fixture','smart'); Path(os.environ['WORKFLOW_CHECK_JOB']).write_text(j['job_id'],encoding='utf-8')"
    if ($LASTEXITCODE -ne 0) { Stop-Verification 'PERSISTENCE_CREATE_FAILED' 'first process failed' }
    & $python -B -c "import os; from pathlib import Path; from douyin_translate_app.job_store import WorkflowJobStore; s=WorkflowJobStore(Path(os.environ['WORKFLOW_CHECK_DB'])); i=Path(os.environ['WORKFLOW_CHECK_JOB']).read_text(encoding='utf-8'); assert s.get(i)['mode']=='smart'"
    if ($LASTEXITCODE -ne 0) { Stop-Verification 'PERSISTENCE_REOPEN_FAILED' 'second process failed' }
    Write-Host 'WORKFLOW_PERSISTENCE=OK' -ForegroundColor Green
}
finally {
    Remove-Item -LiteralPath $temporaryDb, "$temporaryDb-wal", "$temporaryDb-shm", $jobFile -Force -ErrorAction SilentlyContinue
    Remove-Item Env:WORKFLOW_CHECK_DB, Env:WORKFLOW_CHECK_JOB -ErrorAction SilentlyContinue
}

if (-not $SkipTests) {
    Push-Location $Root
    try {
        & node --check 'douyin_translate_app\static\studio.js'
        if ($LASTEXITCODE -ne 0) { Stop-Verification 'JAVASCRIPT_FAILED' 'node --check failed' }
        $env:PYTHONDONTWRITEBYTECODE = '1'
        & $python -B -m unittest discover -s 'douyin_translate_app\tests' -v
        if ($LASTEXITCODE -ne 0) { Stop-Verification 'TESTS_FAILED' 'Python regression failed' }
    }
    finally { Pop-Location }
}
Write-Host 'ONE_CLICK_WORKFLOW=VERIFIED' -ForegroundColor Green
