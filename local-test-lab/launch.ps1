param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest
)

$ErrorActionPreference = "Stop"
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    $python = Get-Command py -ErrorAction SilentlyContinue
}
if (-not $python) {
    Write-Error "Python 3.12+ was not found on PATH."
    exit 1
}

$launcher = Join-Path $PSScriptRoot "launch.py"
& $python.Source $launcher @Rest
exit $LASTEXITCODE
