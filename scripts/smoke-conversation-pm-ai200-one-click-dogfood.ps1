$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$agentWorkflowExe = Join-Path $repoRoot ".venv\Scripts\agent-workflow.exe"

if (-not (Test-Path -LiteralPath $agentWorkflowExe)) {
    throw "agent-workflow.exe not found: $agentWorkflowExe"
}

$previousPythonUtf8 = $env:PYTHONUTF8
$previousPythonIoEncoding = $env:PYTHONIOENCODING
$previousOutputEncoding = [Console]::OutputEncoding
$previousInputEncoding = [Console]::InputEncoding
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)

$timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$runRoot = Join-Path $repoRoot ".awf-oneclick-dogfood\ai200-$timestamp"
$sessionRoot = Join-Path $runRoot "sessions"
$sessionId = "ai200-one-click-$timestamp"
$chatInputPath = Join-Path $runRoot "chat-input.txt"
$rawTranscriptPath = Join-Path $runRoot "raw-transcript.txt"
$sanitizedTranscriptPath = Join-Path $runRoot "sanitized-transcript.txt"
$terminalEvidencePath = Join-Path $runRoot "terminal-evidence.txt"
$parsedResultPath = Join-Path $runRoot "parsed_result.json"
$summaryPath = Join-Path $runRoot "summary.md"

New-Item -ItemType Directory -Force -Path $runRoot | Out-Null
New-Item -ItemType Directory -Force -Path $sessionRoot | Out-Null

function New-TextFromCodePoints {
    param([Parameter(Mandatory = $true)][int[]] $CodePoints)
    return -join ($CodePoints | ForEach-Object { [string][char]$_ })
}

function Test-ContainsAny {
    param(
        [Parameter(Mandatory = $true)][string] $Text,
        [Parameter(Mandatory = $true)][string[]] $Needles
    )
    foreach ($needle in $Needles) {
        if ($Text.Contains($needle)) {
            return $true
        }
    }
    return $false
}

function ConvertTo-BoolText {
    param([object] $Value)
    if ($Value -eq $true) { return "true" }
    if ($Value -eq $false) { return "false" }
    if ($null -eq $Value) { return "" }
    return [string]$Value
}

$linearKeyAvailable = -not [string]::IsNullOrWhiteSpace($env:LINEAR_API_KEY)
$url = "https://linear.app/cstarnext/issue/AI-200/rtmscosco%E8%88%B1%E5%8D%95%E5%AF%BC%E5%85%A5%E5%8C%85%E8%A3%85%E8%AF%B4%E6%98%8E%E5%A4%8D%E6%95%B0%E6%98%A0%E5%B0%84"
$helloInput = New-TextFromCodePoints @(0x4F60, 0x597D)
$capabilityInput = New-TextFromCodePoints @(0x4F60, 0x80FD, 0x505A, 0x4EC0, 0x4E48)
$howToDevelopInput = New-TextFromCodePoints @(
    0x8FD9, 0x4E2A, 0x9700, 0x6C42, 0x9700, 0x8981, 0x5982, 0x4F55, 0x5F00,
    0x53D1, 0xFF0C, 0x600E, 0x4E48, 0x6539, 0x5462, 0xFF1F
)
$minimalFilesInput = New-TextFromCodePoints @(
    0x6700, 0x5C0F, 0x6539, 0x8981, 0x52A8, 0x54EA, 0x4E9B,
    0x6587, 0x4EF6, 0xFF1F
)

$chatLines = @(
    $helloInput,
    $capabilityInput,
    $url,
    $url,
    $howToDevelopInput,
    $minimalFilesInput,
    "exit"
)
[System.IO.File]::WriteAllText(
    $chatInputPath,
    ($chatLines -join "`n"),
    [System.Text.UTF8Encoding]::new($false)
)

