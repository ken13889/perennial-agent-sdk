# Qwen-Image 2.1 - terminal client driving stable-diffusion.cpp directly.
#
# Type a prompt, get a PNG. No ComfyUI, no Python runtime, no browser, and no
# web frontend, so no browser-side analytics scripts can ever load.
#
# Two modes, chosen with -Server:
#
#   default (off)  sd-cli.exe runs once per prompt and exits. Every generation
#                  releases all VRAM and RAM afterwards, which is what keeps
#                  the machine clean between runs. Cost: the models are
#                  re-read and re-uploaded each time (~8 s overhead).
#
#   -Server        sd-server.exe is started once and kept resident, so only
#                  the first generation pays the load cost. VRAM and RAM stay
#                  held until you stop the server. Better for a burst of
#                  images, worse for leaving the machine idle.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File lab\image\qwen-image-cli.ps1
#   powershell -ExecutionPolicy Bypass -File lab\image\qwen-image-cli.ps1 -Prompt "a red apple" -Steps 30
#   powershell -ExecutionPolicy Bypass -File lab\image\qwen-image-cli.ps1 -NoOffload
#
# Measured on this machine (RTX 5080 Laptop 16 GB, 1024x1024, 25 steps):
#   ~78 s wall clock per image with sd-cli. About 68 s of that is sampling and
#   ~8 s is model load. ComfyUI sampled the same image in ~37 s because it kept
#   the models resident in VRAM; that speed costs 13 GB of permanently held
#   VRAM plus RAM. Choose per your priority.

[CmdletBinding()]
param(
    [string]$Prompt,
    [string]$OutputDir = 'C:\LocalAI\output\qwen-image',
    [string]$SdRoot = 'C:\LocalAI\sd.cpp',
    [string]$ModelRoot = 'C:\LocalAI\models\Qwen-Image-2.1',

    [int]$Width = 1024,
    [int]$Height = 1024,
    [int]$Steps = 25,
    [double]$CfgScale = 7.0,
    [string]$SamplingMethod = 'euler',
    [string]$Scheduler = 'simple',
    [int]$Seed = -1,
    [string]$NegativePrompt = '',

    # Reference images switch the checkpoint from text-to-image into its
    # unified editing mode. Qwen-Image-2.1 is one model that does both: given
    # -r/--ref-image it treats the pixels as a subject reference and preserves
    # identity (face, costume, props) while the prompt re-stages the scene.
    # This is the only mechanism in the model that carries a character across
    # images - a fixed seed on text-to-image does not, because the identity has
    # no representation to be seeded.
    #
    # References are read by BOTH encoders: the vision projector feeds them to
    # the Qwen3-VL text encoder, and the VAE encodes them into latents for the
    # DiT. That is why --llm_vision is mandatory here and why text-to-image runs
    # fine without it.
    [string[]]$RefImage = @(),
    [string]$LlmVision = '',
    [double]$ImgCfgScale = 0,
    [string]$RefImageArgs = '',

    [switch]$NoOffload,
    [switch]$NoFlashAttention,
    [switch]$StripMetadata,
    [switch]$Open,
    [switch]$Server,
    [int]$Port = 1234,
    [switch]$NoStart
)

$ErrorActionPreference = 'Stop'

$DiffFile   = 'qwen_image_2.1-Q8_0.gguf'
$VaeFile    = 'qwen_image_2.1_vae_bf16.safetensors'
$TeFile     = 'Qwen3VL-8B-Instruct-Q4_K_M.gguf'

# The Qwen3-VL text encoder is a vision-language model. The ViT half arrives as
# a separate mmproj file; without it sd.cpp logs "no vision weights detected,
# vision disabled" and reference images cannot be understood.
$VisionFile = 'mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf'

# ===========================================================================
#  Paths
# ===========================================================================

function Resolve-SdExe {
    param([string]$Name)

    # llama.cpp convention applies here too: sd-cli.exe is a thin loader that
    # needs stable-diffusion.dll and the ggml DLLs beside it, so the CUDA build
    # normally lives in its own folder with its .exe.
    $cuda = Join-Path $SdRoot "cuda\$Name.exe"
    $cpu  = Join-Path $SdRoot "$Name.exe"

    if (Test-Path $cuda) { return $cuda }
    if (Test-Path $cpu)  { return $cpu }
    return $null
}

