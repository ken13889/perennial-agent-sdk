# Stops any locally running model server and releases VRAM/RAM.
#
# Covers everything this project runs:
#   * llama-server  - text models (Qwen 3.8 27B, MiniCPM5), found by process name
#   * sd-server     - Qwen-Image 2.1 image generation (stable-diffusion.cpp)
#   * sd-cli        - one-shot image generation, in case one is still running
#
# ComfyUI support was removed once the ComfyUI tree was deleted. The sd.cpp
# stack replaced it and does not need it.
#
# Two design notes, both learned the hard way:
#
#   1. sd-server is identified by probing its own /sdcpp/v1/capabilities
#      endpoint rather than by trusting the port or the executable path. A port
#      can be held by anything, and refusing to kill an unrelated process
#      matters more than being clever about names.
#
#   2. Termination is confirmed by *waiting* for the PID to disappear, and the
#      report is built from the identities captured BEFORE the kill. An earlier
#      version sampled liveness immediately after taskkill, which races with
#      process teardown and reported "nothing was stopped" for kills that had
#      in fact succeeded.

[CmdletBinding()]
param(
    # Ports probed for an sd.cpp server. llama-server is found by process name,
    # so its port does not belong here.
    [int[]]$SdPorts = @(1234),
    [switch]$Quiet
)

$ErrorActionPreference = 'Continue'

function Write-Line {
    param([string]$Text, [string]$Color = 'Gray')
    if (-not $Quiet) { Write-Host $Text -ForegroundColor $Color }
}

function Get-VramUsedMB {
    try {
        $v = & nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>$null | Select-Object -First 1
        if ($v) { return [int]($v.Trim()) }
    } catch { }
    return $null
}

function Get-VramTotalMB {
    try {
        $v = & nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>$null | Select-Object -First 1
        if ($v) { return [int]($v.Trim()) }
    } catch { }
    return $null
}

function Get-ProcInfo {
    param([int]$ProcessId)
    Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction SilentlyContinue
}

function Get-PortListener {
    param([int]$Port)
    try {
        $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop
        if ($c) { return [int](($c | Select-Object -First 1).OwningProcess) }
    } catch { }
    return $null
}

# sd.cpp's server answers /sdcpp/v1/capabilities with a JSON object containing
# limits / defaults / samplers. Nothing else on a development machine does, so
# this is a reliable identity test that is independent of how it was started.
function Test-SdServerPort {
    param([int]$Port)
    try {
        $s = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/sdcpp/v1/capabilities" -TimeoutSec 6
        return ($null -ne $s.limits -or $null -ne $s.defaults -or $null -ne $s.samplers)
    } catch {
        return $false
    }
}

# Kills the given PIDs (with their trees) and returns the ones confirmed dead.
function Stop-ProcessTree {
    param([Parameter(Mandatory)][int[]]$ProcessIds)

    $ids = @($ProcessIds | Where-Object { $_ -gt 0 } | Sort-Object -Unique)
    if ($ids.Count -eq 0) { return @() }

    # Capture identity BEFORE killing - this is what we report on.
    $targets = @()
    foreach ($procId in $ids) {
        $info = Get-ProcInfo -ProcessId $procId
        if ($info) { $targets += [pscustomobject]@{ PID = $procId; Name = $info.Name } }
    }
    if ($targets.Count -eq 0) { return @() }

    foreach ($t in $targets) {
        # /T stops the subtree so a launcher cannot respawn a worker.
        & taskkill.exe /PID $t.PID /T /F 2>&1 | Out-Null
    }

    # Wait for teardown instead of sampling immediately.
    foreach ($t in $targets) {
        $deadline = (Get-Date).AddSeconds(10)
        while ((Get-Date) -lt $deadline -and (Get-Process -Id $t.PID -ErrorAction SilentlyContinue)) {
            Start-Sleep -Milliseconds 150
        }
        if (Get-Process -Id $t.PID -ErrorAction SilentlyContinue) {
            Stop-Process -Id $t.PID -Force -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 400
        }
    }

    $stopped = @()
    foreach ($t in $targets) {
        if (Get-Process -Id $t.PID -ErrorAction SilentlyContinue) {
            Write-Line ("  WARNING: PID {0} ({1}) did not exit." -f $t.PID, $t.Name) 'Yellow'
        } else {
            $stopped += $t
        }
    }
    return $stopped
}

# ---------------------------------------------------------------------------
#  sd.cpp (image generation)
# ---------------------------------------------------------------------------

