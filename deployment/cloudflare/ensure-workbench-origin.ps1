$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'origin-watchdog.ps1')
exit $LASTEXITCODE