function Get-ModelPaths {
    $diff = Join-Path $ModelRoot "diffusion_models\$DiffFile"
    $vae  = Join-Path $ModelRoot "vae\$VaeFile"
    $te   = Join-Path $ModelRoot "text_encoders\$TeFile"

    # The vision projector is optional: text-to-image never touches it. It is
    # only required once reference images are supplied, and that requirement is
    # reported at the point of use rather than blocking ordinary generation.
    $vis = if ($LlmVision) { $LlmVision } else { Join-Path $ModelRoot "text_encoders\$VisionFile" }
    if (-not (Test-Path $vis)) { $vis = $null }

    $problems = @()
    foreach ($p in @(
        @{ Path = $diff; What = 'diffusion model' },
        @{ Path = $vae;  What = 'VAE' },
        @{ Path = $te;   What = 'text encoder' }
    )) {
        if (-not (Test-Path $p.Path)) {
            $problems += ("missing {0}: {1}" -f $p.What, $p.Path)
        }
    }

    if ($problems.Count -gt 0) {
        foreach ($m in $problems) { Write-Host "PROBLEM: $m" -ForegroundColor Red }
        Write-Host 'Run install-and-start-local-qwen-image-2.1.bat to fetch what is missing.' -ForegroundColor Yellow
        exit 1
    }

    return @{ Diffusion = $diff; Vae = $vae; Te = $te; Vision = $vis }
}

# ===========================================================================
#  PNG metadata removal
#
#  sd.cpp embeds the generation parameters into the PNG as a webui-compatible
#  text chunk. The image never leaves the machine, but that metadata travels
#  with the file if it is ever shared, so stripping is offered here too.
# ===========================================================================

function Remove-PngTextChunks {
    param([Parameter(Mandatory)][string]$Path)

    $bytes = [System.IO.File]::ReadAllBytes($Path)
    $sig = @(137, 80, 78, 71, 13, 10, 26, 10)
    if ($bytes.Length -lt 8) { throw "Not a PNG: $Path" }
    for ($i = 0; $i -lt 8; $i++) { if ($bytes[$i] -ne $sig[$i]) { throw "Not a PNG: $Path" } }

    $out = New-Object 'System.Collections.Generic.List[byte]'
    foreach ($b in $sig) { $out.Add($b) }

    $pos = 8
    $removed = 0
    while ($pos + 8 -le $bytes.Length) {
        $len  = ([uint32]$bytes[$pos] -shl 24) -bor ([uint32]$bytes[$pos+1] -shl 16) -bor ([uint32]$bytes[$pos+2] -shl 8) -bor [uint32]$bytes[$pos+3]
        $type = [System.Text.Encoding]::ASCII.GetString($bytes, $pos + 4, 4)
        $total = 12 + [int]$len
        if ($pos + $total -gt $bytes.Length) { break }

        if ($type -eq 'tEXt' -or $type -eq 'iTXt' -or $type -eq 'zTXt') {
            $removed++
        } else {
            for ($i = $pos; $i -lt $pos + $total; $i++) { $out.Add($bytes[$i]) }
        }

        $pos += $total
        if ($type -eq 'IEND') { break }
    }

    if ($removed -gt 0) { [System.IO.File]::WriteAllBytes($Path, $out.ToArray()) }
    return $removed
}

# ===========================================================================
#  Argument assembly
# ===========================================================================

