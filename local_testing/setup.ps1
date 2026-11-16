$ErrorActionPreference = 'Stop'
$sdkRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $sdkRoot
$uvCommand = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvCommand) {
    $knownUv = Join-Path $env:LOCALAPPDATA 'hermes\bin\uv.exe'
    if (Test-Path -LiteralPath $knownUv) { $uvCommand = Get-Item -LiteralPath $knownUv }
}
if (-not $uvCommand) { throw 'Install uv or add it to PATH, then rerun local_testing/setup.ps1.' }
$uvPath = if ($uvCommand.Source) { $uvCommand.Source } else { $uvCommand.FullName }
function Invoke-CheckedUv {
    param([string[]]$UvArguments)
    # uv writes progress to stderr even on success. Windows PowerShell 5 can turn
    # redirected stderr into terminating NativeCommandError records under Stop.
    $savedPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $uvPath @UvArguments 2>&1 | ForEach-Object { $_.ToString() }
        $uvExitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $savedPreference
    }
    if ($uvExitCode -ne 0) { throw "uv failed with exit code $uvExitCode" }
}
if (-not (Test-Path -LiteralPath 'local_testing/.venv/Scripts/python.exe')) {
    Invoke-CheckedUv @('venv', 'local_testing/.venv', '--python', '3.13')
}
Invoke-CheckedUv @('pip', 'install', '--python', 'local_testing/.venv/Scripts/python.exe', '--no-sources',
    '-e', '.', '-e', '../continuum-observer', '-e', '../continuum-authorization',
    '../continuum-observer/vendor/continuum_authorization_contracts-1.2.0-py3-none-any.whl',
    '-r', 'local_testing/requirements.txt')
Invoke-CheckedUv @('pip', 'check', '--python', 'local_testing/.venv/Scripts/python.exe')
Write-Output 'Ready. Start with .\local_testing\start.ps1'
