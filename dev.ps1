<#
.SYNOPSIS
    Run the LocalMind backend and the Vite UI (hot reload) with one command.
.EXAMPLE
    .\dev.ps1
    .\dev.ps1 -Open
    .\dev.ps1 -Port 9000 -UiPort 5180
#>
param(
    [int]$Port = 8766,
    [int]$UiPort = 5174,
    [string]$Host_ = "127.0.0.1",
    [switch]$Open
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Definition
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $Python)) {
    Write-Host "No .venv found. Run .\setup.ps1 -SkipServer first." -ForegroundColor Yellow
    exit 1
}

$cliArgs = @("-m", "local_mind", "dev", "--host", $Host_, "--port", $Port, "--ui-port", $UiPort)
if ($Open) { $cliArgs += "--open" }

& $Python @cliArgs
exit $LASTEXITCODE