function New-SdArgs {
    param(
        [Parameter(Mandatory)][hashtable]$Models,
        [Parameter(Mandatory)][string]$Text,
        [Parameter(Mandatory)][string]$OutPath,
        [int]$UseSeed
    )

    $a = @(
        '--diffusion-model', $Models.Diffusion,
        '--vae',             $Models.Vae,
        '--llm',             $Models.Te,
        '-p',                $Text,
        '-W',                "$Width",
        '-H',                "$Height",
        '--steps',           "$Steps",
        '--cfg-scale',       "$CfgScale",
        '--sampling-method', $SamplingMethod,
        '-s',                "$UseSeed",
        '-o',                $OutPath
    )

    if ($NegativePrompt) { $a += @('-n', $NegativePrompt) }
    if (-not $NoFlashAttention) { $a += '--diffusion-fa' }

    # --vae-tiling is pre-enabled because at 1024x1024 the VAE decode graph
    # otherwise exceeds VRAM and sd.cpp fails once before retrying with tiling.
    # Enabling it up front avoids that wasted attempt.
    $a += '--vae-tiling'

    if (-not $NoOffload) {
        # Keep the diffusion model (the expensive part, used for all steps) in
        # VRAM and put only the text encoder in RAM. Full --offload-to-cpu also
        # works but is no faster here: sampling time is dominated by compute,
        # not by weight streaming.
        $a += @('--params-backend', 'te=cpu')
    }

    if ($RefImage -and $RefImage.Count -gt 0) {
        if (-not $Models.Vision) {
            Write-Host 'Reference images require the vision projector.' -ForegroundColor Red
            Write-Host "Expected: $ModelRoot\text_encoders\$VisionFile" -ForegroundColor Yellow
            Write-Host 'Re-run install-and-start-local-qwen-image-2.1.bat to fetch it.' -ForegroundColor Yellow
            exit 1
        }

        foreach ($r in $RefImage) {
            if (-not (Test-Path $r)) {
                Write-Host "Reference image not found: $r" -ForegroundColor Red
                exit 1
            }
        }

        $a += @('--llm_vision', $Models.Vision)
        foreach ($r in $RefImage) { $a += @('-r', (Resolve-Path -LiteralPath $r).Path) }

        # Image guidance is a separate knob from text guidance and only applies
        # to edit/inpaint models. Leaving it unset makes sd.cpp mirror
        # --cfg-scale, which is tuned for text-to-image, so it is only emitted
        # when explicitly asked for.
        if ($ImgCfgScale -gt 0) { $a += @('--img-cfg-scale', "$ImgCfgScale") }
        if ($RefImageArgs) { $a += @('--ref-image-args', $RefImageArgs) }
    }

    return $a
}

# ===========================================================================
#  Generation via sd-cli (one process per prompt)
# ===========================================================================

function Invoke-SdGeneration {
    param([Parameter(Mandatory)][string]$Text, [int]$UseSeed)

    $exe = Resolve-SdExe -Name 'sd-cli'
    if (-not $exe) {
        Write-Host "sd-cli.exe was not found under $SdRoot." -ForegroundColor Red
        Write-Host 'Run install-and-start-local-qwen-image-2.1.bat first.' -ForegroundColor Yellow
        return
    }

    $models = Get-ModelPaths
    if ($UseSeed -lt 0) { $UseSeed = Get-Random -Minimum 0 -Maximum 2147483647 }

    if (-not (Test-Path $OutputDir)) { $null = New-Item -ItemType Directory -Path $OutputDir -Force }

    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $final = Join-Path $OutputDir ("{0}-{1}.png" -f $stamp, $UseSeed)
    $raw = "$final.raw.png"

    $sdArgs = New-SdArgs -Models $models -Text $Text -OutPath $raw -UseSeed $UseSeed

    Write-Host ''
    Write-Host ("  generating {0}x{1}, {2} steps, seed {3} ..." -f $Width, $Height, $Steps, $UseSeed) -ForegroundColor DarkGray

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $logFile = Join-Path $env:TEMP 'sd-cli-run.log'

    # sd-cli writes progress banners to stderr. Under
    # $ErrorActionPreference = 'Stop' PowerShell promotes native stderr to a
    # terminating NativeCommandError, which aborts the run even though the
    # generator is behaving normally. Relax the preference just for the call
    # and route everything to a log file, then read the exit code.
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $exe @sdArgs *> $logFile
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousEap
    }
    $sw.Stop()

    # A benign warning appears here because no vision projector was downloaded:
    #   llm.hpp - no vision weights detected, vision disabled
    # Text-to-image does not need vision weights, so it is ignored.
    $errors = @(Select-String -Path $logFile -Pattern '^\[ERROR' -ErrorAction SilentlyContinue)

    if ($code -ne 0 -or -not (Test-Path $raw)) {
        Write-Host 'GENERATION FAILED' -ForegroundColor Red
        if ($errors.Count -gt 0) {
            $errors | Select-Object -First 10 | ForEach-Object { Write-Host ("  " + $_.Line.Trim()) -ForegroundColor Red }
        } else {
            Write-Host "  sd-cli exited with code $code" -ForegroundColor Red
        }
        Write-Host ("  full log: {0}" -f $logFile) -ForegroundColor DarkGray
        if (Test-Path $raw) { Remove-Item $raw -Force -ErrorAction SilentlyContinue }
        return
    }

    Move-Item -Path $raw -Destination $final -Force

    if ($StripMetadata) {
        $n = Remove-PngTextChunks -Path $final
        if ($n -gt 0) { Write-Host ("  stripped {0} embedded metadata chunk(s)" -f $n) -ForegroundColor DarkGray }
    }

    $timings = @(Select-String -Path $logFile -Pattern 'total params memory size' -ErrorAction SilentlyContinue)

    Write-Host ("  done in {0:N1}s" -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green
    Write-Host ("  {0}" -f $final)
    foreach ($t in $timings) { Write-Host ("  " + $t.Line.Trim()) -ForegroundColor DarkGray }

    if ($Open) { Start-Process $final }
}

