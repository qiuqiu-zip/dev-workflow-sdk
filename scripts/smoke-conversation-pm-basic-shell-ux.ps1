$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$pythonResolver = Join-Path $scriptDir "resolve-python.ps1"
$runRoot = Join-Path $repoRoot ".awf-conversation-pm-basic-shell-check"
$sessionRoot = Join-Path $runRoot "sessions"
$goldenPath = Join-Path $repoRoot "tests\fixtures\conversation_pm_basic_shell_ux_golden.txt"

. $pythonResolver
$pythonInfo = Resolve-AgentWorkflowPython

if (Test-Path -LiteralPath $runRoot) {
    Remove-Item -LiteralPath $runRoot -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $runRoot | Out-Null

$hello = -join ([char[]](0x4F60, 0x597D))
$objectSpecificClarification = -join ([char[]](
    0x4F60, 0x60F3, 0x4F18, 0x5316, 0x4EC0, 0x4E48, 0x5BF9, 0x8C61
))

$chatInput = @"

$hello
nihao
help
clear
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
    "basic-shell",
    "--project-profile",
    "common-park",
    "--chat-input-file",
    $chatInputPath
)

$output = & $pythonInfo.Command @invokeArgs
if ($LASTEXITCODE -ne 0) {
    throw "conversation PM basic shell UX smoke failed"
}
$joinedOutput = $output -join "`n"

if (-not (Test-Path -LiteralPath $goldenPath)) {
    throw "conversation PM basic shell UX golden fixture missing: $goldenPath"
}
$goldenLines = Get-Content -LiteralPath $goldenPath -Encoding UTF8 |
    Where-Object { $_.Trim().Length -gt 0 }

foreach ($needle in $goldenLines) {
    if (-not $joinedOutput.Contains($needle)) {
        throw "conversation PM basic shell UX output missing: $needle"
    }
}

if ($joinedOutput.Contains($objectSpecificClarification)) {
    throw "conversation PM basic shell UX still uses object-specific clarification"
}
if ($joinedOutput -match "(?i)(api[_-]?key|access[_-]?token|refresh[_-]?token|cookie=|password=|secret=)") {
    throw "conversation PM basic shell UX output contains sensitive-looking text"
}

$taskDirs = Get-ChildItem -LiteralPath $runRoot -Directory |
    Where-Object { $_.Name -ne "sessions" }
if ($taskDirs.Count -ne 0) {
    throw "conversation PM basic shell UX should not create runs for shell/greeting smoke"
}

Write-Host "# Conversation PM basic shell UX"
Write-Host "- greeting: handled before PM intake"
Write-Host "- help: command list shown"
Write-Host "- clear: session-preserving message shown"
Write-Host "- run_created: false"
