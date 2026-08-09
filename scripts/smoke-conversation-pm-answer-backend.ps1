$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$pythonResolver = Join-Path $scriptDir "resolve-python.ps1"
$runRoot = Join-Path $repoRoot ".awf-conversation-pm-answer-backend-check"
$sessionRoot = Join-Path $runRoot "sessions"

. $pythonResolver
$pythonInfo = Resolve-AgentWorkflowPython

if (Test-Path -LiteralPath $runRoot) {
    Remove-Item -LiteralPath $runRoot -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $runRoot | Out-Null

$tryIt = -join ([char[]](0x4F60, 0x8BD5, 0x8BD5))
$speakEnglish = -join ([char[]](0x8BF4, 0x82F1, 0x6587))
$speakChinese = -join ([char[]](0x8BF4, 0x4E2D, 0x6587))
$whatCanYouDo = -join ([char[]](0x4F60, 0x80FD, 0x505A, 0x4EC0, 0x4E48))
$annoyed = -join ([char[]](0x670D, 0x4E86))
$myProject = -join ([char[]](0x6211, 0x7684, 0x9879, 0x76EE))
$objectSpecific = -join ([char[]](
    0x4F60, 0x60F3, 0x4F18, 0x5316, 0x4EC0, 0x4E48, 0x5BF9, 0x8C61
))

$chatInput = @"
$tryIt
$speakEnglish
$speakChinese
$whatCanYouDo
$annoyed
66
$myProject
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
    "answer-backend",
    "--project-profile",
    "common-park",
    "--chat-input-file",
    $chatInputPath
)

$previousPythonIoEncoding = $env:PYTHONIOENCODING
$env:PYTHONIOENCODING = "utf-8"
try {
    $output = & $pythonInfo.Command @invokeArgs
} finally {
    $env:PYTHONIOENCODING = $previousPythonIoEncoding
}
if ($LASTEXITCODE -ne 0) {
    throw "conversation PM answer backend smoke failed"
}
$joinedOutput = $output -join "`n"

$answerCount = ([regex]::Matches($joinedOutput, "Answer backend \(fake test-only\):")).Count
if ($answerCount -lt 7) {
    throw "conversation PM answer backend did not answer general chat inputs"
}
if ($joinedOutput.Contains($objectSpecific)) {
    throw "conversation PM answer backend still uses object-specific clarification"
}

$taskDirs = Get-ChildItem -LiteralPath $runRoot -Directory |
    Where-Object { $_.Name -ne "sessions" }
if ($taskDirs.Count -ne 0) {
    throw "conversation PM answer backend smoke should not create runs"
}
$changePlans = Get-ChildItem -LiteralPath $runRoot -Recurse -Filter "*change_plan*.json" -ErrorAction SilentlyContinue
if ($changePlans.Count -ne 0) {
    throw "conversation PM answer backend smoke should not create change_plan artifacts"
}

$sessionFile = Join-Path $sessionRoot "answer-backend.json"
$session = Get-Content -LiteralPath $sessionFile -Raw -Encoding UTF8 | ConvertFrom-Json
if ($session.last_answer_backend -ne "fake") {
    throw "conversation PM answer backend session did not record fake backend"
}
if ($session.last_answer_summary -notlike "Answer backend (fake test-only):*") {
    throw "conversation PM answer backend session summary missing sanitized answer"
}
if ($session.last_answer_metadata.fake_backend_used -ne $true) {
    throw "conversation PM answer backend session metadata did not mark fake usage"
}
if ($session.last_answer_metadata.fallback_used -ne $false) {
    throw "conversation PM answer backend session metadata unexpectedly used fallback"
}

Write-Host "# Conversation PM answer backend"
Write-Host "- general_chat_answered: 7"
Write-Host "- backend: fake"
Write-Host "- run_created: false"
Write-Host "- change_plan_created: false"
