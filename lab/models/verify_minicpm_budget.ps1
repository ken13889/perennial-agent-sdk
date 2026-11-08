# Verifies the configured budget policy on the live server:
#   ctx 131072 | output 16384 (1/8) | reasoning 8192 (1/2 of output)
#
# max_tokens is set to the full output budget so the answer always has room to
# complete; the point is to confirm reasoning is capped and an answer is emitted,
# which is exactly what the unrestricted default failed to do.
$ErrorActionPreference = 'Stop'
$out = Join-Path $env:TEMP 'minicpm_budget_verified.txt'
$lines = @()

$expected = '2443959518'
$hard = 'Compute 83746 * 29183 exactly. Work through the long multiplication step by step in full detail, then give the final number.'

function Invoke-Task {
    param([string]$Prompt, [int]$MaxTokens, [string]$Effort)
    $body = @{
        model            = 'minicpm5-2b-local'
        messages         = @(@{ role = 'user'; content = $Prompt })
        max_tokens       = $MaxTokens
        temperature      = 0.7
        top_p            = 0.95
        min_p            = 0.0
        stream           = $false
        reasoning_effort = $Effort
    } | ConvertTo-Json -Depth 8
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/v1/chat/completions' -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 3600
    $sw.Stop()
    $m = $r.choices[0].message
    $content = [string]$m.content
    return [pscustomobject]@{
        ReasonChars = ([string]$m.reasoning_content).Length
        AnswerChars = $content.Length
        Correct     = (($content -replace '[^0-9]', '').Contains($expected))
        Tokens      = $r.usage.completion_tokens
        Finish      = $r.choices[0].finish_reason
        Seconds     = [math]::Round($sw.Elapsed.TotalSeconds, 1)
    }
}

$lines += 'Configured: ctx 131072 | output budget 16384 (1/8) | reasoning budget 8192 (1/2 of output)'
$lines += ''

$lines += 'A) structural ceiling - long-form generation, thinking OFF, max_tokens 16384'
$longPrompt = 'Write an extremely detailed technical reference on the TCP/IP protocol suite. Cover every layer and header field exhaustively. Do not stop early.'
$a = Invoke-Task -Prompt $longPrompt -MaxTokens 16384 -Effort 'none'
Write-Host "A) tokens=$($a.Tokens) reasoning=$($a.ReasonChars) answer=$($a.AnswerChars) finish=$($a.Finish) $($a.Seconds)s"
$lines += "   emitted {0} tokens | answer_chars={1} | finish={2} | wall={3}s" -f $a.Tokens, $a.AnswerChars, $a.Finish, $a.Seconds
$lines += ''

$lines += 'B) hard verifiable task, thinking ON, max_tokens 16384 (reasoning should cap near 8192 tokens)'
$b = @()
foreach ($run in 1..3) {
    $r = Invoke-Task -Prompt $hard -MaxTokens 16384 -Effort 'high'
    $b += $r
    Write-Host "B) run $run reasoning=$($r.ReasonChars) answer=$($r.AnswerChars) correct=$($r.Correct) finish=$($r.Finish)"
    $lines += "   run {0}: reasoning_chars={1,-7} answer_chars={2,-6} correct={3,-6} tokens={4,-6} finish={5} wall={6}s" -f $run, $r.ReasonChars, $r.AnswerChars, $r.Correct, $r.Tokens, $r.Finish, $r.Seconds
}
$empty = ($b | Where-Object { $_.AnswerChars -eq 0 }).Count
$lines += "   -> empty answers: $empty / $($b.Count)   correct: $(($b | Where-Object Correct).Count) / $($b.Count)"
$lines += ''

$lines += 'C) same task, thinking OFF, max_tokens 16384 (baseline for comparison)'
foreach ($run in 1..3) {
    $r = Invoke-Task -Prompt $hard -MaxTokens 16384 -Effort 'none'
    Write-Host "C) run $run reasoning=$($r.ReasonChars) answer=$($r.AnswerChars) correct=$($r.Correct)"
    $lines += "   run {0}: reasoning_chars={1,-7} answer_chars={2,-6} correct={3,-6} tokens={4,-6} finish={5} wall={6}s" -f $run, $r.ReasonChars, $r.AnswerChars, $r.Correct, $r.Tokens, $r.Finish, $r.Seconds
}

$lines | Set-Content -Path $out -Encoding UTF8
Get-Content $out
