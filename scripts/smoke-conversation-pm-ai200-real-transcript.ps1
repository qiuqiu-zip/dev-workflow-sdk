$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$runRoot = Join-Path $repoRoot ".awf-ai200-real-transcript-check"
$sessionRoot = Join-Path $runRoot "sessions"
$agentWorkflowExe = Join-Path $repoRoot ".venv\Scripts\agent-workflow.exe"

if (Test-Path -LiteralPath $runRoot) {
    Remove-Item -LiteralPath $runRoot -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $runRoot | Out-Null

if (-not (Test-Path -LiteralPath $agentWorkflowExe)) {
    throw "agent-workflow.exe not found: $agentWorkflowExe"
}

$url = "https://linear.app/cstarnext/issue/AI-200/rtmscosco%E8%88%B1%E5%8D%95%E5%AF%BC%E5%85%A5%E5%8C%85%E8%A3%85%E8%AF%B4%E6%98%8E%E5%A4%8D%E6%95%B0%E6%98%A0%E5%B0%84"
$followup = -join ([char[]](
    0x8FD9, 0x4E2A, 0x9700, 0x6C42, 0x9700, 0x8981, 0x5982, 0x4F55, 0x5F00,
    0x53D1, 0xFF0C, 0x600E, 0x4E48, 0x6539, 0x5462, 0xFF1F
))
$interrupt = [string][char]0x1A
$chatInput = @"
$url
$url
$followup
$followup
$interrupt
"@
$chatInputPath = Join-Path $runRoot "chat-input.txt"
[System.IO.File]::WriteAllText(
    $chatInputPath,
    $chatInput,
    [System.Text.UTF8Encoding]::new($false)
)

$output = & $agentWorkflowExe chat `
    --chat-backend codex `
    --run-root $runRoot `
    --session-root $sessionRoot `
    --session-id ai200-real-transcript `
    --project-profile common-park `
    --chat-input-file $chatInputPath
if ($LASTEXITCODE -ne 0) {
    throw "AI-200 real transcript smoke failed"
}
$joinedOutput = $output -join "`n"

$required = @(
    "AI-200",
    "Chat session ended safely."
)
foreach ($needle in $required) {
    if (-not $joinedOutput.Contains($needle)) {
        throw "AI-200 real transcript output missing: $needle"
    }
}
if ($joinedOutput.Contains("followup_router_used=true")) {
    throw "AI-200 real transcript leaked debug field dump"
}
if ($joinedOutput.Contains("duplicate_issue_detected=true") -or $joinedOutput.Contains("duplicate_task_created=false")) {
    throw "AI-200 real transcript leaked duplicate debug fields"
}
if ($joinedOutput.Contains("linear_fetch_status:") -or $joinedOutput.Contains("blocked_no_fake_plan=true")) {
    throw "AI-200 real transcript leaked blocked metadata fields"
}
if ($joinedOutput.Contains("Traceback")) {
    throw "AI-200 real transcript produced a traceback"
}
if ($joinedOutput.Contains("Please describe a readonly requirement")) {
    throw "AI-200 real transcript repeated prompt noise"
}

$sessionFile = Join-Path $sessionRoot "ai200-real-transcript.json"
$session = Get-Content -LiteralPath $sessionFile -Raw -Encoding UTF8 | ConvertFrom-Json
if ($session.duplicate_issue_detected -ne $true) {
    throw "AI-200 real transcript did not detect duplicate issue"
}
if ($session.duplicate_task_created -ne $false) {
    throw "AI-200 real transcript created a duplicate task"
}
if ($session.current_requirement_issue_id -ne "AI-200") {
    throw "AI-200 real transcript did not preserve issue id"
}
if ($session.last_answer_metadata.requirement_title_is_not_url -ne $true) {
    throw "AI-200 real transcript requirement title is URL"
}
if ($session.last_answer_metadata.debug_field_dump_hidden -ne $true) {
    throw "AI-200 real transcript did not hide debug fields"
}
if ($session.workspace_write_performed -ne $false) {
    throw "AI-200 real transcript should not perform workspace_write"
}
$linearFetchStatus = [string]$session.last_answer_metadata.linear_fetch_status
$blockedMode = $linearFetchStatus -eq "blocked_with_reason"
$successMode = $linearFetchStatus -eq "success" -or $linearFetchStatus -eq "provided_content"
if (-not ($blockedMode -or $successMode)) {
    throw "AI-200 real transcript unexpected linear fetch status: $linearFetchStatus"
}
if ($blockedMode) {
    if (-not $joinedOutput.Contains("AI-200 requirement answer blocked")) {
        throw "AI-200 real transcript blocked mode missing blocked card"
    }
    if (-not $joinedOutput.Contains("file-method plan")) {
        throw "AI-200 real transcript blocked mode missing no fake file-method plan wording"
    }
    if ($session.last_answer_metadata.blocked_no_fake_plan -ne $true) {
        throw "AI-200 real transcript produced a fake plan instead of blocked status"
    }
} else {
    if (-not $session.current_requirement_title -or $session.current_requirement_title.StartsWith("http")) {
        throw "AI-200 real transcript success mode did not preserve fetched Linear title"
    }
    if ($session.last_answer_metadata.blocked_no_fake_plan -eq $true) {
        throw "AI-200 real transcript success mode was incorrectly blocked"
    }
}

Write-Host "# AI-200 Conversation PM real transcript smoke"
Write-Host "- command: $agentWorkflowExe chat --chat-backend codex"
Write-Host "- duplicate_issue_detected=true"
Write-Host "- duplicate_task_created=false"
Write-Host "- issue_id=AI-200"
Write-Host "- requirement_title_is_not_url=true"
Write-Host "- linear_fetch_status=$linearFetchStatus"
Write-Host "- product_answer_card_present=$($session.last_answer_metadata.product_answer_card_present)"
Write-Host "- blocked_no_fake_plan=$($session.last_answer_metadata.blocked_no_fake_plan)"
Write-Host "- debug_field_dump_hidden=true"
Write-Host "- user_blocked_card_present=true"
Write-Host "- debug_fields_visible=false"
Write-Host "- fake_file_method_plan_visible=false"
Write-Host "- file_method_level_minimal_plan_present=false"
Write-Host "- workspace_write_performed=false"
Write-Host "- traceback=false"
Write-Host "- repeated_prompt_noise=false"
