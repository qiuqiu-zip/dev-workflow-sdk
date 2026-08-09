$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$sourceSkill = Join-Path $repoRoot "skills\agent-workflow-sdk-interface"

if (-not (Test-Path -LiteralPath (Join-Path $sourceSkill "SKILL.md"))) {
    throw "repo skill source missing: $sourceSkill"
}

function Sync-SkillDirectory {
    param(
        [Parameter(Mandatory = $true)]
        [string] $DestinationRoot
    )

    $destination = Join-Path $DestinationRoot "agent-workflow-sdk-interface"
    New-Item -ItemType Directory -Force -Path $destination | Out-Null
    Copy-Item -LiteralPath (Join-Path $sourceSkill "SKILL.md") -Destination (Join-Path $destination "SKILL.md") -Force

    $sourceAgents = Join-Path $sourceSkill "agents"
    if (Test-Path -LiteralPath $sourceAgents) {
        $destinationAgents = Join-Path $destination "agents"
        New-Item -ItemType Directory -Force -Path $destinationAgents | Out-Null
        Copy-Item -LiteralPath (Join-Path $sourceAgents "*") -Destination $destinationAgents -Force
    }

    return $destination
}

$codexSkillsRoot = Join-Path $env:USERPROFILE ".codex\skills"
$codexDestination = Sync-SkillDirectory -DestinationRoot $codexSkillsRoot

$agentsDestination = ""
$agentsSkillsRoot = Join-Path $env:USERPROFILE ".agents\skills"
if (Test-Path -LiteralPath $agentsSkillsRoot) {
    $agentsDestination = Sync-SkillDirectory -DestinationRoot $agentsSkillsRoot
}

$skillHash = (Get-FileHash -LiteralPath (Join-Path $sourceSkill "SKILL.md") -Algorithm SHA256).Hash

Write-Host "# Agent Workflow SDK interface skill install"
Write-Host "- repo_skill_path: $sourceSkill"
Write-Host "- codex_skill_path: $codexDestination"
if ($agentsDestination) {
    Write-Host "- agents_skill_path: $agentsDestination"
} else {
    Write-Host "- agents_skill_path: skipped; .agents\\skills not present"
}
Write-Host "- skill_sha256: $skillHash"
Write-Host "- copied_env: false"
Write-Host "- copied_credentials: false"
