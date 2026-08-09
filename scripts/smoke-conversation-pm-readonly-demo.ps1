$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$pythonResolver = Join-Path $scriptDir "resolve-python.ps1"
$runRoot = Join-Path $repoRoot ".awf-conversation-pm-demo-check"
$sessionRoot = Join-Path $runRoot "sessions"
$goldenPath = Join-Path $repoRoot "tests\fixtures\conversation_pm_readonly_demo_golden.txt"

. $pythonResolver
$pythonInfo = Resolve-AgentWorkflowPython

if (Test-Path -LiteralPath $runRoot) {
    Remove-Item -LiteralPath $runRoot -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $runRoot | Out-Null

$chatInput = @"
Title: Conversation PM readonly dogfood; Problem: user needs a safe product-manager style readonly analysis; Expected effect: show task card, plan, approval safety summary, and no write; Acceptance: workspace_write_performed stays false
start
status
artifacts
approve
reject
status
exit
"@
$chatInputPath = Join-Path $runRoot "chat-input.txt"
[System.IO.File]::WriteAllText(
    $chatInputPath,
    $chatInput,
    [System.Text.UTF8Encoding]::new($false)
)

$invokeArgs = @()
if ($pythonInfo.Source -eq "py") {
    $invokeArgs += "-3"
}
$invokeArgs += @(
    "-m",
    "agent_workflow_sdk.cli",
    "chat",
    "--run-root",
    $runRoot,
    "--session-root",
    $sessionRoot,
    "--session-id",
    "readonly-demo",
    "--project-profile",
    "common-park",
    "--chat-input-file",
    $chatInputPath
)

$output = & $pythonInfo.Command @invokeArgs
if ($LASTEXITCODE -ne 0) {
    throw "conversation PM readonly demo chat failed"
}
$joinedOutput = $output -join "`n"
$normalizedOutput = $joinedOutput.Replace($runRoot, "<RUN_ROOT>").Replace($sessionRoot, "<SESSION_ROOT>")

$required = @(
    "readonly run",
    "Task card:",
    "current_stage/checkpoint: human_approval",
    "artifact_count:",
    "workspace_write_performed=false",
    "safety_state:",
    "approval_state:",
    "next_actions:",
    "change_plan:",
    "Approval safety summary:",
    "rejected"
)

foreach ($needle in $required) {
    if (-not $joinedOutput.Contains($needle)) {
        throw "conversation PM readonly demo task card field missing: $needle"
    }
}

if (-not (Test-Path -LiteralPath $goldenPath)) {
    throw "conversation PM readonly demo golden fixture missing: $goldenPath"
}
$goldenLines = Get-Content -LiteralPath $goldenPath -Encoding UTF8 |
    Where-Object { $_.Trim().Length -gt 0 }
foreach ($line in $goldenLines) {
    if (-not $normalizedOutput.Contains($line)) {
        throw "conversation PM readonly demo golden output missing sanitized line: $line"
    }
}

$sessionFile = Join-Path $sessionRoot "readonly-demo.json"
if (-not (Test-Path -LiteralPath $sessionFile)) {
    throw "conversation PM readonly demo did not write session file"
}
$session = Get-Content -LiteralPath $sessionFile -Raw -Encoding UTF8 | ConvertFrom-Json
if ($session.workspace_write_performed -ne $false) {
    throw "conversation PM readonly demo session recorded workspace_write_performed=true"
}
if (-not ($session.last_task_card_summary -like "*Task card:*")) {
    throw "conversation PM readonly demo did not persist task card summary"
}

if ($joinedOutput -match "Safe fixture flow approved and resumed") {
    throw "conversation PM readonly demo must not execute confirm safe execution"
}
if ($joinedOutput -match "(?i)(api[_-]?key|access[_-]?token|refresh[_-]?token|cookie=|password=|secret=)") {
    throw "conversation PM readonly demo output contains sensitive-looking text"
}

Write-Host "# Conversation PM readonly demo"
Write-Host "- run_root: $runRoot"
Write-Host "- session_root: $sessionRoot"
Write-Host "- workspace_write_performed=false"
Write-Host "- task_card: present"
Write-Host "- approval_safety_summary: present"
Write-Host "- rejected_without_resume: true"
