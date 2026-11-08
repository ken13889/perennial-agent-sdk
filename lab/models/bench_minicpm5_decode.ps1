# Stable decode-throughput measurement: repeated 512-token generations plus a
# long-context decode pass, using llama.cpp's own timings.
param(
    [string]$Endpoint = 'http://127.0.0.1:8080',
    [string]$Model = 'minicpm5-2b-local',
    [int]$Runs = 3,
    [int]$MaxTokens = 512,
    [int]$ContextLines = 0
)

$ErrorActionPreference = 'Stop'
$out = Join-Path $env:TEMP 'minicpm_decode.txt'

$words = 'alpha','bravo','charlie','delta','echo','foxtrot','golf','hotel','india','juliet','kilo','lima','mike','november','oscar','papa'

function New-Doc {
    param([int]$Lines, [int]$Seed)
    $rand = [System.Random]::new($Seed)
    $sb = [System.Text.StringBuilder]::new()
    [void]$sb.AppendLine('Below is a long document. Read it, then summarise it in about 200 words.')
    [void]$sb.AppendLine()
    for ($i = 0; $i -lt $Lines; $i++) {
        $line = for ($j = 0; $j -lt 22; $j++) { $words[$rand.Next($words.Length)] }
        [void]$sb.AppendLine("Line $i : " + ($line -join ' '))
    }
    [void]$sb.AppendLine()
    [void]$sb.AppendLine('Summarise the document in about 200 words.')
    return $sb.ToString()
}

function Invoke-Chat {
    param([string]$Content, [int]$Tokens)
    $body = @{
        model                = $Model
        messages             = @(@{ role = 'user'; content = $Content })
        max_tokens           = $Tokens
        temperature          = 0.7
        top_p                = 0.95
        min_p                = 0.0
        stream               = $false
        cache_prompt         = $false
        chat_template_kwargs = @{ enable_thinking = $false }
    }
    $json = $body | ConvertTo-Json -Depth 6
    return Invoke-RestMethod -Uri "$Endpoint/v1/chat/completions" -Method Post -ContentType 'application/json' -Body $json -TimeoutSec 3600
}

$prompt = if ($ContextLines -gt 0) { New-Doc -Lines $ContextLines -Seed (5000 + $ContextLines) } else { 'Write a detailed essay about why small language models are useful on laptops.' }
$rows = @()
foreach ($i in 1..$Runs) {
    $r = Invoke-Chat -Content $prompt -Tokens $MaxTokens
    $rows += [pscustomobject]@{
        Run       = $i
        PromptTok = $r.timings.prompt_n
        PP_tok_s  = [math]::Round($r.timings.prompt_per_second, 1)
        GenTok    = $r.timings.predicted_n
        TG_tok_s  = [math]::Round($r.timings.predicted_per_second, 2)
    }
}

$avgGen = [math]::Round(($rows | Measure-Object TG_tok_s -Average).Average, 2)
$minGen = [math]::Round(($rows | Measure-Object TG_tok_s -Minimum).Minimum, 2)
$avgPP = [math]::Round(($rows | Measure-Object PP_tok_s -Average).Average, 1)

$lines = @()
$lines += "=== Decode throughput | $Model | $MaxTokens tokens x $Runs runs | ctx lines $ContextLines | thinking OFF ==="
$lines += ($rows | Format-Table -AutoSize | Out-String)
$lines += "AVG decode : $avgGen tok/s (min $minGen)"
$lines += "AVG prefill: $avgPP tok/s"
$lines | Set-Content -Path $out -Encoding UTF8
Get-Content $out
