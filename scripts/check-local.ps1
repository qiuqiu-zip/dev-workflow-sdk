$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$runner = Join-Path $scriptDir "agent-workflow-local.ps1"
$pythonResolver = Join-Path $scriptDir "resolve-python.ps1"
$checkRoot = Join-Path $repoRoot ".awf-check"
$codexCheckRoot = Join-Path $repoRoot ".awf-codex-readonly-check"
$codexBrowserCheckRoot = Join-Path $repoRoot ".awf-codex-browser-check"
$readonlyMvpRoot = Join-Path $repoRoot ".awf-readonly-mvp-check"
$changePlanRoot = Join-Path $repoRoot ".awf-change-plan-check"
$fullClosureRoot = Join-Path $repoRoot ".awf-full-closure-check"
$backendStrategyRoot = Join-Path $repoRoot ".awf-backend-strategy-check"
$conversationPmDemoRoot = Join-Path $repoRoot ".awf-conversation-pm-demo-check"
$conversationPmRequirementFollowupRoot = Join-Path $repoRoot ".awf-conversation-pm-requirement-followup-check"
$conversationPmRequirementPreflightRoot = Join-Path $repoRoot ".awf-conversation-pm-requirement-preflight-check"
$conversationPmAi200DogfoodRoot = Join-Path $repoRoot ".awf-ai200-readonly-dogfood-check"
$conversationPmAi200RealTranscriptRoot = Join-Path $repoRoot ".awf-ai200-real-transcript-check"
$chatgptControlPollerRoot = Join-Path $repoRoot ".awf-chatgpt-control-poller-check"
$reportPath = Join-Path $checkRoot "report.json"

function Invoke-Step {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Name,
        [Parameter(Mandatory = $true)]
        [scriptblock] $Command
    )

    Write-Host "==> $Name"
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "Step failed: $Name (exit $LASTEXITCODE)"
    }
}

function Test-PythonModule {
    param(
        [Parameter(Mandatory = $true)]
        [string] $ModuleName
    )

    $probeArgs = @()
    if ($pythonInfo.Source -eq "py") {
        $probeArgs += "-3"
    }
    $probeArgs += @(
        "-c",
        "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('$ModuleName') else 1)"
    )
    & $pythonInfo.Command @probeArgs
    return ($LASTEXITCODE -eq 0)
}

if (-not (Test-Path -LiteralPath $runner)) {
    Write-Error "Local runner script not found: $runner"
    exit 1
}
if (-not (Test-Path -LiteralPath $pythonResolver)) {
    Write-Error "Python resolver script not found: $pythonResolver"
    exit 1
}

. $pythonResolver
$pythonInfo = Resolve-AgentWorkflowPython
Write-Host "Selected Python: $($pythonInfo.Executable)"
Write-Host "Python version: $($pythonInfo.Version)"
Write-Host "Python source: $($pythonInfo.Source)"
Write-Host "PYTHONPATH: $env:PYTHONPATH"

