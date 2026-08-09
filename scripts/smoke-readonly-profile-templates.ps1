$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$ScriptDir = Join-Path $ProjectRoot "scripts"
$PythonResolver = Join-Path $ScriptDir "resolve-python.ps1"
$TemplatesDir = Join-Path $ProjectRoot "examples\project_profiles"
$RunRoot = Join-Path $ProjectRoot ".awf-readonly-profile-template-smoke"
$Registry = Join-Path $RunRoot "project-registry.json"
$FixtureRoot = Join-Path $RunRoot "fixtures"
$OldPythonPath = $env:PYTHONPATH

. $PythonResolver
$PythonInfo = Resolve-AgentWorkflowPython

function Invoke-AgentWorkflow {
    param(
        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]] $Arguments
    )
    $invokeArgs = @()
    if ($PythonInfo.Source -eq "py") {
        $invokeArgs += "-3"
    }
    $invokeArgs += @("-m", "agent_workflow_sdk.cli")
    $invokeArgs += $Arguments
    $output = & $PythonInfo.Command @invokeArgs 2>&1 | Out-String
    return [pscustomobject]@{
        Code = $LASTEXITCODE
        Output = $output
    }
}

function Assert-True {
    param(
        [bool] $Condition,
        [string] $Message
    )
    if (-not $Condition) {
        throw $Message
    }
}

function New-MarkerWorkspace {
    param(
        [string] $WorkspaceRoot,
        [string[]] $Markers
    )
    New-Item -ItemType Directory -Force -Path $WorkspaceRoot | Out-Null
    foreach ($marker in $Markers) {
        $target = Join-Path $WorkspaceRoot $marker
        if ($marker.EndsWith("/") -or $marker -in @("src", "src/main/java", "public/config")) {
            New-Item -ItemType Directory -Force -Path $target | Out-Null
        } else {
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
            Set-Content -LiteralPath $target -Value "readonly profile smoke marker" -Encoding UTF8
        }
    }
}

try {
    Set-Location $ProjectRoot
    if (Test-Path -LiteralPath $RunRoot) {
        Remove-Item -LiteralPath $RunRoot -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $FixtureRoot | Out-Null

    if ([string]::IsNullOrWhiteSpace($OldPythonPath)) {
        $env:PYTHONPATH = Join-Path $ProjectRoot "src"
    } else {
        $env:PYTHONPATH = "$(Join-Path $ProjectRoot "src")$([IO.Path]::PathSeparator)$OldPythonPath"
    }

    $templates = @(
        "rtms_like_readonly_profile.json",
        "tms_like_readonly_profile.json",
        "cstar_rtms_web_like_readonly_profile.json"
    )

    foreach ($templateName in $templates) {
        $templatePath = Join-Path $TemplatesDir $templateName
        $template = Get-Content -Raw -LiteralPath $templatePath | ConvertFrom-Json
        $workspaceRoot = Join-Path $FixtureRoot $template.project_id
        New-MarkerWorkspace -WorkspaceRoot $workspaceRoot -Markers $template.marker_requirements

        $bindResult = Invoke-AgentWorkflow project-registry-bind `
            --registry $Registry `
            --project-id $template.project_id `
            --workspace-id "$($template.project_id)-fixture-readonly" `
            --workspace-root $workspaceRoot `
            --readonly-profile `
            --project-kind $template.project_kind `
            --requirement-host "$($template.project_id).linear.example.test" `
            --requirement-path-prefix "/issue/"
        Assert-True ($bindResult.Code -eq 0) "project-registry-bind failed for $($template.project_id): $($bindResult.Output)"

        $showResult = Invoke-AgentWorkflow project-registry-show `
            --registry $Registry `
            --project-id $template.project_id `
            --json
        Assert-True ($showResult.Code -eq 0) "project-registry-show failed for $($template.project_id): $($showResult.Output)"
        $showJson = $showResult.Output | ConvertFrom-Json
        Assert-True ($showJson.safe_project_policy.safe_execution_enabled -eq $false) "show did not preserve safe_execution_enabled=false"
        Assert-True ($showJson.safe_project_policy.execution_mode -in @("blocked", "readonly")) "show did not preserve blocked/readonly execution_mode"

        $validateResult = Invoke-AgentWorkflow project-registry-validate `
            --registry $Registry `
            --project-id $template.project_id `
            --json
        Assert-True ($validateResult.Code -eq 0) "project-registry-validate failed for $($template.project_id): $($validateResult.Output)"
        $validateJson = $validateResult.Output | ConvertFrom-Json
        Assert-True ($validateJson.status -eq "ok") "validate failed for $($template.project_id)"
        Assert-True ($validateJson.safe_project_policy.project_kind -eq $template.project_kind) "validate project_kind mismatch"
        Assert-True ($validateJson.safe_project_policy.safe_execution_enabled -eq $false) "validate safe_execution_enabled changed"
        Assert-True ($validateJson.workspace_root_validation.status -eq "basic_project_features_confirmed") "marker evidence not confirmed"
        Assert-True ($validateJson.workspace_write_performed -eq $false) "validate reported workspace_write"
    }

    $listResult = Invoke-AgentWorkflow project-registry-list --registry $Registry --json
    Assert-True ($listResult.Code -eq 0) "project-registry-list failed: $($listResult.Output)"
    $listJson = $listResult.Output | ConvertFrom-Json
    Assert-True ($listJson.profile_count -eq 3) "registry list did not include all readonly template profiles"
    Assert-True (($listJson.profiles | Where-Object { $_.safe_execution_enabled -eq $false }).Count -eq 3) "registry list found an enabled readonly profile"

    $blockedResult = Invoke-AgentWorkflow run-requirement `
        --task-id "readonly-profile-template-smoke-blocked" `
        --root $RunRoot `
        --requirement-url "https://rtms-like-service.linear.example.test/issue/AI-SMOKE/readonly-profile-template-demo" `
        --project-registry $Registry `
        --project-profile "rtms-like-service" `
        --approve
    Assert-True ($blockedResult.Code -eq 2) "readonly real-project-like profile unexpectedly allowed approved execution: $($blockedResult.Output)"

    $statusResult = Invoke-AgentWorkflow status `
        --run-root $RunRoot `
        --task-id "readonly-profile-template-smoke-blocked" `
        --json
    Assert-True ($statusResult.Code -eq 0) "status failed for blocked smoke run: $($statusResult.Output)"
    $statusJson = $statusResult.Output | ConvertFrom-Json
    Assert-True ($statusJson.workspace_write_performed -eq $false) "blocked run reported workspace_write"
    Assert-True ($statusJson.blocker_state -eq "SAFE_PROJECT_PROFILE_REQUIRED") "blocked run did not report SAFE_PROJECT_PROFILE_REQUIRED"

    Write-Host "Readonly profile template smoke completed safely."
} finally {
    $env:PYTHONPATH = $OldPythonPath
}