# ===========================================================================
#  Generation via sd-server (resident, faster repeats)
# ===========================================================================

function Test-SdServer {
    try { $null = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/sdcpp/v1/capabilities" -TimeoutSec 5; return $true }
    catch { return $false }
}

function Start-SdServer {
    $exe = Resolve-SdExe -Name 'sd-server'
    if (-not $exe) { throw "sd-server.exe was not found under $SdRoot." }

    $models = Get-ModelPaths
    $a = @(
        '--diffusion-model', $models.Diffusion,
        '--vae',             $models.Vae,
        '--llm',             $models.Te,
        '--listen-ip',       '127.0.0.1',
        '--listen-port',     "$Port",
        '--cfg-scale',       "$CfgScale",
        '--vae-tiling'
    )
    if (-not $NoFlashAttention) { $a += '--diffusion-fa' }
    if (-not $NoOffload) { $a += @('--params-backend', 'te=cpu') }

    # The projector has to be loaded at server start, not per request: the
    # reference images are encoded by the text encoder, which is resident.
    # Without this the server boots fine but cannot honour ref_images.
    if ($models.Vision) { $a += @('--llm_vision', $models.Vision) }

    Write-Host 'Starting sd-server (models stay resident in VRAM/RAM) ...' -ForegroundColor DarkGray
    $p = Start-Process -FilePath $exe -ArgumentList $a -WorkingDirectory (Split-Path $exe -Parent) -WindowStyle Hidden -PassThru

    $deadline = (Get-Date).AddSeconds(180)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 2
        if (Test-SdServer) { Write-Host ("sd-server ready on port {0} (PID {1})." -f $Port, $p.Id) -ForegroundColor DarkGray; return }
    }
    throw 'sd-server did not become ready within 180 seconds.'
}

