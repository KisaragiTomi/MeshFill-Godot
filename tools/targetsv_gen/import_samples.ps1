<#
.SYNOPSIS
  Bake staged TargetSV variant FBX files (assets/target_sv/samples/<name>/targetsv_<name>.fbx,
  produced by export_samples.py) into four-file datasets under _runs/targetsv_gen/samples/<name>/,
  using ONE fresh -e editor session and the SPA bridge method import_target_sv_from_fbx.

.NOTES
  ASCII only (Windows PowerShell 5.1 parses BOM-less scripts as ANSI).
  The editor imports the staged FBX files during its startup scan, which is why the FBX must live
  under res:// and why the ping wait is long. Each bake overwrites assets/target_sv/ (the importer
  writes to the shared dir), so the four files are copied out after every call and the sample
  canvas is restored from _runs/targetsv_gen/baseline at the end.

  Usage:
    powershell -ExecutionPolicy Bypass -File tools/targetsv_gen/import_samples.ps1
    powershell -ExecutionPolicy Bypass -File tools/targetsv_gen/import_samples.ps1 -Names seed1,seed2
#>
[CmdletBinding()]
param(
    [string[]]$Names = @(),
    [string]$OutRoot = "_runs/targetsv_gen/samples",
    [switch]$KeepOpen,
    [switch]$NoRestore,
    [int]$PingTimeoutSec = 900,
    [int]$SettleSec = 10,
    [int]$BakeTimeoutMs = 600000
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSCommandPath))
Set-Location $repo
$godot = 'D:\.aidata\Godot\godot-source\bin\godot.windows.editor.x86_64.console.exe'
$scenePath = 'res://scenes/placement-score-3d/placement-score-3d.tscn'
$lock = Join-Path $env:APPDATA 'Godot\app_userdata\MeshFill-Godot\editor_instance.lock'
$staging = Join-Path $repo 'assets\target_sv\samples'
$outRootAbs = Join-Path $repo $OutRoot
New-Item -ItemType Directory -Force $outRootAbs | Out-Null
$stdoutLog = Join-Path $outRootAbs "import.editor.stdout.log"
$stderrLog = Join-Path $outRootAbs "import.editor.stderr.log"
$reportPath = Join-Path $outRootAbs "import_report.json"
$four = @('target_sv_point_cloud.json', 'target_sv_point_cloud_visual.rgba8', 'target_sv_point_cloud_collision.r8', 'target_sv_point_cloud_preview.png')

function Stop-MeshFillEditors {
    $procs = Get-CimInstance Win32_Process -Filter "Name like 'godot%'" |
        Where-Object { $_.CommandLine -match 'MeshFill-Godot' }
    foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    return @($procs).Count
}

function Invoke-Bridge([string]$method, [string]$paramsJson, [int]$timeoutMs = 30000) {
    $escaped = $paramsJson.Replace('"', '\"')
    $text = & node tools/editor_bridge_probe.js $method $escaped $timeoutMs | Out-String
    if ($LASTEXITCODE -ne 0) { return $null }
    try { return ($text | ConvertFrom-Json) } catch { return $null }
}

function Get-IntField([string]$text, [string]$name) {
    if ($null -eq $text) { return $null }
    $pattern = '"?' + [regex]::Escape($name) + '"?\s*[:=]\s*(-?\d+)'
    if ($text -match $pattern) { return [int]$matches[1] }
    return $null
}

function Get-StrField([string]$text, [string]$name) {
    if ($null -eq $text) { return $null }
    $pattern = '"' + [regex]::Escape($name) + '"\s*:\s*"([^"]*)"'
    if ($text -match $pattern) { return $matches[1] }
    return $null
}

if ($Names.Count -eq 0) {
    $manifest = Get-Content (Join-Path $staging 'manifest.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($prop in $manifest.samples.PSObject.Properties) {
        $n = $prop.Name
        $fbx = Join-Path $staging ("{0}\targetsv_{0}.fbx" -f $n)
        $done = Join-Path $outRootAbs ("{0}\target_sv_point_cloud.json" -f $n)
        if ((Test-Path $fbx) -and -not (Test-Path $done)) { $Names += $n }
    }
}