Push-Location $repoRoot
try {
    if (Test-Path -LiteralPath (Join-Path $repoRoot "desktop-ui\package.json")) {
        $cargoBin = Join-Path $env:USERPROFILE ".cargo\bin"
        if (Test-Path -LiteralPath (Join-Path $cargoBin "cargo.exe")) {
            $env:PATH = "$cargoBin;$env:PATH"
        }
        Invoke-Step "desktop UI production build" {
            & npm --prefix desktop-ui run build
        }
        Invoke-Step "desktop UI lint" {
            & npm --prefix desktop-ui run lint
        }
        Invoke-Step "desktop UI tests" {
            & npm --prefix desktop-ui test
        }
        Invoke-Step "desktop UI Tauri check" {
            & cmd.exe /d /c "cargo check --manifest-path desktop-ui\src-tauri\Cargo.toml 2>nul"
        }
    }
    if (Test-Path -LiteralPath $checkRoot) {
        Remove-Item -LiteralPath $checkRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $codexCheckRoot) {
        Remove-Item -LiteralPath $codexCheckRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $codexBrowserCheckRoot) {
        Remove-Item -LiteralPath $codexBrowserCheckRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $readonlyMvpRoot) {
        Remove-Item -LiteralPath $readonlyMvpRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $changePlanRoot) {
        Remove-Item -LiteralPath $changePlanRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $fullClosureRoot) {
        Remove-Item -LiteralPath $fullClosureRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $backendStrategyRoot) {
        Remove-Item -LiteralPath $backendStrategyRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmDemoRoot) {
        Remove-Item -LiteralPath $conversationPmDemoRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmRequirementFollowupRoot) {
        Remove-Item -LiteralPath $conversationPmRequirementFollowupRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmRequirementPreflightRoot) {
        Remove-Item -LiteralPath $conversationPmRequirementPreflightRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmAi200DogfoodRoot) {
        Remove-Item -LiteralPath $conversationPmAi200DogfoodRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmAi200RealTranscriptRoot) {
        Remove-Item -LiteralPath $conversationPmAi200RealTranscriptRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $chatgptControlPollerRoot) {
        Remove-Item -LiteralPath $chatgptControlPollerRoot -Recurse -Force
    }

    if (-not (Test-PythonModule -ModuleName "pytest")) {
        throw "Selected Python does not have pytest installed. Use a Python 3 environment with the dev test dependencies available."
    }

    Invoke-Step "pytest" {
        $invokeArgs = @()
        if ($pythonInfo.Source -eq "py") {
            $invokeArgs += "-3"
        }
        $invokeArgs += @("-m", "pytest")
        & $pythonInfo.Command @invokeArgs
    }
    Invoke-Step "validate workflow" {
        & $runner validate-workflow examples\multi_agent_mock_workflow.json
    }
    Invoke-Step "dry run" {
        & $runner dry-run examples\multi_agent_mock_workflow.json --task-id demo
    }
    Invoke-Step "backend strategy matrix" {
        & $runner backend-strategy
    }
    Invoke-Step "run mock" {
        & $runner run-mock examples\multi_agent_mock_workflow.json --task-id demo --root .awf-check
    }
    Invoke-Step "list tasks" {
        & $runner list-tasks --root .awf-check
    }
    Invoke-Step "show task" {
        & $runner show-task --root .awf-check --task-id demo
    }
    Invoke-Step "list events" {
        & $runner list-events --root .awf-check --task-id demo --event-type terminal
    }
    Invoke-Step "replay" {
        & $runner replay --root .awf-check --task-id demo
    }
    Invoke-Step "export report" {
        & $runner export-report --root .awf-check --task-id demo --format json --output $reportPath
    }
    Invoke-Step "codex readonly fake check" {
        & $runner codex-readonly-check examples\codex_readonly_check_workflow.json --task-id demo --root .awf-codex-readonly-check --fake
    }
    Invoke-Step "validate readonly mvp workflow" {
        & $runner validate-workflow examples\read_only_mvp_cma_workflow.json
    }
    Invoke-Step "dry run readonly mvp" {
        & $runner dry-run examples\read_only_mvp_cma_workflow.json --task-id readonly-mvp-demo --root .awf-readonly-mvp-check
    }
    Invoke-Step "run readonly mvp" {
        & $runner run-readonly-mvp examples\read_only_mvp_cma_workflow.json --task-id readonly-mvp-demo --root .awf-readonly-mvp-check
    }
    Invoke-Step "validate common-park change plan workflow" {
        & $runner validate-workflow examples\change_plan_common_park_pilot_workflow.json
    }
    Invoke-Step "run common-park change plan pilot" {
        & $runner run-change-plan examples\change_plan_common_park_pilot_workflow.json --task-id change-plan-demo --root .awf-change-plan-check --requirement-summary "common-park release flow closure" --target-file src/crawler_platform/flow_closure.py --target-file src/crawler_platform/scheduler.py --must-inspect-path examples/local_html_list.json --feature-keyword plan_lock --feature-keyword rollback --feature-keyword publish_flow --feature-keyword "scheduler/worker split"
    }
    Invoke-Step "validate common-park full closure workflow" {
        & $runner validate-workflow examples\common_park_release_full_closure_workflow.json
    }
    Invoke-Step "run common-park full closure workflow" {
        & $runner run-full-closure-fake examples\common_park_release_full_closure_workflow.json --task-id full-closure-demo --root .awf-full-closure-check --requirement-summary "common-park release full closure" --target-file src/crawler_platform/flow_closure.py --target-file src/crawler_platform/scheduler.py --must-inspect-path examples/local_html_list.json --feature-keyword plan_lock --feature-keyword rollback --feature-keyword publish_flow --feature-keyword "scheduler/worker split"
    }
    Invoke-Step "validate common-park backend strategy workflow" {
        & $runner validate-workflow examples\common_park_backend_strategy_fake_workflow.json
    }
    Invoke-Step "dry run common-park backend strategy workflow" {
        & $runner dry-run examples\common_park_backend_strategy_fake_workflow.json --task-id backend-strategy-demo --root .awf-backend-strategy-check
    }
    Invoke-Step "run common-park backend strategy workflow" {
        & $runner run-full-closure-fake examples\common_park_backend_strategy_fake_workflow.json --task-id backend-strategy-demo --root .awf-backend-strategy-check --requirement-summary "common-park backend strategy closure" --target-file src/crawler_platform/flow_closure.py --target-file src/crawler_platform/scheduler.py --must-inspect-path examples/local_html_list.json --feature-keyword plan_lock --feature-keyword rollback --feature-keyword publish_flow --feature-keyword "scheduler/worker split"
    }
    Invoke-Step "codex browser fake check" {
        & $runner codex-browser-check examples\codex_browser_check_workflow.json --task-id demo --root .awf-codex-browser-check --fake
    }
    Invoke-Step "conversation PM readonly demo smoke" {
        & (Join-Path $scriptDir "smoke-conversation-pm-readonly-demo.ps1")
    }
    Invoke-Step "conversation PM basic shell UX smoke" {
        & (Join-Path $scriptDir "smoke-conversation-pm-basic-shell-ux.ps1")
    }
    Invoke-Step "conversation PM answer backend smoke" {
        & (Join-Path $scriptDir "smoke-conversation-pm-answer-backend.ps1")
    }
    Invoke-Step "conversation PM requirement follow-up smoke" {
        & (Join-Path $scriptDir "smoke-conversation-pm-requirement-followup.ps1")
    }
    Invoke-Step "conversation PM requirement workflow preflight smoke" {
        & (Join-Path $scriptDir "smoke-conversation-pm-requirement-preflight.ps1")
    }
    Invoke-Step "AI-200 conversation PM readonly dogfood smoke" {
        & (Join-Path $scriptDir "smoke-conversation-pm-ai200-readonly-dogfood.ps1")
    }
    Invoke-Step "AI-200 conversation PM real transcript smoke" {
        & (Join-Path $scriptDir "smoke-conversation-pm-ai200-real-transcript.ps1")
    }
    Invoke-Step "ChatGPT control poller folded-user smoke" {
        & (Join-Path $scriptDir "smoke-chatgpt-control-poller.ps1")
    }
} finally {
    if (Test-Path -LiteralPath $checkRoot) {
        Remove-Item -LiteralPath $checkRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $codexCheckRoot) {
        Remove-Item -LiteralPath $codexCheckRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $codexBrowserCheckRoot) {
        Remove-Item -LiteralPath $codexBrowserCheckRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $readonlyMvpRoot) {
        Remove-Item -LiteralPath $readonlyMvpRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $changePlanRoot) {
        Remove-Item -LiteralPath $changePlanRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $fullClosureRoot) {
        Remove-Item -LiteralPath $fullClosureRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $backendStrategyRoot) {
        Remove-Item -LiteralPath $backendStrategyRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmDemoRoot) {
        Remove-Item -LiteralPath $conversationPmDemoRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmRequirementFollowupRoot) {
        Remove-Item -LiteralPath $conversationPmRequirementFollowupRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmRequirementPreflightRoot) {
        Remove-Item -LiteralPath $conversationPmRequirementPreflightRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmAi200DogfoodRoot) {
        Remove-Item -LiteralPath $conversationPmAi200DogfoodRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $conversationPmAi200RealTranscriptRoot) {
        Remove-Item -LiteralPath $conversationPmAi200RealTranscriptRoot -Recurse -Force
    }
    if (Test-Path -LiteralPath $chatgptControlPollerRoot) {
        Remove-Item -LiteralPath $chatgptControlPollerRoot -Recurse -Force
    }
    Pop-Location
}

Write-Host "Local check passed."
