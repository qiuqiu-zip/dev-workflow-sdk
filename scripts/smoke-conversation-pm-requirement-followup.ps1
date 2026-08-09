$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$pythonResolver = Join-Path $scriptDir "resolve-python.ps1"
$runRoot = Join-Path $repoRoot ".awf-conversation-pm-requirement-followup-check"
$sessionRoot = Join-Path $runRoot "sessions"

. $pythonResolver
$pythonInfo = Resolve-AgentWorkflowPython

if (Test-Path -LiteralPath $runRoot) {
    Remove-Item -LiteralPath $runRoot -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $runRoot | Out-Null

$requirement = -join ([char[]](
    0x9700, 0x6C42, 0x003A, 0x0020, 0x0041, 0x0049, 0x002D, 0x0032, 0x0030, 0x0030,
    0x0020, 0x0043, 0x004F, 0x0053, 0x0043, 0x004F, 0x0020, 0x8231, 0x5355,
    0x5BFC, 0x5165, 0x5305, 0x88C5, 0x8BF4, 0x660E, 0x590D, 0x6570, 0x6620,
    0x5C04, 0x003B, 0x0020, 0x76EE, 0x6807, 0x003A, 0x0020, 0x627E, 0x51FA,
    0x4EE3, 0x7801, 0x5DEE, 0x5F02, 0x5E76, 0x7ED9, 0x51FA, 0x6700, 0x5C0F,
    0x6539, 0x9020, 0x65B9, 0x6848
))
$followup = -join ([char[]](
    0x8FD9, 0x4E2A, 0x9700, 0x6C42, 0x9700, 0x8981, 0x5982, 0x4F55, 0x5F00,
    0x53D1, 0xFF0C, 0x600E, 0x4E48, 0x6539, 0x5462, 0xFF1F
))

$chatInput = @"
$requirement
$followup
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
    "--chat-backend",
    "fake",
    "--run-root",
    $runRoot,
    "--session-root",
    $sessionRoot,
    "--session-id",
    "requirement-followup",
    "--project-profile",
    "common-park",
    "--chat-input-file",
    $chatInputPath
)

$output = & $pythonInfo.Command @invokeArgs
if ($LASTEXITCODE -ne 0) {
    throw "conversation PM requirement follow-up smoke failed"
}
$joinedOutput = $output -join "`n"

$required = @(
    "Requirement context captured.",
    "AI-200 requirement answer card",
    "Requirement summary:",
    "Context confirmation:",
    "Current behavior:",
    "Expected behavior:",
    "Gaps / differences:",
    "Minimal change plan:",
    "Tests / risks:",
    "workspace_write_performed=false"
)
foreach ($needle in $required) {
    if (-not $joinedOutput.Contains($needle)) {
        throw "conversation PM requirement follow-up output missing: $needle"
    }
}
if ($joinedOutput.Contains("Answer backend (fake test-only):")) {
    throw "requirement follow-up incorrectly used fake answer backend"
}
if ($joinedOutput.Contains("followup_router_used=true")) {
    throw "requirement follow-up leaked debug field dump"
}

$sessionFile = Join-Path $sessionRoot "requirement-followup.json"
$session = Get-Content -LiteralPath $sessionFile -Raw -Encoding UTF8 | ConvertFrom-Json
if ($session.last_answer_backend -ne "requirement_followup") {
    throw "requirement follow-up session did not record requirement_followup backend"
}
if ($session.last_answer_metadata.followup_router_used -ne $true) {
    throw "requirement follow-up metadata missing followup_router_used"
}
if ($session.last_answer_metadata.general_answer_backend_used -ne $false) {
    throw "requirement follow-up unexpectedly used general answer backend"
}
if ($session.last_answer_metadata.minimal_change_plan_present -ne $true) {
    throw "requirement follow-up metadata missing minimal_change_plan_present"
}
if ($session.last_answer_metadata.change_plan_used -ne $true) {
    throw "requirement follow-up did not use a change_plan"
}
if ($session.last_answer_metadata.memory_pack_used -ne $true) {
    throw "requirement follow-up did not use memory_pack evidence"
}
if (-not $session.last_answer_metadata.memory_pack_reason) {
    throw "requirement follow-up metadata missing memory_pack_reason"
}
if ($session.last_answer_metadata.memory_summary_count -lt 1) {
    throw "requirement follow-up metadata missing memory summaries"
}
if ($session.last_answer_metadata.debug_field_dump_hidden -ne $true) {
    throw "requirement follow-up did not hide debug field dump"
}
if ($session.last_answer_metadata.product_answer_card_present -ne $true) {
    throw "requirement follow-up did not produce product answer card"
}
if ($session.last_answer_metadata.inspected_files_count -lt 1) {
    throw "requirement follow-up did not record inspected files"
}
if ($session.workspace_write_performed -ne $false) {
    throw "requirement follow-up should not perform workspace_write"
}

Write-Host "# Conversation PM requirement follow-up"
Write-Host "- followup_router_used: true"
Write-Host "- general_answer_backend_used: false"
Write-Host "- generic_template_used: false"
Write-Host "- requirement_snapshot_used: true"
Write-Host "- memory_pack_used: $($session.last_answer_metadata.memory_pack_used)"
Write-Host "- memory_pack_reason: $($session.last_answer_metadata.memory_pack_reason)"
Write-Host "- memory_summary_count: $($session.last_answer_metadata.memory_summary_count)"
Write-Host "- code_investigation_used: $($session.last_answer_metadata.code_investigation_used)"
Write-Host "- change_plan_used: $($session.last_answer_metadata.change_plan_used)"
Write-Host "- change_plan_blocked_reason: $($session.last_answer_metadata.change_plan_blocked_reason)"
Write-Host "- inspected_files_relevant_to_requirement: $($session.last_answer_metadata.inspected_files_relevant_to_requirement)"
Write-Host "- inspected_files_count: $($session.last_answer_metadata.inspected_files_count)"
Write-Host "- inspected_files: $($session.last_answer_metadata.inspected_files -join ', ')"
Write-Host "- minimal_change_plan_present: true"
Write-Host "- workspace_write_performed=false"