$report = [ordered]@{ started = (Get-Date).ToString("s"); names = $Names; samples = [ordered]@{}; failures = @() }

try {
    if ($Names.Count -eq 0) { throw "nothing to import (no staged FBX without a baked dataset)" }
    # A stale .fbx.import sidecar from an earlier session makes the wait below pass immediately
    # while the editor is still re-importing the overwritten FBX in the background; the bake then
    # reads the OLD cached geometry with the NEW height map (2026-09-18: 3 of 8 variants came out
    # with rock smeared across all slices). Delete the sidecars first so the wait is real.
    foreach ($name in $Names) {
        $stale = Join-Path $staging ("{0}\targetsv_{0}.fbx.import" -f $name)
        if (Test-Path $stale) { Remove-Item $stale -Force }
    }
    $killed = Stop-MeshFillEditors
    Start-Sleep -Seconds 2
    if (Test-Path $lock) { Remove-Item $lock -Force -ErrorAction SilentlyContinue }
    $killed += Stop-MeshFillEditors
    $report.killed_before_launch = $killed

    $launchSw = [System.Diagnostics.Stopwatch]::StartNew()
    $proc = Start-Process -FilePath $godot -ArgumentList @('--path', $repo, '-e', '--rendering-driver', 'vulkan') `
        -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog -PassThru
    $pingOk = $false
    $deadline = (Get-Date).AddSeconds($PingTimeoutSec)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 3
        if ($proc.HasExited) { break }
        $r = Invoke-Bridge 'ping' '{}'
        if ($r -and $r.result -and $r.result.status -eq 'ok') { $pingOk = $true; break }
    }
    $report.bridge_up_seconds = [math]::Round($launchSw.Elapsed.TotalSeconds, 1)
    if (-not $pingOk) { throw "bridge did not answer ping within $PingTimeoutSec s" }
    Start-Sleep -Seconds $SettleSec
    $open = Invoke-Bridge 'get_open_scene' '{}'
    $current = if ($open -and $open.result) { $open.result.scene } else { $null }
    if ($current -ne $scenePath) {
        Invoke-Bridge 'open_scene' ('{"path":"' + $scenePath + '"}') | Out-Null
        Start-Sleep -Seconds 6
    }

    foreach ($name in $Names) {
        $entry = [ordered]@{ name = $name }
        $resPath = "res://assets/target_sv/samples/$name/targetsv_$name.fbx"
        # a variant baked on its own terrain carries height_<name>.png; the importer needs it as
        # height_texture so Y becomes terrain-relative against THAT terrain, not the scene's
        $heightPng = Join-Path $staging ("{0}\height_{0}.png" -f $name)
        $opts = '{}'
        if (Test-Path $heightPng) {
            $opts = '{"height_texture":"res://assets/target_sv/samples/' + $name + '/height_' + $name + '.png"}'
            $pngSidecar = $heightPng + ".import"
            $pngDeadline = (Get-Date).AddSeconds(300)
            while (-not (Test-Path $pngSidecar) -and (Get-Date) -lt $pngDeadline) { Start-Sleep -Seconds 3 }
        }
        $entry.height_texture = if (Test-Path $heightPng) { $heightPng } else { "scene_height_0_1.png" }
        $params = '{"path":"SPA","method":"import_target_sv_from_fbx","args":["' + $resPath + '",' + $opts + ']}'
        # The editor keeps importing the staged FBX files in the background after the bridge is
        # up; a bake before the import finishes fails with load_failed. Wait for the .import
        # sidecar first, then retry load_failed a few times.
        $sidecar = Join-Path $staging ("{0}\targetsv_{0}.fbx.import" -f $name)
        $waitDeadline = (Get-Date).AddSeconds(600)
        while (-not (Test-Path $sidecar) -and (Get-Date) -lt $waitDeadline) { Start-Sleep -Seconds 5 }
        $entry.import_sidecar_seen = (Test-Path $sidecar)
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $attempt = 0
        do {
            $attempt++
            $r = Invoke-Bridge 'call_method' $params $BakeTimeoutMs
            $ret = if ($r -and $r.result) { $r.result.return } else { $null }
            $reason = Get-StrField $ret 'reason'
            if ($reason -ne 'load_failed' -or $attempt -ge 6) { break }
            Start-Sleep -Seconds 15
        } while ($true)
        $sw.Stop()
        $entry.attempts = $attempt
        $entry.seconds = [math]::Round($sw.Elapsed.TotalSeconds, 1)
        if ($null -eq $r) { $entry.error = "no response / timeout" }
        elseif ($r.error) { $entry.error = $r.error }
        elseif ($r.result.error) { $entry.error = $r.result.error }
        $entry.ok = ($ret -match '"ok"\s*:\s*true')
        $entry.reason = Get-StrField $ret 'reason'
        $entry.non_empty_voxel_count = Get-IntField $ret 'non_empty_voxel_count'
        $entry.used_triangle_count = Get-IntField $ret 'used_triangle_count'
        $entry.triangle_count = Get-IntField $ret 'triangle_count'
        if ($entry.ok) {
            $dst = Join-Path $outRootAbs $name
            New-Item -ItemType Directory -Force $dst | Out-Null
            foreach ($f in $four) { Copy-Item (Join-Path $repo "assets\target_sv\$f") (Join-Path $dst $f) -Force }
            if (Test-Path $heightPng) { Copy-Item $heightPng (Join-Path $dst "height.png") -Force }
            $entry.dataset = $dst
            # Y-alignment self check: rock in the sky band / grass underground = wrong height map
            $align = & python tools/targetsv_gen/align_check.py $dst | Out-String
            try { $a = $align | ConvertFrom-Json; $entry.sky_rock_fraction = $a.sky_rock_fraction; $entry.misaligned = [bool]$a.misaligned } catch { $entry.misaligned = $null }
            if ($entry.misaligned) { $report.failures += "$name : misaligned (sky rock $($entry.sky_rock_fraction))" }
        } else {
            $report.failures += "$name : $($entry.error) $($entry.reason)"
        }
        $report.samples[$name] = $entry
        Write-Host ("[import] {0} ok={1} voxels={2} tris={3} {4}s misaligned={5}" -f $name, $entry.ok, $entry.non_empty_voxel_count, $entry.used_triangle_count, $entry.seconds, $entry.misaligned)
    }
} catch {
    $report.failures += $_.Exception.Message
} finally {
    if (-not $KeepOpen) {
        Stop-MeshFillEditors | Out-Null
        Start-Sleep -Seconds 3
        if (Test-Path $lock) { Remove-Item $lock -Force -ErrorAction SilentlyContinue }
    }
    if (-not $NoRestore) {
        $restore = & python tools/targetsv_gen/switch_dataset.py --restore | Out-String
        try { $report.restore = ($restore | ConvertFrom-Json) } catch { $report.restore = $restore }
    }
    $errLines = @()
    foreach ($f in @($stdoutLog, $stderrLog)) {
        if (Test-Path $f) { $errLines += (Select-String -Path $f -Pattern 'SCRIPT ERROR|ERROR:|USER ERROR|ERROR at' | ForEach-Object { $_.Line }) }
    }
    $report.console_error_lines = @($errLines).Count
    $report.console_error_sample = @($errLines | Select-Object -First 8)
    $report.ok = ($report.failures.Count -eq 0)
    $report.finished = (Get-Date).ToString("s")
    ($report | ConvertTo-Json -Depth 6) | Out-File -FilePath $reportPath -Encoding utf8
    ($report | ConvertTo-Json -Depth 6)
}
