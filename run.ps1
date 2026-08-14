$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$dependencyPath = Join-Path $projectRoot '.deps'
if (Test-Path $dependencyPath) {
    $env:PYTHONPATH = $dependencyPath
}

if ($args.Count -eq 0) {
    Write-Host 'Usage: .\run.ps1 <script.py> [arguments]'
    exit 2
}

& python @args
exit $LASTEXITCODE
