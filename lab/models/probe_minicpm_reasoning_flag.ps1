# Tests llama.cpp's --reasoning-budget, which is the real cap on reasoning length
# (reasoning_effort is only a binary on/off for MiniCPM). Runs on a spare port so
# the server on 8080 is left untouched.
$ErrorActionPreference = 'Stop'
$out = Join-Path $env:TEMP 'minicpm_budget_flag.txt'
$lines = @()

$llama = 'C:\LocalAI\llama.cpp\llama-server.exe'
$model = 'C:\LocalAI\models\MiniCPM5-2B-GGUF\MiniCPM5-2B-Q4_K_M.gguf'
$hard = 'Compute 83746 * 29183 exactly. Work through the long multiplication step by step in full detail, then give the final number.'

function Test-Budget {
    param([int]$Budget, [int]$Port)

    $log = Join-Path $env:TEMP "minicpm_budget_$Budget.log"
    $args = @(
        '--model', $model, '--alias', 'budget-test', '--host', '127.0.0.1', '--port', "$Port",
        '--gpu-layers', '99', '--kv-offload', '--ctx-size', '32768', '--parallel', '1',
        '--flash-attn', 'on', '--cache-type-k', 'f16', '--cache-type-v', 'f16',
        '--jinja', '--min-p', '0.0', '--reasoning-budget', "$Budget", '--log-file', $log
    )
    $proc = Start-Process -FilePath $llama -ArgumentList $args -WindowStyle Hidden -PassThru
    $ready = $false
    foreach ($i in 1..90) {
        Start-Sleep -Seconds 2
        try {
            if ((Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 3).status -eq 'ok') { $ready = $true; break }
        } catch { }
    }
    if (-not $ready) {
        $script:lines += "  budget=$Budget : server did not become healthy"
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        return
    }

    try {
        $body = @{
            model            = 'budget-test'
            messages         = @(@{ role = 'user'; content = $hard })
            max_tokens       = 4096
            temperature      = 0.7
            top_p            = 0.95
            min_p            = 0.0
            stream           = $false
            reasoning_effort = 'high'
        } | ConvertTo-Json -Depth 8
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/chat/completions" -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 1800
        $m = $r.choices[0].message
        $rc = ([string]$m.reasoning_content).Length
        $ac = ([string]$m.content).Length
        Write-Host "  budget=$Budget -> reasoning=$rc answer=$ac tokens=$($r.usage.completion_tokens) finish=$($r.choices[0].finish_reason)"
        $script:lines += "  --reasoning-budget {0,-6} max_tokens=4096 -> reasoning_chars={1,-7} VISIBLE_ANSWER_CHARS={2,-6} completion_tokens={3,-6} finish={4}" -f `
            $Budget, $rc, $ac, $r.usage.completion_tokens, $r.choices[0].finish_reason
    } catch {
        $script:lines += "  budget=$Budget : request failed - $($_.Exception.Message)"
    }
    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
}

$lines += 'Effect of --reasoning-budget on the same hard prompt (32k ctx, 4096 max_tokens):'
Test-Budget -Budget -1   -Port 8099   # unrestricted, matches the current bat file
Test-Budget -Budget 512  -Port 8098
Test-Budget -Budget 1024 -Port 8097
Test-Budget -Budget 0    -Port 8096

$lines | Set-Content -Path $out -Encoding UTF8
Get-Content $out
