# Comic book page generator - a sequence of identity-consistent panels.
#
# Runs entirely on the local GPU through stable-diffusion.cpp. No cloud service,
# no API key, no network access at generation time.
#
# HOW IDENTITY IS REPRODUCED
#
# Qwen-Image-2.1 is a single unified checkpoint that does BOTH text-to-image and
# image editing. The editing half is what carries a character across images:
#
#   1. Two "character reference sheets" are generated once with plain
#      text-to-image. Each sheet is a three-view turnaround of one character.
#   2. Every panel is then generated in EDIT mode with both sheets attached as
#      reference images (-r / --ref-image).
#
# The references are read by two paths at once: the Qwen3-VL vision projector
# feeds them to the text encoder, and the VAE encodes them into latents that are
# handed to the DiT. That combination is what preserves face, hair, costume and
# props while the prompt re-stages the scene in completely new poses and camera
# angles.
#
# This is why --llm_vision (the mmproj file) is required here and not for
# text-to-image, and why a fixed seed on text-to-image cannot do the job: a seed
# only fixes noise, it gives the model no representation of "who" to draw.
#
# COST
#
# Measured on this machine (RTX 5080 Laptop 16 GB), 768x768 / 20 steps:
#
#   text-to-image, no references .......... ~36 s
#   edit mode, references, default sizing . ~122 s
#   edit mode, references, capped VAE size  ~75 s   <- default used here
#
# The reference tokens are appended to the DiT attention sequence, so the cost
# grows with output resolution (references added ~13 s at 512x512 but ~86 s at
# 768x768). Capping the VAE reference input to 512x512 pixels per image
# (-RefImageArgs below) cuts that roughly in half with no visible identity loss.
#
# Usage:
#   run-comic-book.bat                       full 10-panel page
#   run-comic-book.bat -Fast                 draft quality, ~4x quicker
#   run-comic-book.bat -ReuseSheets          keep existing character sheets
#   run-comic-book.bat -Only 3,7             regenerate just panels 3 and 7
#   run-comic-book.bat -DryRun               print the plan, generate nothing
#   run-comic-book.bat -Open                 open the finished page

[CmdletBinding()]
param(
    [string]$OutputDir = 'C:\LocalAI\output\comic',
    [string]$SdRoot    = 'C:\LocalAI\sd.cpp',
    [string]$ModelRoot = 'C:\LocalAI\models\Qwen-Image-2.1',

    [int]$Width  = 768,
    [int]$Height = 768,
    [int]$Steps  = 20,
    [int]$Columns = 2,

    # Base seed. Each panel derives its own seed from this so a run is
    # reproducible: same base seed, same ten images.
    [int]$Seed = 20260921,

    # Caps the resolution at which reference images are VAE-encoded. 262144 =
    # 512x512. Raising it improves fine costume detail and costs time.
    [string]$RefImageArgs = 'vae_input_max_pixels=262144',

    # A comma-separated list, e.g. "3,7". Kept as a string and parsed below on
    # purpose: a [int[]] parameter loses the commas when the value crosses the
    # cmd.exe and powershell -File boundaries, so "1,2" would silently arrive
    # as the single number 12.
    [string]$Only = '',
    [switch]$ReuseSheets,
    [switch]$SkipPage,
    [switch]$Fast,
    [switch]$Reduced,
    [switch]$DryRun,
    [switch]$Open,
    [switch]$NoNumbers
)

$ErrorActionPreference = 'Stop'

$PanelDir = Join-Path $OutputDir 'panels'
$RefDir   = Join-Path $OutputDir 'refs'
$PagePath = Join-Path $OutputDir 'comic-page.png'
$StoryPath= Join-Path $OutputDir 'story.md'
$CliPath  = Join-Path $PSScriptRoot 'qwen-image-cli.ps1'

# ===========================================================================
#  The story
#
#  Each character gets a reference sheet prompt. The sheet is deliberately shot
#  as a neutral three-view turnaround on a plain background so the model learns
#  the design and nothing else - a dramatic reference pose would leak into every
#  panel. In practice the sheets came back as clean model sheets and the grey
#  studio background did not travel into the panels.
# ===========================================================================