function Invoke-ServerGeneration {
    param([Parameter(Mandatory)][string]$Text, [int]$UseSeed)

    if ($UseSeed -lt 0) { $UseSeed = Get-Random -Minimum 0 -Maximum 2147483647 }
    if (-not (Test-Path $OutputDir)) { $null = New-Item -ItemType Directory -Path $OutputDir -Force }

    # Reference images travel over HTTP as base64 data URLs rather than paths.
    $guidance = @{ txt_cfg = $CfgScale }
    if ($ImgCfgScale -gt 0) { $guidance.img_cfg = $ImgCfgScale }

    $body = @{
        prompt          = $Text
        negative_prompt = $NegativePrompt
        width           = $Width
        height          = $Height
        seed            = $UseSeed
        sample_params   = @{
            sample_steps  = $Steps
            sample_method = $SamplingMethod
            scheduler     = $Scheduler
            guidance      = $guidance
        }
        output_format   = 'png'
    }

    if ($RefImage -and $RefImage.Count -gt 0) {
        $refs = @()
        foreach ($r in $RefImage) {
            if (-not (Test-Path $r)) { Write-Host "Reference image not found: $r" -ForegroundColor Red; return }
            $refs += ('data:image/png;base64,' + [Convert]::ToBase64String([System.IO.File]::ReadAllBytes($r)))
        }
        $body.ref_images = $refs
    }

    $body = $body | ConvertTo-Json -Depth 8 -Compress

    Write-Host ''
    Write-Host ("  generating {0}x{1}, {2} steps, seed {3} via sd-server ..." -f $Width, $Height, $Steps, $UseSeed) -ForegroundColor DarkGray

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $job = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/sdcpp/v1/img_gen" -Method Post -Body $body -ContentType 'application/json' -TimeoutSec 60
    $jobId = $job.id

    $deadline = (Get-Date).AddSeconds(1800)
    $status = $null
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 2
        $status = Invoke-RestMethod -Uri "http://127.0.0.1:$Port$($job.poll_url)" -TimeoutSec 20
        if (@('completed', 'failed', 'error', 'cancelled') -contains $status.status) { break }
    }
    $sw.Stop()

    if (-not $status -or $status.status -ne 'completed') {
        Write-Host ("GENERATION FAILED (status: {0})" -f $(if ($status) { $status.status } else { 'timeout' })) -ForegroundColor Red
        if ($status -and $status.error) { Write-Host ("  " + $status.error) -ForegroundColor Red }
        elseif ($status) { $status | ConvertTo-Json -Depth 4 | Write-Host }
        return
    }

    # sd-server answers OpenAI-style: the pixels arrive base64-encoded under
    # result.images[].b64_json rather than as a path on disk, so the PNG has to
    # be decoded and written locally.
    $images = @()
    if ($status.result -and $status.result.images) { $images = @($status.result.images) }

    if ($images.Count -eq 0) {
        Write-Host '  The server reported success but returned no image data.' -ForegroundColor Yellow
        $status | ConvertTo-Json -Depth 4 | Write-Host
        return
    }

    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    Write-Host ("  done in {0:N1}s" -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green

    $index = 0
    foreach ($img in $images) {
        $index++
        $b64 = $null
        if ($img -is [string]) { $b64 = $img } elseif ($img.b64_json) { $b64 = $img.b64_json }
        if (-not $b64) { continue }

        $suffix = if ($images.Count -gt 1) { "-$index" } else { '' }
        $final = Join-Path $OutputDir ("{0}-{1}{2}.png" -f $stamp, $UseSeed, $suffix)

        [System.IO.File]::WriteAllBytes($final, [Convert]::FromBase64String($b64))

        if ($StripMetadata) {
            $n = Remove-PngTextChunks -Path $final
            if ($n -gt 0) { Write-Host ("  stripped {0} embedded metadata chunk(s)" -f $n) -ForegroundColor DarkGray }
        }

        Write-Host ("  {0}" -f $final)
        if ($Open) { Start-Process $final }
    }
}

# ===========================================================================
#  Interactive session
# ===========================================================================

function Write-Banner {
    Write-Host ''
    Write-Host '  Qwen-Image 2.1 - terminal client (stable-diffusion.cpp)' -ForegroundColor Cyan
    Write-Host '  ------------------------------------------------------------'
    Write-Host ("  size      {0}x{1}    steps {2}    cfg {3}" -f $Width, $Height, $Steps, $CfgScale)
    Write-Host ("  sampler   {0}    seed {1}" -f $SamplingMethod, $(if ($Seed -lt 0) { 'random' } else { $Seed }))
    Write-Host ("  output    {0}" -f $OutputDir)
    Write-Host ("  mode      {0}" -f $(if ($Server) { "sd-server (resident, port $Port)" } else { 'sd-cli (one process per image, memory freed after each)' }))
    Write-Host ("  refs      {0}" -f $(if ($RefImage -and $RefImage.Count -gt 0) { "$($RefImage.Count) reference image(s) - identity lock on" } else { 'none (plain text-to-image)' }))
    Write-Host ("  metadata  {0}" -f $(if ($StripMetadata) { 'stripped from PNG' } else { 'left in PNG (/meta on to strip)' }))
    Write-Host '  ------------------------------------------------------------'
    Write-Host '  Type a prompt and press Enter. /help for commands.' -ForegroundColor DarkGray
    Write-Host ''
}