$commandLine = "$agentWorkflowExe chat --chat-backend codex --chat-input-file $chatInputPath --session-id $sessionId --session-root $sessionRoot --run-root $runRoot"
$exitCode = 0
$outputLines = @()
try {
    $outputLines = & $agentWorkflowExe chat `
        --chat-backend codex `
        --chat-input-file $chatInputPath `
        --session-id $sessionId `
        --session-root $sessionRoot `
        --run-root $runRoot `
        --project-profile common-park 2>&1
    $exitCode = $LASTEXITCODE
} catch {
    $exitCode = 1
    $outputLines = @($outputLines) + @($_.Exception.Message)
} finally {
    $env:PYTHONUTF8 = $previousPythonUtf8
    $env:PYTHONIOENCODING = $previousPythonIoEncoding
    [Console]::OutputEncoding = $previousOutputEncoding
    [Console]::InputEncoding = $previousInputEncoding
}

$rawTranscript = ($outputLines | ForEach-Object { "$_" }) -join "`n"
[System.IO.File]::WriteAllText(
    $rawTranscriptPath,
    $rawTranscript,
    [System.Text.UTF8Encoding]::new($false)
)

$sanitizedTranscript = $rawTranscript
if ($linearKeyAvailable) {
    $sanitizedTranscript = $sanitizedTranscript -replace [regex]::Escape($env:LINEAR_API_KEY), "<LINEAR_API_KEY_REDACTED>"
}
[System.IO.File]::WriteAllText(
    $sanitizedTranscriptPath,
    $sanitizedTranscript,
    [System.Text.UTF8Encoding]::new($false)
)
[System.IO.File]::WriteAllText(
    $terminalEvidencePath,
    "COMMAND`n$commandLine`n`nTRANSCRIPT`n$sanitizedTranscript",
    [System.Text.UTF8Encoding]::new($false)
)

$sessionFile = Join-Path $sessionRoot "$sessionId.json"
$session = $null
if (Test-Path -LiteralPath $sessionFile) {
    $session = Get-Content -LiteralPath $sessionFile -Raw -Encoding UTF8 | ConvertFrom-Json
}

$metadata = $null
if ($null -ne $session -and $null -ne $session.last_answer_metadata) {
    $metadata = $session.last_answer_metadata
}

$linearFetchStatus = ""
if ($null -ne $metadata -and $metadata.linear_fetch_status) {
    $linearFetchStatus = [string]$metadata.linear_fetch_status
} elseif ($sanitizedTranscript.Contains("fetch_status=success")) {
    $linearFetchStatus = "success"
} elseif ($sanitizedTranscript.Contains("Linear requirement fetch blocked")) {
    $linearFetchStatus = "blocked_with_reason"
}

$linearFetchFailureReason = ""
if ($null -ne $metadata -and $metadata.failure_reason) {
    $linearFetchFailureReason = [string]$metadata.failure_reason
} elseif ($null -ne $session -and $session.linear_fetch_failure_reason) {
    $linearFetchFailureReason = [string]$session.linear_fetch_failure_reason
}

$issueId = ""
if ($null -ne $session -and $session.current_requirement_issue_id) {
    $issueId = [string]$session.current_requirement_issue_id
} elseif ($null -ne $metadata -and $metadata.issue_id) {
    $issueId = [string]$metadata.issue_id
}

$requirementTitle = ""
if ($null -ne $session -and $session.current_requirement_title) {
    $requirementTitle = [string]$session.current_requirement_title
} elseif ($null -ne $metadata -and $metadata.requirement_title) {
    $requirementTitle = [string]$metadata.requirement_title
}

$basicChatSection = $sanitizedTranscript
$urlIndex = $basicChatSection.IndexOf("https://linear.app/")
if ($urlIndex -gt 0) {
    $basicChatSection = $basicChatSection.Substring(0, $urlIndex)
}