$Characters = @(
    @{
        Key   = 'nova'
        Name  = 'Nova Cascade'
        Sheet = @'
Character reference sheet on a plain neutral grey background: three full-body views of the same superheroine - front view, side profile, three-quarter view - standing in a neutral relaxed pose. Identical design in all three views: slim athletic build, deep teal and copper bodysuit, glowing copper gauntlets on both forearms, short white hair with a single crimson streak falling over the left eye, copper star emblem on the chest. Even studio lighting, crisp costume detail, comic book concept art, no text, no labels.
'@
    },
    @{
        Key   = 'verdict'
        Name  = 'Iron Verdict'
        Sheet = @'
Character reference sheet on a plain neutral grey background: three full-body views of the same hulking armored villain - front view, side profile, three-quarter view - standing in a neutral relaxed pose. Identical design in all three views: massive broad-shouldered dark gunmetal powered armor, one glowing amber visor slit across the faceplate, oversized mechanical fists, heavy plated boots, exposed hydraulic pistons at the joints, scarred steel pauldrons. Even studio lighting, sharp mechanical detail, comic book concept art, no text, no labels.
'@
    }
)

# The ten beats of the fight. Order matters: this is a readable action sequence
# with an establishing shot, escalation, a collision climax and a quiet closer.
$Panels = @(
    @{
        Beat = 'Cold open'
        Shot = 'wide establishing shot from a distance'
        Text = 'The rain-slick rooftop of a downtown skyscraper at dusk, storm clouds overhead. The hulking armored villain stands at the far left edge of the roof facing the superheroine in the teal and copper bodysuit at the far right edge, both figures small in frame, long shadows, wet concrete mirroring the orange city glow.'
    },
    @{
        Beat = 'She is ready'
        Shot = 'tight waist-up close shot with dramatic rim lighting'
        Text = 'Waist-up shot of the superheroine in the teal and copper bodysuit, jaw set and eyes locked forward, both copper gauntlets raised and glowing with heat, rain hissing into steam where it touches the metal, wet white hair with a crimson streak plastered against her cheek, blurred city skyline behind her.'
    },
    @{
        Beat = 'He tears up the roof'
        Shot = 'dynamic low-angle shot looking up at the villain'
        Text = 'The hulking armored villain in dark gunmetal power armor ripping a huge concrete slab out of the rooftop with both mechanical fists, rebar and rubble trailing from it, fractured concrete exploding around his arms, his single amber visor slit burning.'
    },
    @{
        Beat = 'The slab flies'
        Shot = 'extreme dynamic perspective with motion blur and speed lines'
        Text = 'A massive concrete slab spinning through the air straight toward the camera, trailing dust and gravel, motion blurred, the rooftops and the superheroine in the teal and copper bodysuit visible small in the background bracing for the impact.'
    },
    @{
        Beat = 'She shatters it'
        Shot = 'impact frame, mid-air action shot'
        Text = 'The superheroine in the teal and copper bodysuit suspended in mid-air, her copper gauntlet punched straight through the concrete slab as it bursts apart into a radial explosion of rubble and grey dust, her white hair with the crimson streak whipped back by the shockwave.'
    },
    @{
        Beat = 'Recoil'
        Shot = 'wide low action shot'
        Text = 'The superheroine in the teal and copper bodysuit skidding backwards across the wet rooftop, one boot carving a long spray of water, her cracked copper gauntlet trailing sparks, body twisted and off balance, rain blasting past her.'
    },
    @{
        Beat = 'He advances'
        Shot = 'menacing low-angle shot, backlit silhouette'
        Text = 'The hulking armored villain in dark gunmetal power armor walking forward out of a cloud of dust and steam, single amber visor slit burning bright, both massive mechanical fists clenched, rain sheeting off his shoulders, debris crunching under his boots.'
    },
    @{
        Beat = 'She charges'
        Shot = 'dynamic side-on action shot with strong motion blur'
        Text = 'The superheroine in the teal and copper bodysuit sprinting forward at full speed, crouched low to the rooftop, both copper gauntlets trailing arcs of orange energy, the rain torn into a vortex around her, loose debris scattering from her path.'
    },
    @{
        Beat = 'Collision'
        Shot = 'extreme wide shot from high above'
        Text = 'The superheroine glowing copper fist meeting the villain enormous mechanical fist in the centre of the rooftop, a blinding white and orange shockwave ring blasting outward in a perfect circle, the skyscraper windows bursting outward, both figures silhouetted at the exact centre of the blast.'
    },
    @{
        Beat = 'Standoff'
        Shot = 'quiet wide aftermath shot, cinematic'
        Text = 'The rooftop after the blast, smoke and dust slowly clearing, the superheroine in the teal and copper bodysuit and the hulking armored villain both still standing and facing each other across cracked blackened concrete, dawn light breaking through the storm clouds behind them.'
    }
)