function Show-Help {
    Write-Host ''
    Write-Host '  Commands:'
    Write-Host '    /size WxH        e.g. /size 1280x768  (multiples of 32 recommended)'
    Write-Host '    /steps N         sampling steps (25 default, 40-50 for best quality)'
    Write-Host '    /cfg N           guidance scale (default 7)'
    Write-Host '    /sampler NAME    euler, euler_a, heun, dpm++2m, ...'
    Write-Host '    /neg TEXT        set a negative prompt (empty to clear)'
    Write-Host '    /seed N          fixed seed; /seed random for a new one'
    Write-Host '    /ref PATH ...    use image(s) as identity references (clear to drop)'
    Write-Host '    /imgcfg N        image guidance for edit mode (0 = mirror /cfg)'
    Write-Host '    /out DIR         change the output directory'
    Write-Host '    /meta on|off     strip embedded parameters from saved PNGs'
    Write-Host '    /open on|off     open the image after it is generated'
    Write-Host '    /offload on|off  keep the text encoder in RAM (default on)'
    Write-Host '    /shutdown        stop a resident sd-server and release VRAM'
    Write-Host '    /exit  /quit     leave'
    Write-Host ''
    Write-Host '  To stop any local model from outside this client:'
    Write-Host '    stop-local-qwen-server.bat'
    Write-Host ''
}

function Invoke-SessionCommand {
    param([string]$Line)

    $parts = $Line.Trim() -split '\s+', 2
    $cmd = $parts[0].ToLowerInvariant()
    $arg = if ($parts.Count -gt 1) { $parts[1].Trim() } else { '' }

    switch ($cmd) {
        '/help' { Show-Help; return $true }
        '/exit' { return $false }
        '/quit' { return $false }
        '/size' {
            if ($arg -match '^(\d+)\s*[xX*]\s*(\d+)$') {
                $script:Width = [int]$Matches[1]; $script:Height = [int]$Matches[2]
                Write-Host ("  size = {0}x{1}" -f $Width, $Height) -ForegroundColor DarkGray
            } else { Write-Host '  usage: /size 1024x1024' -ForegroundColor Yellow }
            return $true
        }
        '/steps' {
            if ($arg -match '^\d+$') { $script:Steps = [int]$arg; Write-Host ("  steps = {0}" -f $Steps) -ForegroundColor DarkGray }
            else { Write-Host '  usage: /steps 30' -ForegroundColor Yellow }
            return $true
        }
        '/cfg' {
            if ($arg -match '^\d+(\.\d+)?$') { $script:CfgScale = [double]$arg; Write-Host ("  cfg = {0}" -f $CfgScale) -ForegroundColor DarkGray }
            else { Write-Host '  usage: /cfg 7' -ForegroundColor Yellow }
            return $true
        }
        '/sampler' {
            if ($arg) { $script:SamplingMethod = $arg; Write-Host ("  sampler = {0}" -f $SamplingMethod) -ForegroundColor DarkGray }
            return $true
        }
        '/neg' { $script:NegativePrompt = $arg; Write-Host ("  negative prompt = '{0}'" -f $NegativePrompt) -ForegroundColor DarkGray; return $true }
        '/seed' {
            if ($arg -eq 'random') { $script:Seed = -1; Write-Host '  seed = random' -ForegroundColor DarkGray }
            elseif ($arg -match '^\d+$') { $script:Seed = [int]$arg; Write-Host ("  seed = {0}" -f $Seed) -ForegroundColor DarkGray }
            else { Write-Host '  usage: /seed 12345   or   /seed random' -ForegroundColor Yellow }
            return $true
        }
        '/ref' {
            if (-not $arg -or $arg -eq 'clear' -or $arg -eq 'none') {
                $script:RefImage = @()
                Write-Host '  references cleared - back to plain text-to-image' -ForegroundColor DarkGray
                return $true
            }
            if ($arg -eq 'list') {
                if ($RefImage.Count -eq 0) { Write-Host '  (none)' -ForegroundColor DarkGray }
                else { foreach ($r in $RefImage) { Write-Host ("  " + $r) -ForegroundColor DarkGray } }
                return $true
            }
            # Split on whitespace but keep paths that contain spaces working when
            # the whole list is quoted; each token is validated before being
            # accepted so a typo cannot silently downgrade to text-to-image.
            $candidates = @($arg -split '\s*,\s*|\s+(?=[A-Za-z]:|\\)')
            $accepted = @()
            foreach ($c in $candidates) {
                $c = $c.Trim('"').Trim()
                if (-not $c) { continue }
                if (Test-Path -LiteralPath $c) { $accepted += (Resolve-Path -LiteralPath $c).Path }
                else { Write-Host ("  not found: {0}" -f $c) -ForegroundColor Yellow }
            }
            if ($accepted.Count -gt 0) {
                $script:RefImage = $accepted
                Write-Host ("  references set ({0}) - identity lock on" -f $accepted.Count) -ForegroundColor DarkGray
                foreach ($r in $accepted) { Write-Host ("    " + $r) -ForegroundColor DarkGray }
            }
            return $true
        }
        '/imgcfg' {
            if ($arg -match '^\d+(\.\d+)?$') {
                $script:ImgCfgScale = [double]$arg
                Write-Host ("  img-cfg-scale = {0}{1}" -f $ImgCfgScale, $(if ($ImgCfgScale -le 0) { ' (mirrors /cfg)' } else { '' })) -ForegroundColor DarkGray
            } else { Write-Host '  usage: /imgcfg 4    (0 = mirror /cfg)' -ForegroundColor Yellow }
            return $true
        }
        '/out' { if ($arg) { $script:OutputDir = $arg; Write-Host ("  output = {0}" -f $OutputDir) -ForegroundColor DarkGray }; return $true }
        '/meta' {
            if ($arg -eq 'on') { $script:StripMetadata = $true }
            elseif ($arg -eq 'off') { $script:StripMetadata = $false }
            else { Write-Host '  usage: /meta on|off' -ForegroundColor Yellow; return $true }
            Write-Host ("  metadata stripping = {0}" -f $StripMetadata) -ForegroundColor DarkGray
            return $true
        }
        '/open' {
            if ($arg -eq 'on') { $script:Open = $true }
            elseif ($arg -eq 'off') { $script:Open = $false }
            else { Write-Host '  usage: /open on|off' -ForegroundColor Yellow; return $true }
            Write-Host ("  open after generate = {0}" -f $Open) -ForegroundColor DarkGray
            return $true
        }
        '/offload' {
            if ($arg -eq 'on') { $script:NoOffload = $false }
            elseif ($arg -eq 'off') { $script:NoOffload = $true }
            else { Write-Host '  usage: /offload on|off' -ForegroundColor Yellow; return $true }
            Write-Host ("  text encoder in RAM = {0}" -f (-not $NoOffload)) -ForegroundColor DarkGray
            return $true
        }
        '/shutdown' {
            # The stopper lives with the other model tools, not beside this image CLI.
            $stopper = Join-Path $PSScriptRoot '..\models\stop-local-models.ps1'
            if (Test-Path $stopper) {
                & powershell -NoProfile -ExecutionPolicy Bypass -File $stopper
            } else {
                Write-Host "  stop-local-models.ps1 not found at $stopper." -ForegroundColor Yellow
            }
            $script:Exited = $true
            return $false
        }
        default {
            Write-Host ("  unknown command: {0}   (/help for the list)" -f $cmd) -ForegroundColor Yellow
            return $true
        }
    }
}