function Get-SdCppTargets {
    param([int[]]$CandidatePorts)

    $targets = @()

    # A server holding a known port, confirmed by its own API.
    foreach ($port in $CandidatePorts) {
        $listener = Get-PortListener -Port $port
        if (-not $listener) { continue }

        if (-not (Test-SdServerPort -Port $port)) {
            $info = Get-ProcInfo -ProcessId $listener
            $name = if ($info) { $info.Name } else { 'unknown' }
            Write-Line ("  Port {0} is held by {1} (PID {2}) but it does not answer like sd-server - leaving it alone." -f $port, $name, $listener) 'Yellow'
            continue
        }

        $targets += [pscustomobject]@{ Kind = 'sd-server'; Port = $port; Ids = @($listener) }
    }

    # Plus any sd-server or sd-cli process by name, wherever it lives.
    $byName = @(Get-Process -Name 'sd-server', 'sd-cli' -ErrorAction SilentlyContinue)
    foreach ($p in $byName) {
        $already = $false
        foreach ($t in $targets) { if ($t.Ids -contains $p.Id) { $already = $true; break } }
        if ($already) { continue }

        $port = $null
        try {
            $conn = Get-NetTCPConnection -OwningProcess $p.Id -State Listen -ErrorAction Stop | Select-Object -First 1
            if ($conn) { $port = $conn.LocalPort }
        } catch { }

        $targets += [pscustomobject]@{ Kind = $p.ProcessName; Port = $port; Ids = @([int]$p.Id) }
    }

    return $targets
}

# ---------------------------------------------------------------------------
#  Main
# ---------------------------------------------------------------------------

$vramBefore = Get-VramUsedMB
$vramTotal = Get-VramTotalMB

Write-Line ''
Write-Line 'Stopping local models' 'Cyan'
Write-Line '------------------------------------------------------------'

$stoppedAny = $false

# --- sd.cpp (image generation) --------------------------------------------
foreach ($target in Get-SdCppTargets -CandidatePorts $SdPorts) {
    $dead = Stop-ProcessTree -ProcessIds $target.Ids
    foreach ($d in $dead) {
        $where = if ($target.Port) { " on port $($target.Port)" } else { '' }
        Write-Line ("  Stopped {0}{1} (PID {2})" -f $target.Kind, $where, $d.PID) 'Green'
        $stoppedAny = $true
    }
}

# --- llama-server (any port) ----------------------------------------------
$llamaProcs = @(Get-Process -Name 'llama-server' -ErrorAction SilentlyContinue)
if ($llamaProcs.Count -gt 0) {
    $ids = @()
    $labels = @{}
    foreach ($p in $llamaProcs) {
        $ids += [int]$p.Id
        $port = $null
        try {
            $conn = Get-NetTCPConnection -OwningProcess $p.Id -State Listen -ErrorAction Stop | Select-Object -First 1
            if ($conn) { $port = $conn.LocalPort }
        } catch { }
        $alias = $null
        $info = Get-ProcInfo -ProcessId $p.Id
        if ($info -and $info.CommandLine -match '--alias\s+(\S+)') { $alias = $Matches[1] }
        $labels[[int]$p.Id] = [pscustomobject]@{ Alias = $alias; Port = $port }
    }

    $dead = Stop-ProcessTree -ProcessIds $ids
    foreach ($d in $dead) {
        $meta = $labels[$d.PID]
        $label = if ($meta -and $meta.Alias) { $meta.Alias } else { 'llama-server' }
        $where = if ($meta -and $meta.Port) { " on port $($meta.Port)" } else { '' }
        Write-Line ("  Stopped {0}{1} (PID {2})" -f $label, $where, $d.PID) 'Green'
        $stoppedAny = $true
    }
}

Write-Line '------------------------------------------------------------'

if (-not $stoppedAny) {
    Write-Line '  Nothing was stopped - no local model servers were found.' 'DarkGray'
} else {
    Start-Sleep -Milliseconds 900  # let the driver hand memory back
}

$vramAfter = Get-VramUsedMB
if ($vramTotal -and $null -ne $vramBefore -and $null -ne $vramAfter) {
    if ($stoppedAny -and $vramBefore -gt $vramAfter) {
        Write-Line ("  VRAM: {0} MB -> {1} MB  ({2} MB freed of {3} MB)" -f $vramBefore, $vramAfter, ($vramBefore - $vramAfter), $vramTotal) 'Green'
    } else {
        Write-Line ("  VRAM: {0} MB of {1} MB in use" -f $vramAfter, $vramTotal)
    }
} else {
    Write-Line '  VRAM: could not be read from nvidia-smi' 'DarkGray'
}
Write-Line ''

exit 0
