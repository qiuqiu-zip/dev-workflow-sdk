$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$pythonResolver = Join-Path $scriptDir "resolve-python.ps1"
$runRoot = Join-Path $repoRoot ".awf-conversation-pm-requirement-preflight-check"

. $pythonResolver
$pythonInfo = Resolve-AgentWorkflowPython

if (Test-Path -LiteralPath $runRoot) {
    Remove-Item -LiteralPath $runRoot -Recurse -Force
}

$invokeArgs = @()
if ($pythonInfo.Source -eq "py") {
    $invokeArgs += "-3"
}
$invokeArgs += @(
    "-m",
    "agent_workflow_sdk.cli",
    "requirement-workflow-preflight",
    "--root",
    $runRoot
)

$output = & $pythonInfo.Command @invokeArgs
if ($LASTEXITCODE -ne 0) {
    throw "conversation PM requirement preflight positive fixture failed"
}
$joinedOutput = $output -join "`n"
$positiveRequired = @(
    "readiness_status: READY_FOR_REAL_READONLY_DOGFOOD",
    "missing_artifacts: none",
    "blockers: none",
    "memory_pack_used: true",
    "workspace_write_performed: false",
    "evidence_summary:"
)
foreach ($needle in $positiveRequired) {
    if (-not $joinedOutput.Contains($needle)) {
        throw "conversation PM requirement preflight output missing: $needle"
    }
}

$negativeCases = @(
    "no-memory",
    "irrelevant-file",
    "generic-plan",
    "missing-change-plan",
    "ordinary-chat-fallback"
)
foreach ($case in $negativeCases) {
    $caseArgs = @()
    if ($pythonInfo.Source -eq "py") {
        $caseArgs += "-3"
    }
    $caseArgs += @(
        "-m",
        "agent_workflow_sdk.cli",
        "requirement-workflow-preflight",
        "--negative-case",
        $case
    )
    $caseOutput = & $pythonInfo.Command @caseArgs
    if ($LASTEXITCODE -ne 0) {
        throw "conversation PM requirement preflight negative fixture failed: $case"
    }
    $caseJoined = $caseOutput -join "`n"
    if (-not $caseJoined.Contains("readiness_status: NOT_READY")) {
        throw "conversation PM requirement preflight negative fixture did not block: $case"
    }
}

Write-Host "# Conversation PM requirement workflow preflight"
Write-Host "- readiness_status: READY_FOR_REAL_READONLY_DOGFOOD"
Write-Host "- negative_cases: $($negativeCases -join ', ')"
Write-Host "- workspace_write_performed=false"
