$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$repoSkill = Join-Path $repoRoot "skills\agent-workflow-sdk-interface"
$repoSkillMd = Join-Path $repoSkill "SKILL.md"
$codexSkill = Join-Path $env:USERPROFILE ".codex\skills\agent-workflow-sdk-interface"
$agentsSkill = Join-Path $env:USERPROFILE ".agents\skills\agent-workflow-sdk-interface"

if (-not (Test-Path -LiteralPath $repoSkillMd)) {
    throw "repo skill file missing: $repoSkillMd"
}

$installScript = Join-Path $scriptDir "install-agent-workflow-sdk-skill.ps1"
try {
    & $installScript | Out-String | Write-Host
} catch {
    throw "skill install script failed"
}

$skillText = Get-Content -LiteralPath $repoSkillMd -Raw -Encoding UTF8
$agentWorkflowChinese = -join ([char[]](
    0x0041, 0x0067, 0x0065, 0x006E, 0x0074, 0x0020, 0x0057, 0x006F,
    0x0072, 0x006B, 0x0066, 0x006C, 0x006F, 0x0077, 0x0020, 0x0053,
    0x0044, 0x004B, 0x0020, 0x63A5, 0x53E3
))
$required = @(
    $agentWorkflowChinese,
    "C:\Users\admin\Documents\c-sdk",
    "smoke-conversation-pm-ai200-one-click-dogfood.ps1",
    "workspace_write",
    "LINEAR_API_KEY",
    "Linear Readonly Analysis",
    "Recent Result Summary"
)
foreach ($needle in $required) {
    if (-not $skillText.Contains($needle)) {
        throw "skill content missing required text: $needle"
    }
}

$forbiddenPatterns = @(
    "lin_api_[A-Za-z0-9]+",
    "cookie=",
    "access_token",
    "refresh_token",
    "password="
)
foreach ($pattern in $forbiddenPatterns) {
    if ($skillText -match $pattern) {
        throw "skill file contains forbidden credential-looking pattern: $pattern"
    }
}

if (-not (Test-Path -LiteralPath (Join-Path $codexSkill "SKILL.md"))) {
    throw "codex skill install missing"
}

$agentsInstalled = Test-Path -LiteralPath (Join-Path $agentsSkill "SKILL.md")
if ((Test-Path -LiteralPath (Join-Path $env:USERPROFILE ".agents\skills")) -and -not $agentsInstalled) {
    throw "agents skill root exists but skill was not installed"
}

Write-Host "# Agent Workflow SDK interface skill smoke"
Write-Host "- repo_skill_path: $repoSkill"
Write-Host "- codex_skill_path: $codexSkill"
Write-Host "- agents_skill_path: $(if ($agentsInstalled) { $agentsSkill } else { 'skipped' })"
Write-Host "- skill_file_exists: true"
Write-Host "- installed_to_codex: true"
Write-Host "- installed_to_agents: $agentsInstalled"
Write-Host "- no_credentials_in_skill: true"