# A shared style suffix keeps the ten panels looking like one printed page.
$StyleSuffix = 'Comic book panel, bold black ink linework, cel shaded, dramatic cinematic lighting, heavy atmosphere, high detail, no text, no speech bubbles, no lettering, no watermark.'

# ===========================================================================
#  Helpers
# ===========================================================================

function Write-Rule {
    Write-Host ''
    Write-Host ('  ' + ('-' * 68)) -ForegroundColor DarkGray
}

function Write-Phase {
    param([string]$Text)
    Write-Host ''
    Write-Host ("  == $Text") -ForegroundColor Cyan
}

function Write-Info  { param([string]$T) Write-Host ("     $T") -ForegroundColor DarkGray }
function Write-Good  { param([string]$T) Write-Host ("     $T") -ForegroundColor Green }
function Write-Warn2 { param([string]$T) Write-Host ("     $T") -ForegroundColor Yellow }
function Write-Bad   { param([string]$T) Write-Host ("     $T") -ForegroundColor Red }

# Runs the CLI for one image and returns the path of the produced PNG, or $null.
#
# The CLI names its output with a timestamp, so the run is staged into an empty
# scratch folder where exactly one PNG can appear. That is more reliable than
# guessing the filename or picking the newest file in a shared directory.
function Invoke-Panel {
    param(
        [Parameter(Mandatory)][string]$Prompt,
        [Parameter(Mandatory)][string]$Destination,
        [string[]]$RefImages = @(),
        [int]$PanelSeed,
        [switch]$Quiet
    )

    $stage = Join-Path $env:TEMP 'comic-book-stage'
    if (Test-Path $stage) { Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue }
    $null = New-Item -ItemType Directory -Path $stage -Force

    $splat = @{
        Prompt        = $Prompt
        OutputDir     = $stage
        Width         = $Width
        Height        = $Height
        Steps         = $Steps
        Seed          = $PanelSeed
        StripMetadata = $true
    }

    if ($RefImages.Count -gt 0) {
        $splat.RefImage = $RefImages
        if ($RefImageArgs) { $splat.RefImageArgs = $RefImageArgs }
    }

    # The CLI writes its progress banners to the console. Capturing them is only
    # wanted when a failure has to be reported back, so normal panel runs stream
    # straight through and the user sees live progress.
    if ($Quiet) {
        $captured = & $CliPath @splat *>&1
    } else {
        & $CliPath @splat
        $captured = $null
    }
    $code = $LASTEXITCODE

    $produced = @(Get-ChildItem $stage -File -Filter *.png -ErrorAction SilentlyContinue)
    if ($code -ne 0 -or $produced.Count -eq 0) {
        Write-Bad "generation failed (exit $code)"
        if ($captured) {
            $captured | Where-Object { $_ -match '\[ERROR|PROBLEM|FAILED' } |
                Select-Object -First 6 | ForEach-Object { Write-Bad ("  " + $_.ToString().Trim()) }
        }
        return $null
    }

    $parent = Split-Path $Destination -Parent
    if (-not (Test-Path $parent)) { $null = New-Item -ItemType Directory -Path $parent -Force }
    Move-Item -LiteralPath $produced[0].FullName -Destination $Destination -Force
    return $Destination
}

