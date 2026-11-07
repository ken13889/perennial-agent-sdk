# Benchmarks whichever llama-server is listening on http://127.0.0.1:8080,
# using llama.cpp's own timings (prefill + decode) at increasing context depths.
# Start a server first with install-and-start-local-minicpm5-1b.bat.
param(
    [string]$Endpoint = 'http://127.0.0.1:8080',
    [string]$Model = 'minicpm5-1b-local'
)

$ErrorActionPreference = 'Stop'
$out = Join-Path $env:TEMP 'minicpm_ctx2.txt'

$words = 'alpha','bravo','charlie','delta','echo','foxtrot','golf','hotel','india','juliet','kilo','lima','mike','november','oscar','papa'

function New-Doc {
    param([int]$Lines, [int]$Seed)
    $rand = [System.Random]::new($Seed)
    $sb = [System.Text.StringBuilder]::new()
    [void]$sb.AppendLine('Read the document below, then answer the question at the end. Do not think, just answer.')
    [void]$sb.AppendLine()
    for ($i = 0; $i -lt $Lines; $i++) {
        $line = for ($j = 0; $j -lt 22; $j++) { $words[$rand.Next($words.Length)] }
        [void]$sb.AppendLine("Line $i : " + ($line -join ' '))
    }
    [void]$sb.AppendLine()
    [void]$sb.AppendLine('SECRET CODE: ORBITAL-PENGUIN-7731')
    [void]$sb.AppendLine()
    [void]$sb.AppendLine('Question: What is the secret code? Answer with the code only.')
    return $sb.ToString()
}

function Invoke-Bench {
    param([string]$Content, [int]$MaxTokens = 64)
    $body = @{
        model            = $Model
        messages         = @(@{ role = 'user'; content = $Content })
        max_tokens       = $MaxTokens
        temperature      = 0.7
        top_p            = 0.95
        min_p            = 0.0
        stream           = $false
        cache_prompt     = $false
        chat_template_kwargs = @{ enable_thinking = $false }
    }
    $json = $body | ConvertTo-Json -Depth 6
    return Invoke-RestMethod -Uri "$Endpoint/v1/chat/completions" -Method Post -ContentType 'application/json' -Body $json -TimeoutSec 3600
}

$results = @()
foreach ($case in @(
        @{ Name = 'tiny (~40 tok)'; Lines = 0 },
        @{ Name = '~8k ctx'; Lines = 190 },
        @{ Name = '~32k ctx'; Lines = 760 },
        @{ Name = '~100k ctx'; Lines = 2400 })) {
    $doc = if ($case.Lines -eq 0) { 'The secret code is ORBITAL-PENGUIN-7731. What is the secret code? Answer with the code only.' } else { New-Doc -Lines $case.Lines -Seed (1000 + $case.Lines) }
    $r = Invoke-Bench -Content $doc -MaxTokens 64
    $results += [pscustomobject]@{
        Case      = $case.Name
        PromptTok = $r.timings.prompt_n
        PP_tok_s  = [math]::Round($r.timings.prompt_per_second, 1)
        GenTok    = $r.timings.predicted_n
        TG_tok_s  = [math]::Round($r.timings.predicted_per_second, 2)
        Answer    = (($r.choices[0].message.content -replace "`r?`n", ' ')).Trim()
    }
}

$lines = @()
$lines += "=== MiniCPM5 GGUF | $Model | $Endpoint | ctx 131072 | f16 KV | thinking OFF ==="
$lines += ($results | Format-Table -AutoSize | Out-String)
$lines += ($results | ForEach-Object { "{0,-16} prompt {1,7} tok | pp {2,7} tok/s | gen {3,6} tok/s | ans: {4}" -f $_.Case, $_.PromptTok, $_.PP_tok_s, $_.TG_tok_s, $_.Answer })
$lines | Set-Content -Path $out -Encoding UTF8
Get-Content $out
