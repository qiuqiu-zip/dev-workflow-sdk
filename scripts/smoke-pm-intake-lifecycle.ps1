$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $ProjectRoot

$AgentWorkflow = Join-Path $ProjectRoot ".venv\Scripts\agent-workflow.exe"
$RunRoot = Join-Path $ProjectRoot ".awf-pm-intake-lifecycle-smoke"
$TaskId = "pm-intake-lifecycle-smoke"

if (Test-Path $RunRoot) {
    Remove-Item -LiteralPath $RunRoot -Recurse -Force
}

& $AgentWorkflow start `
    --file "examples\pm_intake_requirement.md" `
    --project-profile "common-park" `
    --task-id $TaskId `
    --run-root $RunRoot

& $AgentWorkflow status --run-root $RunRoot --task-id $TaskId
& $AgentWorkflow artifacts --run-root $RunRoot --task-id $TaskId --name requirement_intake_result
& $AgentWorkflow approve --run-root $RunRoot --task-id $TaskId --decision approve
& $AgentWorkflow resume --run-root $RunRoot --task-id $TaskId
& $AgentWorkflow status --run-root $RunRoot --task-id $TaskId
& $AgentWorkflow artifacts --run-root $RunRoot --task-id $TaskId --name final_safe_conclusion

Write-Host "Safe PM intake lifecycle smoke completed."
