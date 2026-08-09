param(
    [string]$Python = ".\.venv\Scripts\python.exe"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$outputRoot = Join-Path $projectRoot "desktop-ui\src-tauri\binaries"
$workRoot = Join-Path $projectRoot ".tmp\desktop-sidecar-build"

New-Item -ItemType Directory -Force -Path $outputRoot | Out-Null
New-Item -ItemType Directory -Force -Path $workRoot | Out-Null

Push-Location $projectRoot
try {
    & uv run --python $Python --with pyinstaller pyinstaller `
        --noconfirm `
        --clean `
        --onedir `
        --name "agent-workflow-app-server" `
        --paths "src" `
        --collect-all "openai_codex" `
        --collect-all "codex_cli_bin" `
        --distpath $outputRoot `
        --workpath (Join-Path $workRoot "work") `
        --specpath (Join-Path $workRoot "spec") `
        "scripts\agent-workflow-app-server-sidecar.py"
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

$sidecar = Join-Path $outputRoot "agent-workflow-app-server\agent-workflow-app-server.exe"
if (-not (Test-Path -LiteralPath $sidecar)) {
    throw "Desktop App Server sidecar was not created: $sidecar"
}

Get-Item -LiteralPath $sidecar | Select-Object FullName, Length, LastWriteTimeUtc
