param(
    [Parameter(Mandatory = $true)]
    [string]$Repo,

    [string]$Goal = "",

    [string]$CommanderModel = "",
    [string]$CodeModel = "",
    [string]$ReviewModel = "",
    [string]$Effort = "",
    [ValidateSet("auto", "economy", "balanced", "heavy")]
    [string]$Preset = "auto",
    [ValidateSet("blueprint", "single", "full_auto")]
    [string]$PhaseMode = "blueprint",
    [switch]$ResumeRun,
    [int]$MaxRounds = 3,
    [int]$MaxTasks = 8,
    [double]$Poll = 1.5,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $Repo -PathType Container)) {
    throw "Repository path does not exist or is not a directory: $Repo"
}

if (-not $ResumeRun -and [string]::IsNullOrWhiteSpace($Goal)) {
    throw "Goal must not be empty unless -ResumeRun is specified."
}

$ResolvedRepo = (Resolve-Path -LiteralPath $Repo).Path
$TeamRoot = $PSScriptRoot

function ConvertTo-PsLiteral {
    param([string]$Value)
    return "'" + $Value.Replace("'", "''") + "'"
}

function Resolve-ShellExe {
    $Pwsh = Get-Command pwsh -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $Pwsh -and (Test-Path -LiteralPath $Pwsh.Source -PathType Leaf)) {
        return $Pwsh.Source
    }
    $Ps51 = Get-Command powershell.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $Ps51 -and (Test-Path -LiteralPath $Ps51.Source -PathType Leaf)) {
        return $Ps51.Source
    }
    $Fallback = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    if (Test-Path -LiteralPath $Fallback -PathType Leaf) {
        return $Fallback
    }
    throw "Could not locate pwsh or powershell.exe."
}

function Resolve-PythonExe {
    $Candidates = Get-Command python -All -CommandType Application -ErrorAction SilentlyContinue
    foreach ($Cmd in $Candidates) {
        $Src = $Cmd.Source
        if (-not $Src) { continue }
        if ($Src -match "\\Microsoft\\WindowsApps\\") { continue }
        if (Test-Path -LiteralPath $Src -PathType Leaf) {
            return $Src
        }
    }
    $PyLauncher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $PyLauncher -and (Test-Path -LiteralPath $PyLauncher.Source -PathType Leaf)) {
        $Probe = & $PyLauncher.Source -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $Probe) {
            $Resolved = ([string]$Probe).Trim()
            if ($Resolved -and ($Resolved -notmatch "\\Microsoft\\WindowsApps\\") -and (Test-Path -LiteralPath $Resolved -PathType Leaf)) {
                return $Resolved
            }
        }
    }
    throw "Could not locate a real Python executable (excluded Microsoft\\WindowsApps stubs)."
}

function Resolve-WtExe {
    $WtCmd = Get-Command wt.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $WtCmd -and $WtCmd.Source) {
        return $WtCmd.Source
    }
    return (Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\wt.exe")
}

$ShellExe = Resolve-ShellExe
$PythonExe = Resolve-PythonExe
$WtExe = Resolve-WtExe

if (-not $DryRun -and -not (Test-Path -LiteralPath $WtExe)) {
    throw "Windows Terminal executable not found: $WtExe"
}

$TeamDir = Join-Path $ResolvedRepo ".agent_team"
if (-not (Test-Path -LiteralPath $TeamDir -PathType Container)) {
    [void](New-Item -ItemType Directory -Path $TeamDir -Force)
}
$GoalFile = Join-Path $TeamDir "goal.txt"
$PassGoalFile = $false
if (-not [string]::IsNullOrWhiteSpace($Goal)) {
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($GoalFile, $Goal, $Utf8NoBom)
    $PassGoalFile = $true
} elseif (Test-Path -LiteralPath $GoalFile -PathType Leaf) {
    $PassGoalFile = $true
}

