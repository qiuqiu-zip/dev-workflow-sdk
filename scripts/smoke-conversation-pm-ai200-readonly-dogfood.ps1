$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$pythonResolver = Join-Path $scriptDir "resolve-python.ps1"
$runRoot = Join-Path $repoRoot ".awf-ai200-readonly-dogfood-check"
$sessionRoot = Join-Path $runRoot "sessions"

. $pythonResolver
$pythonInfo = Resolve-AgentWorkflowPython

if (Test-Path -LiteralPath $runRoot) {
    Remove-Item -LiteralPath $runRoot -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $runRoot | Out-Null

$preflightArgs = @()
if ($pythonInfo.Source -eq "py") {
    $preflightArgs += "-3"
}
$preflightArgs += @(
    "-m",
    "agent_workflow_sdk.cli",
    "requirement-workflow-preflight",
    "--root",
    (Join-Path $runRoot "preflight")
)
$preflightOutput = & $pythonInfo.Command @preflightArgs
if ($LASTEXITCODE -ne 0) {
    throw "AI-200 dogfood preflight command failed"
}
if (-not (($preflightOutput -join "`n").Contains("readiness_status: READY_FOR_REAL_READONLY_DOGFOOD"))) {
    throw "AI-200 dogfood preflight did not reach READY_FOR_REAL_READONLY_DOGFOOD"
}

$requirementPrefix = -join ([char[]](
    0x9700, 0x6C42, 0x003A, 0x0020, 0x0041, 0x0049, 0x002D, 0x0032, 0x0030, 0x0030,
    0x0020, 0x0052, 0x0054, 0x004D, 0x0053, 0x0020, 0x0043, 0x004F, 0x0053, 0x0043,
    0x004F, 0x0020, 0x8231, 0x5355, 0x5BFC, 0x5165, 0x5305, 0x88C5, 0x8BF4, 0x660E,
    0x590D, 0x6570, 0x6620, 0x5C04, 0x003B, 0x0020
))
$goal = -join ([char[]](
    0x76EE, 0x6807, 0x003A, 0x0020, 0x53EA, 0x8BFB, 0x5206, 0x6790,
    0x4EE3, 0x7801, 0x5DEE, 0x5F02, 0x548C, 0x6700, 0x5C0F, 0x6539,
    0x9020, 0x65B9, 0x6848, 0xFF0C, 0x4E0D, 0x6267, 0x884C, 0x0020
))
$requirement = $requirementPrefix + "Linear: https://linear.app/cstarnext/issue/AI-200/rtmscosco%E8%88%B1%E5%8D%95%E5%AF%BC%E5%85%A5%E5%8C%85%E8%A3%85%E8%AF%B4%E6%98%8E%E5%A4%8D%E6%95%B0%E6%98%A0%E5%B0%84; " + $goal + "workspace_write"
$followup = -join ([char[]](
    0x8FD9, 0x4E2A, 0x9700, 0x6C42, 0x9700, 0x8981, 0x5982, 0x4F55, 0x5F00,
    0x53D1, 0xFF0C, 0x600E, 0x4E48, 0x6539, 0x5462, 0xFF1F
))
$secondFollowup = -join ([char[]](
    0x6700, 0x5C0F, 0x6539, 0x8981, 0x52A8, 0x54EA, 0x4E9B,
    0x6587, 0x4EF6, 0xFF1F
))

$chatInput = @"
$requirement
$followup
$secondFollowup
exit
"@
$chatInputPath = Join-Path $runRoot "chat-input.txt"
[System.IO.File]::WriteAllText(
    $chatInputPath,
    $chatInput,
    [System.Text.UTF8Encoding]::new($false)
)

$chatArgs = @()
if ($pythonInfo.Source -eq "py") {
    $chatArgs += "-3"
}
$chatArgs += @(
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
    "ai200-dogfood",
    "--project-profile",
    "common-park",
    "--chat-input-file",
    $chatInputPath
)
$output = & $pythonInfo.Command @chatArgs
if ($LASTEXITCODE -ne 0) {
    throw "AI-200 readonly dogfood chat failed"
}
$joinedOutput = $output -join "`n"
$required = @(
    "AI-200",
    "RtmsOrderHeaderServiceImpl",
    "RtmsSmpShippingBillServiceImpl",
    "cosco_package_unit_export",
    "findCoscoPackageUnitMappings",
    "formatCoscoPackage"
)
foreach ($needle in $required) {
    if (-not $joinedOutput.Contains($needle)) {
        throw "AI-200 readonly dogfood output missing: $needle"
    }
}
if ($joinedOutput.Contains("Answer backend (fake test-only):")) {
    throw "AI-200 readonly dogfood incorrectly used ordinary answer backend"
}
if ($joinedOutput.Contains("followup_router_used=true")) {
    throw "AI-200 readonly dogfood leaked debug field dump"
}
if ($joinedOutput.Contains("linear_fetch_status:") -or $joinedOutput.Contains("resolved_workspace_root:") -or $joinedOutput.Contains("profile_kind:")) {
    throw "AI-200 readonly dogfood leaked metadata fields"
}

$sessionFile = Join-Path $sessionRoot "ai200-dogfood.json"
$session = Get-Content -LiteralPath $sessionFile -Raw -Encoding UTF8 | ConvertFrom-Json
if ($session.current_requirement_issue_id -ne "AI-200") {
    throw "AI-200 readonly dogfood did not capture issue id"
}
if (-not $session.current_requirement_title) {
    throw "AI-200 readonly dogfood did not capture requirement title"
}
if (-not $session.current_run_root) {
    throw "AI-200 readonly dogfood did not capture current_run_root"
}
if ($session.last_answer_backend -ne "requirement_followup") {
    throw "AI-200 readonly dogfood did not keep requirement follow-up backend"
}
if ($session.last_answer_metadata.inspected_files_summary_present -ne $true) {
    throw "AI-200 readonly dogfood missing inspected_files_summary metadata"
}
if ($session.last_answer_metadata.product_answer_card_present -ne $true) {
    throw "AI-200 readonly dogfood did not produce product answer card"
}
if ($session.last_answer_metadata.debug_field_dump_hidden -ne $true) {
    throw "AI-200 readonly dogfood did not hide debug field dump"
}
if ($session.last_answer_metadata.linear_fetch_status -ne "provided_content") {
    throw "AI-200 readonly dogfood did not record provided-content fetch status"
}
if ($session.last_answer_metadata.inspected_files_count -lt 1) {
    throw "AI-200 readonly dogfood did not inspect relevant files"
}
if ($session.workspace_write_performed -ne $false) {
    throw "AI-200 readonly dogfood should not perform workspace_write"
}

Write-Host "# AI-200 Conversation PM readonly dogfood"
Write-Host "- preflight_readiness_status: READY_FOR_REAL_READONLY_DOGFOOD"
Write-Host "- issue_id: $($session.current_requirement_issue_id)"
Write-Host "- followup_router_used: true"
Write-Host "- second_followup_context_preserved: true"
Write-Host "- inspected_files_count: $($session.last_answer_metadata.inspected_files_count)"
Write-Host "- workspace_write_performed=false"
