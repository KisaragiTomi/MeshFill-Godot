<#
.SYNOPSIS
  G3 editor loop for one TargetSV candidate: (optionally switch the dataset in), close any
  MeshFill editor, launch a fresh -e editor, wait for the bridge, run Anchors -> Score ->
  handoff -> Place over the bridge, screenshot, collect the console log, write a report.

.NOTES
  ASCII only on purpose: Windows PowerShell 5.1 reads BOM-less scripts as ANSI, and any
  non-ASCII byte inside a string literal breaks the parse on GBK machines.

  Only the two sanctioned launch forms are used here: a fresh "-e" editor. No --headless,
  no --script, no scene path on the command line (project rule, hook-enforced).

  Usage:
    powershell -ExecutionPolicy Bypass -File tools/targetsv_gen/editor_gate.ps1 -Label sample
    powershell -ExecutionPolicy Bypass -File tools/targetsv_gen/editor_gate.ps1 `
        -Dataset _runs/targetsv_gen/g1/seed1/dataset -RunDir _runs/targetsv_gen/g1/seed1 -Label g1s1
    powershell -ExecutionPolicy Bypass -File tools/targetsv_gen/editor_gate.ps1 -Restore -Label sample

  Own-terrain evaluation (each canvas is shown and placed on the terrain its json records in
  source_height; the scene rebuilds its Terrain mesh from that height map):
    powershell -ExecutionPolicy Bypass -File tools/targetsv_gen/editor_gate.ps1 -Eval `
        -Dataset _runs/targetsv_gen/samples/seed4 -RunDir _runs/targetsv_gen/samples/seed4/gate_eval -Label s4
#>
[CmdletBinding()]
param(
    [string]$Dataset = "",
    [switch]$Restore,
    [string]$RunDir = "_runs/targetsv_gen/gate",
    [string]$Label = "gate",
    [switch]$KeepOpen,
    [int]$PingTimeoutSec = 240,
    [int]$SettleSec = 10,
    [switch]$Eval,                      # use scenes/targetsv-eval/targetsv-eval.tscn (own terrain)
    [string]$OrientationCheck = ""      # res:// height map to compare against the reference terrain mesh
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSCommandPath))
Set-Location $repo
$godot = 'D:\.aidata\Godot\godot-source\bin\godot.windows.editor.x86_64.console.exe'
$baseScene = 'res://scenes/placement-score-3d/placement-score-3d.tscn'
$scenePath = if ($Eval) { 'res://scenes/targetsv-eval/targetsv-eval.tscn' } else { $baseScene }