$WtDir = if ($ResolvedRepo.Length -gt 3) { $ResolvedRepo.TrimEnd('\') } else { $ResolvedRepo }
$CommanderPy = Join-Path $TeamRoot "commander.py"
$WorkerPy = Join-Path $TeamRoot "worker.py"

$CommanderParts = @(
    "&", (ConvertTo-PsLiteral $PythonExe),
    (ConvertTo-PsLiteral $CommanderPy),
    "--repo", (ConvertTo-PsLiteral $ResolvedRepo)
)
if ($PassGoalFile) {
    $CommanderParts += @("--goal-file", (ConvertTo-PsLiteral $GoalFile))
}
$CommanderParts += @(
    "--preset", (ConvertTo-PsLiteral $Preset),
    "--phase-mode", (ConvertTo-PsLiteral $PhaseMode),
    "--max-rounds", "$MaxRounds",
    "--max-tasks", "$MaxTasks",
    "--poll", "$Poll"
)
if ($ResumeRun) {
    $CommanderParts += "--resume-run"
}
if ($CommanderModel) {
    $CommanderParts += @("--model", (ConvertTo-PsLiteral $CommanderModel))
}
if ($Effort) {
    $CommanderParts += @("--effort", (ConvertTo-PsLiteral $Effort))
}

$CodeParts = @(
    "&", (ConvertTo-PsLiteral $PythonExe),
    (ConvertTo-PsLiteral $WorkerPy),
    "--repo", (ConvertTo-PsLiteral $ResolvedRepo),
    "--role", "code",
    "--poll", "$Poll"
)
if ($CodeModel) {
    $CodeParts += @("--model", (ConvertTo-PsLiteral $CodeModel))
}
if ($Effort) {
    $CodeParts += @("--effort", (ConvertTo-PsLiteral $Effort))
}

$ReviewParts = @(
    "&", (ConvertTo-PsLiteral $PythonExe),
    (ConvertTo-PsLiteral $WorkerPy),
    "--repo", (ConvertTo-PsLiteral $ResolvedRepo),
    "--role", "review",
    "--poll", "$Poll"
)
if ($ReviewModel) {
    $ReviewParts += @("--model", (ConvertTo-PsLiteral $ReviewModel))
}
if ($Effort) {
    $ReviewParts += @("--effort", (ConvertTo-PsLiteral $Effort))
}

$CommanderCmd = $CommanderParts -join " "
$CodeCmd = $CodeParts -join " "
$ReviewCmd = $ReviewParts -join " "

$Pane1 = "new-tab -d `"$WtDir`" --title `"Commander`" -- `"$ShellExe`" -NoProfile -NoExit -Command `"$CommanderCmd`""
$Pane2 = "split-pane -V -d `"$WtDir`" --title `"Worker-Code`" -- `"$ShellExe`" -NoProfile -NoExit -Command `"$CodeCmd`""
$Pane3 = "split-pane -H -d `"$WtDir`" --title `"Worker-Review`" -- `"$ShellExe`" -NoProfile -NoExit -Command `"$ReviewCmd`""
$WtArgLine = $Pane1 + " ; " + $Pane2 + " ; " + $Pane3

Write-Output "SHELL=$ShellExe | PYTHON=$PythonExe | PRESET=$Preset | PHASE_MODE=$PhaseMode | RESUME_RUN=$($ResumeRun.IsPresent)"
Write-Output "REPO=$ResolvedRepo | GOAL_FILE=$GoalFile"

if ($DryRun) {
    Write-Output "DRYRUN_WT_CMD=$WtExe $WtArgLine"
    exit 0
}

$Proc = Start-Process -FilePath $WtExe -ArgumentList $WtArgLine -PassThru -ErrorAction Stop
if ($null -eq $Proc) {
    throw "Failed to start wt.exe (Start-Process returned null)."
}
Start-Sleep -Milliseconds 300
if ($Proc.HasExited -and $Proc.ExitCode -ne 0) {
    throw "wt.exe exited immediately with code $($Proc.ExitCode)."
}
Write-Output "LAUNCHED_WT_PID=$($Proc.Id) | STATUS=OK"