$debugDumpNeedles = @(
    "followup_router_used=true",
    "duplicate_issue_detected=true",
    "duplicate_task_created=false",
    "resolved_workspace_root:",
    "profile_kind:",
    "linear_fetch_status:",
    "blocked_no_fake_plan=true"
)
$mojibakeNeedles = @(
    [string][char]0xFFFD,
    ([string][char]0x00E6 + [string][char]0x00B5),
    ([string][char]0x00E7 + [string][char]0x008A),
    ([string][char]0x9352),
    ([string][char]0x95BF),
    ([string][char]0x93C4),
    ([string][char]0x8930)
)

$tracebackPresent = $sanitizedTranscript.Contains("Traceback")
$encodingOk = -not (Test-ContainsAny -Text $sanitizedTranscript -Needles $mojibakeNeedles)
$basicChatOk = $exitCode -eq 0 -and
    $sanitizedTranscript.Contains("Chat session ended safely.") -and
    -not $basicChatSection.Contains("Clarification needed")
$linearFetchAttempted = $sanitizedTranscript.Contains("fetch_attempted=true") -or
    ($null -ne $metadata -and $metadata.fetch_attempted -eq $true) -or
    ($linearFetchStatus -in @("success", "provided_content", "blocked_with_reason"))
$requirementTitleIsNotUrl = -not [string]::IsNullOrWhiteSpace($requirementTitle) -and
    -not $requirementTitle.StartsWith("http")
$duplicateIssueDetected = $null -ne $session -and $session.duplicate_issue_detected -eq $true
$duplicateTaskCreated = $null -ne $session -and $session.duplicate_task_created -eq $true
$followupRouterUsed = $null -ne $metadata -and $metadata.followup_router_used -eq $true
$ordinaryBackendUsedForFollowup = $null -ne $metadata -and $metadata.general_answer_backend_used -eq $true
$productAnswerCardPresent = ($null -ne $metadata -and $metadata.product_answer_card_present -eq $true) -or
    $sanitizedTranscript.Contains("AI-200 requirement answer card")
$currentBehaviorPresent = ($null -ne $metadata -and $metadata.current_behavior_present -eq $true) -or
    $sanitizedTranscript.Contains("Current behavior:")
$expectedBehaviorPresent = ($null -ne $metadata -and $metadata.expected_behavior_present -eq $true) -or
    $sanitizedTranscript.Contains("Expected behavior:")
$gapsPresent = ($null -ne $metadata -and $metadata.gaps_present -eq $true) -or
    $sanitizedTranscript.Contains("Gaps / differences:")
$minimalChangePlanPresent = ($null -ne $metadata -and $metadata.minimal_change_plan_present -eq $true) -or
    $sanitizedTranscript.Contains("Minimal change plan:")
$minimalFilesPresent = ($null -ne $metadata -and (
        $metadata.inspected_files_count -gt 0 -or
        $metadata.file_method_level_minimal_plan_present -eq $true
    )) -or $sanitizedTranscript.Contains("RtmsOrderHeaderServiceImpl")
$debugFieldDumpHidden = -not (Test-ContainsAny -Text $sanitizedTranscript -Needles $debugDumpNeedles)
$workspaceWritePerformed = $null -ne $session -and $session.workspace_write_performed -eq $true
$repeatedPromptNoise = $sanitizedTranscript.Contains("Please describe a readonly requirement")

$successFetch = $linearFetchStatus -in @("success", "provided_content")
$blockedFetch = $linearFetchStatus -in @("unavailable", "blocked_with_reason", "fetch_failed")
$finalVerdict = "FAIL"
if (
    $encodingOk -and
    $basicChatOk -and
    $linearFetchAttempted -and
    (($successFetch -and $productAnswerCardPresent -and $followupRouterUsed) -or ($blockedFetch -and -not $productAnswerCardPresent)) -and
    $duplicateIssueDetected -and
    -not $duplicateTaskCreated -and
    -not $ordinaryBackendUsedForFollowup -and
    $debugFieldDumpHidden -and
    -not $tracebackPresent -and
    -not $workspaceWritePerformed -and
    -not $repeatedPromptNoise
) {
    $finalVerdict = "PASS"
}

