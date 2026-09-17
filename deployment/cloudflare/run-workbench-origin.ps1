$ErrorActionPreference = 'Stop'

$DeployDir = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $DeployDir '..\..')).Path
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$PasswordFile = Join-Path $DeployDir 'studio_admin_password.txt'
$SupervisorLog = Join-Path $DeployDir 'origin-supervisor.log'
$AppLog = Join-Path $DeployDir 'app-service.log'
$AppErrorLog = Join-Path $DeployDir 'app-service.log.err'
$ExpectedCommand = 'douyin_translate_app.app:app'

function Write-SupervisorLog([string]$Message) {
    Add-Content -LiteralPath $SupervisorLog -Encoding utf8 -Value (
        '{0} {1}' -f (Get-Date -Format o), $Message
    )
}

function Test-OriginHealth {
    try {
        $response = Invoke-RestMethod 'http://127.0.0.1:8765/healthz' -TimeoutSec 4
        return $response.status -eq 'ok'
    }
    catch { return $false }
}

New-Item -ItemType Directory -Force -Path $DeployDir | Out-Null
if (-not (Test-Path -LiteralPath $Python)) { throw "Python runtime missing: $Python" }
if (-not (Test-Path -LiteralPath $PasswordFile)) { throw "Studio password file missing: $PasswordFile" }

$mutex = [Threading.Mutex]::new($false, 'Local\VideoWorkbenchOrigin')
$ownsMutex = $false
try {
    $ownsMutex = $mutex.WaitOne(0)
    if (-not $ownsMutex) {
        if (Test-OriginHealth) {
            Write-SupervisorLog 'origin already healthy; duplicate runner exited'
            exit 0
        }
        throw 'Another origin supervisor is active but health check failed.'
    }

    $listeners = @(
        Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue |
            Sort-Object OwningProcess -Unique
    )
    if ($listeners.Count -gt 0) {
        $processes = @(
            foreach ($listener in $listeners) {
                Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)" -ErrorAction SilentlyContinue
            }
        )
        $expected = @($processes | Where-Object { $_.CommandLine -like "*$ExpectedCommand*" })
        if ($listeners.Count -eq 1 -and $expected.Count -eq 1 -and (Test-OriginHealth)) {
            Write-SupervisorLog "healthy origin already owns port 8765 pid=$($listeners[0].OwningProcess)"
            exit 0
        }
        $owners = ($listeners.OwningProcess | Sort-Object -Unique) -join ','
        throw "Port 8765 is owned by an unexpected or unhealthy process. PID=$owners"
    }

    $env:STUDIO_ADMIN_USER = 'admin'
    $env:STUDIO_ADMIN_PASSWORD = (Get-Content -LiteralPath $PasswordFile -Raw).Trim()
    $env:PYTHONUNBUFFERED = '1'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    Write-SupervisorLog "starting one origin supervisor pid=$PID"

    Push-Location $Root
    try {
        $previousErrorAction = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        & $Python -B -m uvicorn douyin_translate_app.app:app --host 127.0.0.1 --port 8765 `
            1>> $AppLog 2>> $AppErrorLog
        $exitCode = $LASTEXITCODE
        $ErrorActionPreference = $previousErrorAction
    }
    finally { Pop-Location }
    Write-SupervisorLog "origin exited code=$exitCode"
    exit $exitCode
}
catch {
    Write-SupervisorLog "origin supervisor stopped: $($_.Exception.Message)"
    throw
}
finally {
    if ($ownsMutex) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
