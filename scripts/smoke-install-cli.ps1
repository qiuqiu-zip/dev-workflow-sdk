$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir
$SmokeRoot = Join-Path $ProjectRoot ".tmp\install-smoke"
$SmokeVenv = Join-Path $SmokeRoot "venv"
$SmokePython = Join-Path $SmokeVenv "Scripts\python.exe"
$SmokeCli = Join-Path $SmokeVenv "Scripts\agent-workflow.exe"
$RunRoot = Join-Path $SmokeRoot "run"
$TaskId = "install-smoke"

Set-Location $ProjectRoot

if (Test-Path -LiteralPath $SmokeRoot) {
    Remove-Item -LiteralPath $SmokeRoot -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $SmokeRoot | Out-Null

$BasePython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $BasePython)) {
    $BasePython = "python"
}

& $BasePython -m venv $SmokeVenv
if ($LASTEXITCODE -ne 0) {
    throw "failed to create smoke venv"
}

& $SmokePython -m pip install --no-deps -e .
if ($LASTEXITCODE -ne 0) {
    throw "editable install failed"
}

& $SmokeCli --help | Out-Null
& $SmokeCli start --help | Out-Null
& $SmokeCli status --help | Out-Null
& $SmokeCli artifacts --help | Out-Null
& $SmokeCli approve --help | Out-Null
& $SmokeCli resume --help | Out-Null
& $SmokePython -m agent_workflow_sdk --help | Out-Null
& $SmokePython -m agent_workflow_sdk.cli --help | Out-Null

& $SmokeCli start `
    --file "examples\pm_intake_requirement.md" `
    --project-profile "common-park" `
    --task-id $TaskId `
    --run-root $RunRoot | Out-Null

& $SmokeCli status --run-root $RunRoot --task-id $TaskId | Out-Null
& $SmokeCli artifacts --run-root $RunRoot --task-id $TaskId --name requirement_intake_result | Out-Null
& $SmokeCli approve --run-root $RunRoot --task-id $TaskId --decision approve | Out-Null
& $SmokeCli resume --run-root $RunRoot --task-id $TaskId --json | Out-Null
& $SmokeCli status --run-root $RunRoot --task-id $TaskId | Out-Null

Write-Host "Install CLI smoke completed with repo-local venv: $SmokeVenv"
