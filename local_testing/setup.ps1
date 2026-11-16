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
if (-not (Test-Path -LiteralPath 'local_testing/.venv/Scripts/python.exe')) {
    & $uvPath venv local_testing/.venv --python 3.13
    if ($LASTEXITCODE) { throw 'Virtual environment creation failed' }
}
& $uvPath pip install --python local_testing/.venv/Scripts/python.exe --no-sources `
    -e . -e ../continuum-observer -e ../continuum-authorization `
    ../continuum-observer/vendor/continuum_authorization_contracts-1.2.0-py3-none-any.whl `
    -r local_testing/requirements.txt
if ($LASTEXITCODE) { throw 'Local integration environment installation failed' }
& $uvPath pip check --python local_testing/.venv/Scripts/python.exe
if ($LASTEXITCODE) { throw 'Dependency verification failed' }
Write-Output 'Ready. Start with .\local_testing\start.ps1'