# Lays the finished panels out as a printed comic page: white paper, even
# gutters, a hairline border on every panel and a numbered corner tag.
function New-ComicPage {
    param(
        [Parameter(Mandatory)][string[]]$PanelPaths,
        [Parameter(Mandatory)][string]$OutPath,
        [int]$Cols = 2,
        [string]$Title = '',
        [string]$Subtitle = '',
        [switch]$WithoutNumbers
    )

    Add-Type -AssemblyName System.Drawing

    $images = @()
    foreach ($p in $PanelPaths) { $images += [System.Drawing.Image]::FromFile($p) }

    $bmp = $null
    try {
        $pw = $images[0].Width
        $ph = $images[0].Height
        $cols = [math]::Max(1, [math]::Min($Cols, $images.Count))
        $rows = [int][math]::Ceiling($images.Count / $cols)

        $gutter = [int][math]::Round($pw * 0.030)
        $margin = [int][math]::Round($pw * 0.050)
        $headH  = if ($Title) { [int][math]::Round($ph * 0.20) } else { 0 }

        $w = $margin * 2 + $cols * $pw + ($cols - 1) * $gutter
        $h = $margin * 2 + $headH + $rows * $ph + ($rows - 1) * $gutter

        $bmp  = New-Object System.Drawing.Bitmap($w, $h)
        $gfx  = [System.Drawing.Graphics]::FromImage($bmp)

        try {
            $gfx.SmoothingMode     = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
            $gfx.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
            $gfx.PixelOffsetMode   = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
            $gfx.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
            $gfx.Clear([System.Drawing.Color]::FromArgb(248, 246, 241))

            $ink   = [System.Drawing.Color]::FromArgb(18, 18, 22)
            $black = New-Object System.Drawing.Pen($ink, [math]::Max(2, $pw * 0.0035))
            $brush = New-Object System.Drawing.SolidBrush($ink)

            if ($Title) {
                $titleFont = New-Object System.Drawing.Font('Segoe UI', [float]($ph * 0.085), [System.Drawing.FontStyle]::Bold, [System.Drawing.GraphicsUnit]::Pixel)
                $subFont   = New-Object System.Drawing.Font('Segoe UI', [float]($ph * 0.040), [System.Drawing.FontStyle]::Regular, [System.Drawing.GraphicsUnit]::Pixel)

                $fmtC = New-Object System.Drawing.StringFormat
                $fmtC.Alignment = [System.Drawing.StringAlignment]::Center

                $tRect = New-Object System.Drawing.RectangleF(0, [float]$margin, [float]$w, [float]($ph * 0.115))
                $gfx.DrawString($Title, $titleFont, $brush, $tRect, $fmtC)

                if ($Subtitle) {
                    $sRect = New-Object System.Drawing.RectangleF(0, [float]($margin + $ph * 0.105), [float]$w, [float]($ph * 0.06))
                    $gfx.DrawString($Subtitle, $subFont, $brush, $sRect, $fmtC)
                }

                # A rule under the masthead, the way a printed splash page has one.
                $ruleY = [float]($margin + $headH - $ph * 0.035)
                $gfx.DrawLine($black, [float]$margin, $ruleY, [float]($w - $margin), $ruleY)
            }

            $top = $margin + $headH
            $tagFontOffset = $ph * 0.048
            $tagFont = New-Object System.Drawing.Font('Segoe UI', [float]$tagFontOffset, [System.Drawing.FontStyle]::Bold, [System.Drawing.GraphicsUnit]::Pixel)
            $tagFmt  = New-Object System.Drawing.StringFormat
            $tagFmt.Alignment     = [System.Drawing.StringAlignment]::Center
            $tagFmt.LineAlignment = [System.Drawing.StringAlignment]::Center
            $tagBg   = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(215, 248, 246, 241))

            for ($i = 0; $i -lt $images.Count; $i++) {
                $c = $i % $cols
                $r = [int][math]::Floor($i / $cols)
                $x = $margin + $c * ($pw + $gutter)
                $y = $top + $r * ($ph + $gutter)

                $gfx.DrawImage($images[$i], $x, $y, $pw, $ph)
                $gfx.DrawRectangle($black, $x, $y, $pw - 1, $ph - 1)

                if (-not $WithoutNumbers) {
                    $tag  = [string]($i + 1)
                    $box  = [int][math]::Round($pw * 0.085)
                    $pad  = [int][math]::Round($pw * 0.012)
                    $tRect = New-Object System.Drawing.RectangleF([float]($x + $pad), [float]($y + $pad), [float]$box, [float]$box)

                    $gfx.FillRectangle($tagBg, $tRect)
                    $gfx.DrawRectangle($black, [float]($x + $pad), [float]($y + $pad), [float]$box, [float]$box)
                    $gfx.DrawString($tag, $tagFont, $brush, $tRect, $tagFmt)
                }
            }
        } finally {
            $gfx.Dispose()
        }

        $bmp.Save($OutPath, [System.Drawing.Imaging.ImageFormat]::Png)
    } finally {
        if ($bmp) { $bmp.Dispose() }
        foreach ($im in $images) { $im.Dispose() }
    }
}