function Get-EditStateName([string]$resPath) {
    # Godot names per-scene editor state "<file>-editstate-<md5 of res path>.cfg"
    $md5 = [System.Security.Cryptography.MD5]::Create()
    $hash = -join ($md5.ComputeHash([Text.Encoding]::UTF8.GetBytes($resPath)) | ForEach-Object { $_.ToString('x2') })
    return ("{0}-editstate-{1}.cfg" -f [IO.Path]::GetFileName($resPath), $hash)
}
if ($Eval) {
    # give the eval scene the base scene's editor camera so screenshots are comparable
    $editorDir = Join-Path $repo '.godot\editor'
    $src = Join-Path $editorDir (Get-EditStateName $baseScene)
    $dst = Join-Path $editorDir (Get-EditStateName $scenePath)
    if ((Test-Path $src) -and -not (Test-Path $dst)) { Copy-Item $src $dst }
}
$lock = Join-Path $env:APPDATA 'Godot\app_userdata\MeshFill-Godot\editor_instance.lock'
$runDirAbs = Join-Path $repo $RunDir
New-Item -ItemType Directory -Force $runDirAbs | Out-Null
$stdoutLog = Join-Path $runDirAbs ("{0}.editor.stdout.log" -f $Label)
$stderrLog = Join-Path $runDirAbs ("{0}.editor.stderr.log" -f $Label)
$reportPath = Join-Path $runDirAbs ("{0}.gate_report.json" -f $Label)
$shotRel = ("{0}/{1}.place.png" -f $RunDir.Replace('\', '/'), $Label)

$report = [ordered]@{
    label = $Label; dataset = $Dataset; restore = [bool]$Restore; scene = $scenePath; started = (Get-Date).ToString("s")
    steps = [ordered]@{}; ok = $false; failures = @()
}

function Stop-MeshFillEditors {
    $procs = Get-CimInstance Win32_Process -Filter "Name like 'godot%'" |
        Where-Object { $_.CommandLine -match 'MeshFill-Godot' }
    foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    return @($procs).Count
}

function Invoke-Bridge([string]$method, [string]$paramsJson) {
    # PowerShell 5.1 strips embedded double quotes when handing arguments to a native
    # executable; they must be escaped as \" or node receives {path:SPA,...}.
    $escaped = $paramsJson.Replace('"', '\"')
    $text = & node tools/editor_bridge_probe.js $method $escaped | Out-String
    if ($LASTEXITCODE -ne 0) { return $null }
    try { return ($text | ConvertFrom-Json) } catch { return $null }
}

function Get-IntField([string]$text, [string]$name) {
    if ($null -eq $text) { return $null }
    $pattern = '"?' + [regex]::Escape($name) + '"?\s*[:=]\s*(-?\d+)'
    if ($text -match $pattern) { return [int]$matches[1] }
    return $null
}

function Invoke-SpaMethod([string]$method, [string]$argsJson) {
    $params = '{"path":"SPA","method":"' + $method + '"'
    if ($argsJson) { $params += ',"args":' + $argsJson }
    $params += '}'
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-Bridge 'call_method' $params
    $sw.Stop()
    $entry = [ordered]@{ method = $method; seconds = [math]::Round($sw.Elapsed.TotalSeconds, 2) }
    if ($null -eq $r) { $entry.error = "no response / timeout"; return $entry }
    if ($r.error) { $entry.error = $r.error; return $entry }
    if ($r.result.error) { $entry.error = $r.result.error; return $entry }
    $entry.ok = [bool]$r.result.ok
    $entry.return = $r.result.return
    return $entry
}

try {
    # 1. dataset switch / restore (disk side only)
    if ($Restore) {
        $sw = & python tools/targetsv_gen/switch_dataset.py --restore | Out-String
        $report.steps.switch = ($sw | ConvertFrom-Json)
    } elseif ($Dataset) {
        $sw = & python tools/targetsv_gen/switch_dataset.py $Dataset | Out-String
        $report.steps.switch = ($sw | ConvertFrom-Json)
    }
    $meta = Get-Content (Join-Path $repo 'assets/target_sv/target_sv_point_cloud.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $report.generator = $meta.generator
    $report.non_empty_voxel_count = $meta.non_empty_voxel_count

    # 2. single instance: close existing MeshFill editors, clear the lock, re-check right before launch
    $killed = Stop-MeshFillEditors
    Start-Sleep -Seconds 2
    if (Test-Path $lock) { Remove-Item $lock -Force -ErrorAction SilentlyContinue }
    $killed += Stop-MeshFillEditors
    $report.steps.killed_before_launch = $killed

    # 3. fresh -e launch
    $launchSw = [System.Diagnostics.Stopwatch]::StartNew()
    $proc = Start-Process -FilePath $godot -ArgumentList @('--path', $repo, '-e', '--rendering-driver', 'vulkan') `
        -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog -PassThru
    $report.steps.editor_pid = $proc.Id

    # 4. wait for the bridge
    $pingOk = $false
    $deadline = (Get-Date).AddSeconds($PingTimeoutSec)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 3
        if ($proc.HasExited) { break }
        $r = Invoke-Bridge 'ping' '{}'
        if ($r -and $r.result -and $r.result.status -eq 'ok') { $pingOk = $true; break }
    }
    $report.steps.bridge_up_seconds = [math]::Round($launchSw.Elapsed.TotalSeconds, 1)
    $report.steps.editor_exited_early = [bool]$proc.HasExited
    if (-not $pingOk) { throw "bridge did not answer ping within $PingTimeoutSec s" }
    Start-Sleep -Seconds $SettleSec

    # 5. make sure the placement scene is the edited scene
    $open = Invoke-Bridge 'get_open_scene' '{}'
    $current = if ($open -and $open.result) { $open.result.scene } else { $null }
    if ($current -ne $scenePath) {
        $o = Invoke-Bridge 'open_scene' ('{"path":"' + $scenePath + '"}')
        Start-Sleep -Seconds 6
        $open = Invoke-Bridge 'get_open_scene' '{}'
        $current = if ($open -and $open.result) { $open.result.scene } else { $null }
    }
    $report.steps.open_scene = $current
    if ($current -ne $scenePath) { throw "placement scene not open: $current" }

    if ($Eval) {
        # which height map the Terrain was rebuilt from (or why it fell back to the reference mesh)
        $tr = Invoke-Bridge 'call_method' '{"path":"DemoSetup/Terrain","method":"terrain_report"}'
        $report.steps.terrain = if ($tr -and $tr.result) { $tr.result.return } else { "no response" }
        $report.terrain_source = if ($tr -and $tr.result) { [regex]::Match([string]$tr.result.return, '"source"\s*:\s*"([^"]*)"').Groups[1].Value } else { $null }
        $report.terrain_fallback = if ($tr -and $tr.result) { ([string]$tr.result.return) -match '"fallback"\s*:\s*true' } else { $null }
        if ($OrientationCheck) {
            $oc = Invoke-Bridge 'call_method' ('{"path":"DemoSetup/Terrain","method":"compare_with_reference","args":["' + $OrientationCheck + '"]}')
            $report.steps.orientation_check = if ($oc -and $oc.result) { $oc.result.return } else { "no response" }
        }
    }

    # 6. bridge chain (no-arg or string-arg calls only; vector args cannot be marshalled)
    $report.steps.anchors = Invoke-SpaMethod '_generate_anchors_from_inspector' $null
    $report.steps.score = Invoke-SpaMethod '_score_from_inspector' $null
    $handoff = Invoke-SpaMethod 'get_fine_score_handoff' $null
    $report.steps.handoff = $handoff
    $report.live_anchor_count = Get-IntField $handoff.return 'live_anchor_count'
    $place = Invoke-SpaMethod '_run_placement_step' '["Place"]'
    if ($place.error -or ($null -eq $place.return)) {
        # StringName marshalling may fail; the inspector entry point takes no args
        $report.steps.place_fallback_reason = $place.error
        $place = Invoke-SpaMethod '_place_from_inspector' $null
    }
    $report.spawned = Get-IntField $place.return 'spawned'
    $report.place_ok = ($place.return -match '"ok"\s*:\s*true')
    # keep the report small: the stringified Place dictionary can run to tens of KB
    foreach ($entry in @($handoff, $place)) {
        if ($entry.return -is [string] -and $entry.return.Length -gt 1500) {
            $entry.return_length = $entry.return.Length
            $entry.return = $entry.return.Substring(0, 1500) + "..."
        }
    }
    $report.steps.place = $place

    # 7. screenshot of the 3D viewport. An idle, unfocused editor does not redraw on its own, so
    # the viewport texture can still hold the first frame after the scene switch (default camera,
    # no placed instances). Change the selection to force a redraw, then give it time to render.
    Invoke-Bridge 'select_node' '{"path":"SPA"}' | Out-Null
    Start-Sleep -Milliseconds 800
    Invoke-Bridge 'deselect_all' '{}' | Out-Null
    Start-Sleep -Seconds 2
    $shot = Invoke-Bridge 'screenshot' ('{"path":"res://' + $shotRel + '"}')
    $report.steps.screenshot = if ($shot -and $shot.result) { $shot.result } else { @{ error = "no response" } }

    if ($null -eq $report.live_anchor_count) { $report.failures += "live_anchor_count not found in handoff return" }
    if ($null -eq $report.spawned) { $report.failures += "spawned not found in place return" }
    $report.ok = ($report.failures.Count -eq 0)
} catch {
    $report.failures += $_.Exception.Message
    $report.ok = $false
} finally {
    # 8. close the editor (flushes its console log) unless asked to keep it
    if (-not $KeepOpen) {
        Stop-MeshFillEditors | Out-Null
        Start-Sleep -Seconds 3
        if (Test-Path $lock) { Remove-Item $lock -Force -ErrorAction SilentlyContinue }
    }
    $errLines = @()
    foreach ($f in @($stdoutLog, $stderrLog)) {
        if (Test-Path $f) {
            $errLines += (Select-String -Path $f -Pattern 'SCRIPT ERROR|ERROR:|USER ERROR|ERROR at' | ForEach-Object { $_.Line })
        }
    }
    $report.console_error_lines = @($errLines).Count
    $report.console_error_sample = @($errLines | Select-Object -First 8)
    $report.finished = (Get-Date).ToString("s")
    ($report | ConvertTo-Json -Depth 6) | Out-File -FilePath $reportPath -Encoding utf8
    ($report | ConvertTo-Json -Depth 6)
}