# ===========================================================================
#  Main
# ===========================================================================

# Validate the toolchain and models up front so the first prompt does not fail.
if (-not (Resolve-SdExe -Name 'sd-cli')) {
    Write-Host "sd-cli.exe was not found under $SdRoot." -ForegroundColor Red
    Write-Host 'Run install-and-start-local-qwen-image-2.1.bat first.' -ForegroundColor Yellow
    exit 1
}
$null = Get-ModelPaths

if ($Server -and -not (Test-SdServer)) {
    if ($NoStart) {
        Write-Host ("sd-server is not running on port {0}." -f $Port) -ForegroundColor Red
        exit 1
    }
    Start-SdServer
}

# One-shot mode
if ($Prompt) {
    if ($Server) { Invoke-ServerGeneration -Text $Prompt -UseSeed $Seed }
    else         { Invoke-SdGeneration     -Text $Prompt -UseSeed $Seed }
    exit 0
}

Write-Banner

while ($true) {
    $line = Read-Host -Prompt 'prompt'
    if ($null -eq $line) { break }
    $line = $line.Trim()
    if ($line -eq '') { continue }

    if ($line.StartsWith('/')) {
        $keepGoing = Invoke-SessionCommand -Line $line
        if (-not $keepGoing) { break }
        continue
    }

    if ($Server) { Invoke-ServerGeneration -Text $line -UseSeed $Seed }
    else         { Invoke-SdGeneration     -Text $line -UseSeed $Seed }
}

if ($script:Exited) {
    Write-Host 'Bye. The backend was stopped and VRAM released.' -ForegroundColor DarkGray
} else {
    Write-Host 'Bye.' -ForegroundColor DarkGray
}