function Write-StoryFile {
    param([Parameter(Mandatory)][string]$Path, [hashtable]$SheetPaths)

    $lines = New-Object System.Collections.Generic.List[string]
    $lines.Add('# Comic book page - generated locally with Qwen-Image-2.1')
    $lines.Add('')
    $lines.Add("Generated: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')")
    $lines.Add("Engine: stable-diffusion.cpp | Panel size: ${Width}x${Height} | Steps: $Steps | Base seed: $Seed")
    $lines.Add('')
    $lines.Add('Identity is preserved by attaching the character reference sheets to')
    $lines.Add('every panel as reference images (stable-diffusion.cpp `--ref-image`),')
    $lines.Add('which puts Qwen-Image-2.1 into its unified editing mode.')
    $lines.Add('')
    $lines.Add('## Cast')
    $lines.Add('')
    foreach ($c in $Characters) {
        $lines.Add("### $($c.Name)")
        $lines.Add('')
        if ($SheetPaths -and $SheetPaths.ContainsKey($c.Key)) {
            $lines.Add("Reference sheet: ``$($SheetPaths[$c.Key])``")
            $lines.Add('')
        }
        $lines.Add('```')
        $lines.Add($c.Sheet.Trim())
        $lines.Add('```')
        $lines.Add('')
    }
    $lines.Add('## Panels')
    $lines.Add('')
    for ($i = 0; $i -lt $Panels.Count; $i++) {
        $p = $Panels[$i]
        $lines.Add("### Panel $($i + 1) - $($p.Beat)")
        $lines.Add('')
        $lines.Add("Shot: $($p.Shot)")
        $lines.Add('')
        $lines.Add("Prompt:")
        $lines.Add('')
        $lines.Add('```')
        $lines.Add((Get-PanelPrompt $p).Trim())
        $lines.Add('```')
        $lines.Add('')
    }

    $dir = Split-Path $Path -Parent
    if (-not (Test-Path $dir)) { $null = New-Item -ItemType Directory -Path $dir -Force }
    Set-Content -LiteralPath $Path -Value $lines -Encoding UTF8
}

function Get-PanelPrompt {
    param([hashtable]$Panel)
    # The beat descriptions already end in a full stop, so it is trimmed before
    # the shot direction is appended (otherwise every prompt gets "..").
    # Note the -f argument list is kept free of operators on purpose: mixing a
    # '+' into it changes what -f binds to and breaks the format string.
    $body = $Panel.Text.Trim().TrimEnd('.')
    return ("{0} {1}. {2}" -f $body, $Panel.Shot, $StyleSuffix)
}

function Get-PanelSeed {
    param([int]$Index)
    # Deterministic per-panel seed so a re-run reproduces the same page.
    return [int](($Seed + ($Index + 1) * 7919) % 2147483647)
}

# ===========================================================================
#  Main
# ===========================================================================

if ($Fast)    { $Steps = 8;  if ($Width -gt 512)  { $Width = 512;  $Height = 512 } }
if ($Reduced) { $Steps = [int]($Steps * 0.6) }