$parsed = [ordered]@{
    command = $commandLine
    run_root = $runRoot
    session_id = $sessionId
    transcript_path = $rawTranscriptPath
    sanitized_transcript_path = $sanitizedTranscriptPath
    screenshot_path = $terminalEvidencePath
    terminal_evidence_path = $terminalEvidencePath
    parsed_result_path = $parsedResultPath
    summary_path = $summaryPath
    linear_key_available = $linearKeyAvailable
    encoding_ok = $encodingOk
    basic_chat_ok = $basicChatOk
    linear_fetch_attempted = $linearFetchAttempted
    linear_fetch_status = $linearFetchStatus
    linear_fetch_failure_reason = $linearFetchFailureReason
    issue_id = $issueId
    requirement_title_is_not_url = $requirementTitleIsNotUrl
    duplicate_issue_detected = $duplicateIssueDetected
    duplicate_task_created = $duplicateTaskCreated
    followup_router_used_or_inferred = $followupRouterUsed
    ordinary_answer_backend_used_for_followup = $ordinaryBackendUsedForFollowup
    product_answer_card_present = $productAnswerCardPresent
    current_behavior_present = $currentBehaviorPresent
    expected_behavior_present = $expectedBehaviorPresent
    gaps_present = $gapsPresent
    minimal_change_plan_present = $minimalChangePlanPresent
    minimal_files_present = $minimalFilesPresent
    debug_field_dump_hidden = $debugFieldDumpHidden
    workspace_write_performed = $workspaceWritePerformed
    traceback = $tracebackPresent
    repeated_prompt_noise = $repeatedPromptNoise
    exit_code = $exitCode
    final_verdict = $finalVerdict
}

$parsed | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $parsedResultPath -Encoding UTF8

$summaryLines = @(
    "# AI-200 one-click conversation dogfood",
    "",
    "- command: $commandLine",
    "- transcript_path: $rawTranscriptPath",
    "- sanitized_transcript_path: $sanitizedTranscriptPath",
    "- screenshot_path: $terminalEvidencePath",
    "- parsed_result_path: $parsedResultPath",
    "- encoding_ok: $(ConvertTo-BoolText $encodingOk)",
    "- linear_fetch_status: $linearFetchStatus",
    "- duplicate_task_created: $(ConvertTo-BoolText $duplicateTaskCreated)",
    "- product_answer_card_present: $(ConvertTo-BoolText $productAnswerCardPresent)",
    "- workspace_write_performed: $(ConvertTo-BoolText $workspaceWritePerformed)",
    "- traceback: $(ConvertTo-BoolText $tracebackPresent)",
    "- debug_field_dump_hidden: $(ConvertTo-BoolText $debugFieldDumpHidden)",
    "- final_verdict: $finalVerdict"
)
[System.IO.File]::WriteAllText(
    $summaryPath,
    ($summaryLines -join "`n"),
    [System.Text.UTF8Encoding]::new($false)
)

Write-Host "# AI-200 one-click conversation dogfood"
Write-Host "- command: $commandLine"
Write-Host "- transcript_path: $rawTranscriptPath"
Write-Host "- screenshot_path: $terminalEvidencePath"
Write-Host "- parsed_result_path: $parsedResultPath"
Write-Host "- final_verdict: $finalVerdict"
Write-Host "- encoding_ok: $encodingOk"
Write-Host "- linear_fetch_status: $linearFetchStatus"
Write-Host "- duplicate_task_created: $duplicateTaskCreated"
Write-Host "- product_answer_card_present: $productAnswerCardPresent"
Write-Host "- workspace_write_performed: $workspaceWritePerformed"
Write-Host "- traceback: $tracebackPresent"
Write-Host "- debug_field_dump_hidden: $debugFieldDumpHidden"

if ($finalVerdict -ne "PASS") {
    throw "AI-200 one-click dogfood failed; see $parsedResultPath"
}
