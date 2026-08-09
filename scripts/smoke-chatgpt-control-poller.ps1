$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$tmpRoot = Join-Path $repoRoot ".awf-chatgpt-control-poller-check"
$fixture = Join-Path $tmpRoot "folded-user-returned-control.html"

if (Test-Path -LiteralPath $tmpRoot) {
    Remove-Item -LiteralPath $tmpRoot -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $tmpRoot | Out-Null

$sup = "SUP-FOLDED-USER-001"
$res = "RES-FOLDED-USER-001"
$nonce = "NONCE-FOLDED-USER-001"
$html = @"
<main>
  <div data-message-author-role="user">
    <button>粘贴的文本 (1)</button>
  </div>
  <article data-message-author-role="assistant">
    <div class="markdown prose">
      USER_FACING_RESPONSE:
      done

      CODEX_CONTROL:
      GPT_VERDICT: PASS
      SUPERVISION_RUN_ID: $sup
      SUPERVISION_RESULT_ID: $res
      CONTROL_NONCE: $nonce
      NEXT_TASK_STATUS: NO_NEXT_TASK
    </div>
  </article>
</main>
"@
[System.IO.File]::WriteAllText($fixture, $html, [System.Text.UTF8Encoding]::new($false))

$output = node (Join-Path $scriptDir "chatgpt-control-poller.cjs") `
  --fixture $fixture `
  --sup $sup `
  --res $res `
  --nonce $nonce
if ($LASTEXITCODE -ne 0) {
    throw "chatgpt control poller folded-user smoke failed: $output"
}
$json = $output | ConvertFrom-Json
if ($json.status -ne "FRESH_CONTROL_RECEIVED") {
    throw "poller did not parse fresh control"
}
if ($json.verdict -ne "PASS") {
    throw "poller did not parse verdict"
}
if ($json.matchedExpectedIds -ne $true) {
    throw "poller did not match expected ids"
}

Write-Host "# ChatGPT control poller smoke"
Write-Host "- folded_user_text: parsed"
Write-Host "- status: $($json.status)"
Write-Host "- verdict: $($json.verdict)"
Write-Host "- matched_expected_ids: $($json.matchedExpectedIds)"
