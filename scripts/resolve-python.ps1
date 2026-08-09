if (-not [string]::IsNullOrWhiteSpace($PSScriptRoot)) {
    $script:ResolvePythonScriptDir = $PSScriptRoot
} elseif (-not [string]::IsNullOrWhiteSpace($PSCommandPath)) {
    $script:ResolvePythonScriptDir = Split-Path -Parent $PSCommandPath
} else {
    $script:ResolvePythonScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
}

function Resolve-AgentWorkflowPython {
    [CmdletBinding()]
    param()

    $repoRoot = Split-Path -Parent $script:ResolvePythonScriptDir
    $venvPython = Join-Path $repoRoot ".venv\Scripts\python.exe"
    $candidateSources = @()

    if (-not [string]::IsNullOrWhiteSpace($env:AGENT_WORKFLOW_PYTHON)) {
        $candidateSources += [pscustomobject]@{
            Source = "AGENT_WORKFLOW_PYTHON"
            Command = $env:AGENT_WORKFLOW_PYTHON
            IsLauncher = $false
        }
    }

    if (Test-Path -LiteralPath $venvPython) {
        $candidateSources += [pscustomobject]@{
            Source = ".venv"
            Command = $venvPython
            IsLauncher = $false
        }
    }

    $pyCommand = Get-Command py -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $pyCommand) {
        $pyCommand = Get-Command py.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    if ($null -eq $pyCommand -and (Test-Path -LiteralPath 'C:\Users\admin\AppData\Local\Programs\Python\Launcher\py.exe')) {
        $pyCommand = [pscustomobject]@{
            Source = 'C:\Users\admin\AppData\Local\Programs\Python\Launcher\py.exe'
        }
    }
    if ($null -ne $pyCommand) {
        $candidateSources += [pscustomobject]@{
            Source = "py"
            Command = $pyCommand.Source
            IsLauncher = $true
        }
    }

    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $pythonCommand) {
        $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    if ($null -ne $pythonCommand) {
        $candidateSources += [pscustomobject]@{
            Source = "python"
            Command = $pythonCommand.Source
            IsLauncher = $false
        }
    }

    foreach ($candidate in $candidateSources) {
        if ($candidate.Source -eq "AGENT_WORKFLOW_PYTHON" -and -not (Test-Path -LiteralPath $candidate.Command)) {
            continue
        }

        $probeArgs = @(
            "-c",
            "import sys; print(sys.executable); print(sys.version_info[0]); print(sys.version)"
        )
        if ($candidate.IsLauncher) {
            $probeArgs = @(
                "-3",
                "-c",
                "import sys; print(sys.executable); print(sys.version_info[0]); print(sys.version)"
            )
        }

        try {
            $probeOutput = & $candidate.Command @probeArgs 2>$null
        } catch {
            continue
        }

        if ($LASTEXITCODE -ne 0 -or -not $probeOutput) {
            continue
        }

        $probeLines = @($probeOutput | ForEach-Object { "$_" })
        if ($probeLines.Count -lt 3) {
            continue
        }

        $resolvedExecutable = $probeLines[0].Trim()
        $majorVersion = $probeLines[1].Trim()
        $versionString = $probeLines[2].Trim()

        if ($candidate.Source -eq "AGENT_WORKFLOW_PYTHON" -and -not (Test-Path -LiteralPath $resolvedExecutable)) {
            continue
        }

        if ($majorVersion -ne "3") {
            if ($candidate.Source -eq "python") {
                continue
            }
            throw "Selected Python must be Python 3, but $($candidate.Source) resolved to $versionString at $resolvedExecutable."
        }

        return [pscustomobject]@{
            Source = $candidate.Source
            Command = $candidate.Command
            Executable = $resolvedExecutable
            Version = $versionString
            MajorVersion = [int]$majorVersion
            InvokeArgs = @()
        }
    }

    $diagnostics = @()
    if (-not [string]::IsNullOrWhiteSpace($env:AGENT_WORKFLOW_PYTHON)) {
        $diagnostics += "AGENT_WORKFLOW_PYTHON=$env:AGENT_WORKFLOW_PYTHON"
    }
    if (Test-Path -LiteralPath $venvPython) {
        $diagnostics += ".venv exists"
    }
    $diagnostics += "py launcher unavailable"
    $diagnostics += "python launcher unavailable or Python 2.x"
    throw @"
Could not locate a usable Python 3 interpreter for Agent Workflow.
Set AGENT_WORKFLOW_PYTHON to a Python 3 executable, for example:
  `$env:AGENT_WORKFLOW_PYTHON = "C:\path\to\python.exe"

Diagnostics:
$($diagnostics -join "`n")
"@
}

function Invoke-AgentWorkflowPython {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string[]] $Arguments
    )

    $pythonInfo = Resolve-AgentWorkflowPython
    Write-Host "Selected Python: $($pythonInfo.Executable)"
    Write-Host "Python version: $($pythonInfo.Version)"
    Write-Host "Python source: $($pythonInfo.Source)"
    Write-Host "PYTHONPATH: $env:PYTHONPATH"
    $invokeArgs = @()
    if ($pythonInfo.Source -eq "py") {
        $invokeArgs += "-3"
    }
    $invokeArgs += $Arguments
    & $pythonInfo.Command @invokeArgs
    return $LASTEXITCODE
}