if (-not (Test-Path $CliPath)) {
    Write-Bad "Cannot find $CliPath"
    exit 1
}

Write-Host ''
Write-Host '  COMIC BOOK PAGE GENERATOR' -ForegroundColor Cyan
Write-Host '  Qwen-Image 2.1 via stable-diffusion.cpp - fully local' -ForegroundColor DarkGray
Write-Info ''
Write-Info ("characters   {0}" -f (($Characters | ForEach-Object { $_.Name }) -join '  vs  '))
Write-Info ("panels       {0} at {1}x{2}, {3} steps, laid out {4} per row" -f $Panels.Count, $Width, $Height, $Steps, $Columns)
Write-Info ("output       {0}" -f $OutputDir)
Write-Info ("references   identity lock ON (edit mode, capped at 512x512 VAE input)")

$estimates = @{ 8 = 26; 12 = 45; 20 = 75 }
$perPanel  = 75
if ($estimates.ContainsKey($Steps)) { $perPanel = $estimates[$Steps] }
elseif ($Steps -lt 8)  { $perPanel = 20 }
elseif ($Steps -gt 20) { $perPanel = [int](75 * ($Steps / 20.0)) }

$targets = if ($Only) {
    # Accept "3,7", "3 7" or "3, 7" alike.
    @($Only -split '[,\s]+' | Where-Object { $_ -match '^\d+$' } | ForEach-Object { [int]$_ } | Sort-Object -Unique)
} else {
    @(1..$Panels.Count)
}

if ($targets.Count -eq 0) {
    Write-Bad "No valid panel numbers in -Only '$Only' (expected 1..$($Panels.Count))"
    exit 1
}
$sheetNeeded = -not $ReuseSheets
$minutes = [math]::Round((($targets.Count * $perPanel) + $(if ($sheetNeeded) { 72 } else { 0 })) / 60.0, 1)
Write-Info ("estimated    ~{0} min (each panel loads and then releases the models)" -f $minutes)

if ($DryRun) {
    Write-Phase 'Plan (dry run - nothing will be generated)'
    for ($i = 0; $i -lt $Panels.Count; $i++) {
        $mark = if ($targets -contains ($i + 1)) { '*' } else { ' ' }
        Write-Host ("   {0} Panel {1,2}  {2}" -f $mark, ($i + 1), $Panels[$i].Beat)
        Write-Host ("              {0}" -f $Panels[$i].Shot) -ForegroundColor DarkGray
    }
    Write-Rule
    Write-Info '* = will be generated'
    Write-Host ''
    exit 0
}

# ---------------------------------------------------------------- references

$sheetPaths = @{}
$null = New-Item -ItemType Directory -Path $RefDir -Force

Write-Phase 'Step 1 of 3 - character reference sheets'

foreach ($c in $Characters) {
    $dest = Join-Path $RefDir ("$($c.Key)-sheet.png")

    if ($ReuseSheets -and (Test-Path $dest)) {
        Write-Info "$($c.Name): reusing $(Split-Path $dest -Leaf)"
        $sheetPaths[$c.Key] = $dest
        continue
    }

    Write-Info "$($c.Name): generating turnaround sheet ..."
    $seed = [int](($Seed + $c.Key.Length * 104729) % 2147483647)
    $made = Invoke-Panel -Prompt $c.Sheet.Trim() -Destination $dest -PanelSeed $seed -Quiet
    if ($made) {
        $kb = [math]::Round((Get-Item $made).Length / 1KB, 0)
        Write-Good "$($c.Name): $(Split-Path $made -Leaf) (${kb} KB)"
        $sheetPaths[$c.Key] = $made
    } else {
        Write-Bad "$($c.Name): sheet generation failed - aborting"
        exit 1
    }
}

$refList = @($Characters | ForEach-Object { $sheetPaths[$_.Key] })
Write-Info ("references in use: {0}" -f $refList.Count)

# ------------------------------------------------------------------- panels

