$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
if (-not (Test-Path -LiteralPath 'local_testing/.venv/Scripts/python.exe')) {
    throw 'Run local_testing/setup.ps1 first.'
}
Write-Output 'Perennial local testing: http://127.0.0.1:8768 (Ctrl+C to stop)'
& local_testing/.venv/Scripts/python.exe -m local_testing serve
