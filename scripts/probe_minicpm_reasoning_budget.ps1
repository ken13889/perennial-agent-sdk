# Documents how MiniCPM5's reasoning length is actually bounded on llama.cpp.
#
# Finding: reasoning_effort does NOT control reasoning depth. MiniCPM's chat
# template exposes only a binary enable_thinking switch, so every value other
# than "none" behaves identically and "none" disables thinking. The sole real
# bound is the output token budget, i.e. min(max_tokens, n_ctx - prompt_tokens).
#
# Consequence: because the model does not self-limit, a budget that is too small
# is entirely consumed by thinking and the request returns an EMPTY answer with
# finish_reason=length. Keep the output budget generous when thinking is on.
param(
    [string]$Endpoint = 'http://127.0.0.1:8080',
    [string]$Model = 'minicpm5-2b-local'
)

$ErrorActionPreference = 'Stop'
$out = Join-Path $env:TEMP 'minicpm_reasoning_budget.txt'
$lines = @()

$hard = 'Compute 83746 * 29183 exactly. Work through the long multiplication step by step in full detail, then give the final number.'

function Send {
    param([string]$Prompt, [int]$MaxTokens, [string]$Effort = 'high')
    $body = @{
        model            = $Model
        messages         = @(@{ role = 'user'; content = $Prompt })
        max_tokens       = $MaxTokens
        temperature      = 0.7
        top_p            = 0.95
        min_p            = 0.0
        stream           = $false
        reasoning_effort = $Effort
    } | ConvertTo-Json -Depth 8
    return Invoke-RestMethod -Uri "$Endpoint/v1/chat/completions" -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 3600
}

function Row {
    param([string]$Label, [string]$Effort, [int]$MaxTokens)
    $r = Send -Prompt $hard -MaxTokens $MaxTokens -Effort $Effort
    $m = $r.choices[0].message
    $rc = ([string]$m.reasoning_content).Length
    $ac = ([string]$m.content).Length
    Write-Host "  $Label effort=$Effort budget=$MaxTokens -> reasoning=$rc answer=$ac finish=$($r.choices[0].finish_reason)"
    return "{0,-30} effort={1,-6} budget={2,-6} reasoning_chars={3,-7} VISIBLE_ANSWER_CHARS={4,-6} finish={5}" -f `
        $Label, $Effort, $MaxTokens, $rc, $ac, $r.choices[0].finish_reason
}

$lines += 'PART 1 - same prompt, same budget, varying reasoning_effort'
$lines += 'if effort controlled depth these would differ systematically; note "low" beats "xhigh", i.e. no ordering'
foreach ($e in @('none', 'low', 'medium', 'high', 'xhigh')) {
    $lines += Row -Label 'effort sweep' -Effort $e -MaxTokens 2048
}

$lines += ''
$lines += 'PART 2 - fixed effort, varying the output budget: length tracks the budget'
foreach ($b in @(256, 1024, 512, 4096, 8192)) {
    $lines += Row -Label 'budget sweep' -Effort 'high' -MaxTokens $b
}

$lines += ''
$lines += 'PART 3 - acceptance ceiling for max_tokens (trivial prompt so this stays cheap)'
foreach ($mt in @(130000, 131072, 200000)) {
    try {
        $r = Send -Prompt 'Say OK.' -MaxTokens $mt -Effort 'none'
        $lines += "max_tokens={0,-7} ACCEPTED (returned {1} tokens; generation is bounded by n_ctx - prompt, not by this value)" -f $mt, $r.usage.completion_tokens
    } catch {
        $msg = $_.Exception.Message
        if ($msg.Length -gt 140) { $msg = $msg.Substring(0, 140) }
        $lines += "max_tokens={0,-7} REJECTED: {1}" -f $mt, $msg
    }
}

$lines | Set-Content -Path $out -Encoding UTF8
Get-Content $out
