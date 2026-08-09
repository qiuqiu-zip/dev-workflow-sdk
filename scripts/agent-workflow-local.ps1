$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$srcPath = Join-Path $repoRoot "src"
$pythonResolver = Join-Path $scriptDir "resolve-python.ps1"

if (-not (Test-Path -LiteralPath $srcPath)) {
    Write-Error "Source directory not found: $srcPath"
}
if (-not (Test-Path -LiteralPath $pythonResolver)) {
    Write-Error "Python resolver script not found: $pythonResolver"
}

. $pythonResolver
$pythonInfo = Resolve-AgentWorkflowPython

$oldPythonPath = $env:PYTHONPATH
try {
    if ([string]::IsNullOrWhiteSpace($oldPythonPath)) {
        $env:PYTHONPATH = $srcPath
    } else {
        $env:PYTHONPATH = "$srcPath$([IO.Path]::PathSeparator)$oldPythonPath"
    }
    Write-Host "Selected Python: $($pythonInfo.Executable)"
    Write-Host "Python version: $($pythonInfo.Version)"
    Write-Host "Python source: $($pythonInfo.Source)"
    Write-Host "PYTHONPATH: $env:PYTHONPATH"

    Push-Location $repoRoot
    try {
        $invokeArgs = @()
        if ($pythonInfo.Source -eq "py") {
            $invokeArgs += "-3"
        }
        $invokeArgs += @("-m", "agent_workflow_sdk.cli")
        $invokeArgs += $args
        & $pythonInfo.Command @invokeArgs
        if ($LASTEXITCODE -ne 0) {
            throw "agent-workflow exited with code $LASTEXITCODE"
        }
    } finally {
        Pop-Location
    }
} finally {
    $env:PYTHONPATH = $oldPythonPath
}
