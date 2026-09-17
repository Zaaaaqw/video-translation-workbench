$ErrorActionPreference = 'Stop'

$TaskName = 'VideoWorkbench-Origin'
$TunnelTaskName = 'VideoWorkbench-Tunnel'
$DeployDir = $PSScriptRoot
$WatchdogLog = Join-Path $DeployDir 'origin-watchdog.log'
$Config = Join-Path $DeployDir 'config.yml'

function Write-WatchdogLog([string]$Message) {
    Add-Content -LiteralPath $WatchdogLog -Encoding utf8 -Value (
        '{0} {1}' -f (Get-Date -Format o), $Message
    )
}

function Test-OriginHealth {
    try {
        $response = Invoke-RestMethod 'http://127.0.0.1:8765/healthz' -TimeoutSec 5
        return $response.status -eq 'ok'
    }
    catch { return $false }
}

$listeners = @(
    Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue |
        Sort-Object OwningProcess -Unique
)
if ($listeners.Count -gt 1) {
    Write-WatchdogLog "duplicate origin listeners detected count=$($listeners.Count); automatic restart skipped"
    throw "Duplicate origin listeners detected on port 8765."
}

if (-not (Test-OriginHealth)) {
    if ($listeners.Count -eq 1) {
        $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listeners[0].OwningProcess)" -ErrorAction SilentlyContinue
        if ($owner.CommandLine -notlike '*douyin_translate_app.app:app*') {
            Write-WatchdogLog "port 8765 belongs to another process pid=$($listeners[0].OwningProcess); restart skipped"
            throw 'Port 8765 belongs to another application.'
        }
    }

    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    if ($task.State -eq 'Running') {
        Stop-ScheduledTask -TaskName $TaskName
        for ($i = 0; $i -lt 10; $i++) {
            if (-not (Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue)) { break }
            Start-Sleep -Seconds 1
        }
    }
    Start-ScheduledTask -TaskName $TaskName
    Write-WatchdogLog 'origin task restarted once; waiting for health'
    $healthy = $false
    for ($i = 0; $i -lt 30; $i++) {
        if (Test-OriginHealth) { $healthy = $true; break }
        Start-Sleep -Seconds 1
    }
    if (-not $healthy) { throw 'Origin did not become healthy after one scheduled-task restart.' }
}

$escapedConfig = [Regex]::Escape($Config)
$connectors = @(
    Get-CimInstance Win32_Process -Filter "Name='cloudflared.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match $escapedConfig }
)
Write-WatchdogLog "Registered tunnel connector count=$($connectors.Count)"
if ($connectors.Count -gt 1) {
    throw 'Duplicate Cloudflare Tunnel connectors detected for this config.'
}
if ($connectors.Count -eq 0) {
    Start-ScheduledTask -TaskName $TunnelTaskName
    Write-WatchdogLog 'Cloudflare Tunnel task started once'
}