Write-Phase ("Step 2 of 3 - {0} panel{1}, identity locked to the sheets" -f $targets.Count, $(if ($targets.Count -eq 1) { '' } else { 's' }))
Write-Info 'This is the slow part; each panel runs a fresh sd-cli process.'
Write-Host ''

$null = New-Item -ItemType Directory -Path $PanelDir -Force
$results  = @{}
$failures = @()
$index    = 0
$sw       = [System.Diagnostics.Stopwatch]::StartNew()

foreach ($n in $targets) {
    if ($n -lt 1 -or $n -gt $Panels.Count) {
        Write-Warn2 "panel $n is out of range (1..$($Panels.Count)); skipped"
        continue
    }

    $index++
    $p = $Panels[$n - 1]
    $dest = Join-Path $PanelDir ("panel-{0:d2}.png" -f $n)

    Write-Host ("   [{0}/{1}] panel {2} - {3}" -f $index, $targets.Count, $n, $p.Beat) -ForegroundColor White
    Write-Host ("          {0}" -f $p.Shot) -ForegroundColor DarkGray

    $t0 = [System.Diagnostics.Stopwatch]::StartNew()
    $made = Invoke-Panel -Prompt (Get-PanelPrompt $p) -Destination $dest -RefImages $refList -PanelSeed (Get-PanelSeed -Index ($n - 1))
    $t0.Stop()

    if ($made) {
        Write-Good ("done in {0:N1}s -> {1}" -f $t0.Elapsed.TotalSeconds, (Split-Path $made -Leaf))
        $results[$n] = $made
    } else {
        Write-Bad "panel $n failed"
        $failures += $n
    }
    Write-Host ''
}

$sw.Stop()
Write-Info ("panel time: {0:N1} min total, {1:N1}s average" -f ($sw.Elapsed.TotalMinutes), ($sw.Elapsed.TotalSeconds / [math]::Max(1, $index)))

# --------------------------------------------------------------------- page

Write-Phase 'Step 3 of 3 - assembling the comic page'

$ordered = @(1..$Panels.Count | ForEach-Object { Join-Path $PanelDir ("panel-{0:d2}.png" -f $_) } | Where-Object { Test-Path $_ })

if ($ordered.Count -eq 0) {
    Write-Bad 'no panels on disk - cannot build a page'
    exit 1
}

Write-Info ("laying out {0} panels, {1} per row" -f $ordered.Count, $Columns)

if ($SkipPage) {
    Write-Info 'page assembly skipped (-SkipPage)'
} else {
    try {
        New-ComicPage -PanelPaths $ordered -OutPath $PagePath -Cols $Columns `
            -Title 'IRON VERDICT' `
            -Subtitle ("Nova Cascade vs Iron Verdict  -  {0} panels  -  generated locally" -f $ordered.Count) `
            -WithoutNumbers:$NoNumbers
        $kb = [math]::Round((Get-Item $PagePath).Length / 1KB, 0)
        Write-Good ("comic page: $PagePath ({0} KB)" -f $kb)
    } catch {
        Write-Bad ("page assembly failed: {0}" -f $_.Exception.Message)
    }
}

Write-StoryFile -Path $StoryPath -SheetPaths $sheetPaths
Write-Info ("prompt transcript: $StoryPath")

# ------------------------------------------------------------------- summary

Write-Rule
Write-Host '  SUMMARY' -ForegroundColor Cyan
Write-Rule
Write-Info ("panels generated  {0} of {1}" -f $results.Count, $targets.Count)
if ($failures.Count -gt 0) {
    Write-Bad ("failed panels     {0}" -f ($failures -join ', '))
    Write-Info 'Re-run just those with:  run-comic-book.bat -ReuseSheets -Only ' + ($failures -join ',')
}
if (-not $SkipPage) { Write-Info ("page              {0}" -f $PagePath) }
Write-Info ("panel folder      {0}" -f $PanelDir)
Write-Info ("reference sheets  {0}" -f $RefDir)
Write-Host ''

if ($Open) {
    if (-not $SkipPage -and (Test-Path $PagePath)) { Start-Process $PagePath }
    elseif ($ordered.Count -gt 0) { Start-Process $ordered[0] }
}

exit 0
