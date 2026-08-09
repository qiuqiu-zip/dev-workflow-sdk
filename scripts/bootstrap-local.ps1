$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$uvCachePath = Join-Path $repoRoot ".uv-cache"
$venvPath = Join-Path $repoRoot ".venv"
$venvPython = Join-Path $venvPath "Scripts\python.exe"
$pythonResolver = Join-Path $scriptDir "resolve-python.ps1"
$uvCommand = Get-Command uv -ErrorAction SilentlyContinue | Select-Object -First 1

if ($null -eq $uvCommand) {
    throw "uv is required for bootstrap-local.ps1 but was not found on PATH."
}

if (-not (Test-Path -LiteralPath $uvCachePath)) {
    New-Item -ItemType Directory -Path $uvCachePath | Out-Null
}

$env:UV_CACHE_DIR = $uvCachePath

function Get-PythonProbe {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Command
    )

    try {
        $probeOutput = & $Command "-c" "import sys; print(sys.executable); print(sys.version_info[0]); print(sys.version)" 2>$null
    } catch {
        return $null
    }

    if ($LASTEXITCODE -ne 0 -or -not $probeOutput) {
        return $null
    }

    $probeLines = @($probeOutput | ForEach-Object { "$_" })
    if ($probeLines.Count -lt 3) {
        return $null
    }

    return [pscustomobject]@{
        Executable = $probeLines[0].Trim()
        MajorVersion = $probeLines[1].Trim()
        Version = $probeLines[2].Trim()
    }
}

function Invoke-UvCommand {
    param(
        [Parameter(Mandatory = $true)]
        [string[]] $Arguments
    )

    & $uvCommand.Source @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "uv command failed with exit code ${LASTEXITCODE}: uv $($Arguments -join ' ')"
    }
}

function Test-PythonModule {
    param(
        [Parameter(Mandatory = $true)]
        [string] $ModuleName
    )

    & $venvPython "-c" "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('$ModuleName') else 1)" 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Get-BootstrapPythonSpec {
    if (Test-Path -LiteralPath $venvPython) {
        $probe = Get-PythonProbe -Command $venvPython
        if ($null -eq $probe -or $probe.MajorVersion -ne "3") {
            throw "Existing .venv interpreter is not a usable Python 3 environment: $venvPython"
        }
        return $venvPython
    }

    if (Test-Path -LiteralPath $pythonResolver) {
        . $pythonResolver
        try {
            $resolved = Resolve-AgentWorkflowPython
            if ($resolved.MajorVersion -eq 3) {
                return $resolved.Executable
            }
        } catch {
        }
    }

    $codexRuntimePython = Join-Path $env:USERPROFILE ".cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
    if (Test-Path -LiteralPath $codexRuntimePython) {
        $probe = Get-PythonProbe -Command $codexRuntimePython
        if ($null -ne $probe -and $probe.MajorVersion -eq "3") {
            return $codexRuntimePython
        }
    }

    return "3"
}

$bootstrapPythonSpec = Get-BootstrapPythonSpec
Write-Host "Bootstrap Python spec: $bootstrapPythonSpec"
Write-Host "UV cache dir: $uvCachePath"

if (-not (Test-Path -LiteralPath $venvPython)) {
    Invoke-UvCommand -Arguments @("venv", $venvPath, "--python", $bootstrapPythonSpec)
}

Invoke-UvCommand -Arguments @("pip", "install", "--python", $venvPython, "-e", ".[dev,codex]")

$venvProbe = Get-PythonProbe -Command $venvPython
if ($null -eq $venvProbe -or $venvProbe.MajorVersion -ne "3") {
    throw "Bootstrap completed but .venv Python is not a usable Python 3 interpreter: $venvPython"
}

$pytestAvailable = Test-PythonModule -ModuleName "pytest"
$openaiCodexAvailable = Test-PythonModule -ModuleName "openai_codex"
$codexCliBinAvailable = Test-PythonModule -ModuleName "codex_cli_bin"

Write-Host "Venv Python: $($venvProbe.Executable)"
Write-Host "Python version: $($venvProbe.Version)"
Write-Host "pytest import: $pytestAvailable"
Write-Host "openai_codex import: $openaiCodexAvailable"
Write-Host "codex_cli_bin import: $codexCliBinAvailable"

if (-not $pytestAvailable) {
    throw "Bootstrap succeeded but pytest is still unavailable in .venv."
}
if (-not $openaiCodexAvailable) {
    throw "Bootstrap succeeded but openai_codex is still unavailable in .venv."
}
if (-not $codexCliBinAvailable) {
    throw "Bootstrap succeeded but codex_cli_bin is still unavailable in .venv."
}
