# Release Packaging And Install Checklist

This checklist verifies that the Agent Workflow Control Plane can be installed
locally and that the user-facing CLI works outside the ad hoc development
commands used during implementation.

Package metadata:

- Package name: `agent-workflow-control-plane`
- Import package: `agent_workflow_sdk`
- Console script: `agent-workflow`
- Console script entrypoint: `agent_workflow_sdk.cli:main`
- Module entrypoint: `python -m agent_workflow_sdk`
- Compatibility module entrypoint: `python -m agent_workflow_sdk.cli`

## Windows PowerShell Install

From a fresh shell:

```powershell
cd C:\Users\admin\Documents\c-sdk

py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install -e .[dev]
```

If PowerShell blocks activation, run commands through the explicit executable
path instead:

```powershell
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e .[dev]
```

Verify the installed console script and module entrypoint:

```powershell
.\.venv\Scripts\agent-workflow.exe --help
.\.venv\Scripts\python.exe -m agent_workflow_sdk --help
.\.venv\Scripts\python.exe -m agent_workflow_sdk.cli --help
```

After activation, these are equivalent:

```powershell
agent-workflow --help
python -m agent_workflow_sdk --help
```

## Quickstart Command Mapping

The Quickstart uses `agent-workflow` as the user-facing command. In an
unactivated local development shell, use the explicit script path:

```powershell
.\.venv\Scripts\agent-workflow.exe start --help
```

After activating `.venv`, use:

```powershell
agent-workflow start --help
```

Both forms call the same CLI main function. The module form is useful when
debugging packaging:

```powershell
python -m agent_workflow_sdk --help
```

## Run Root And Temp Root

Always pass an explicit repo-local run root during local testing:

```powershell
$RunRoot = ".awf-release-smoke"
$TaskId = "release-smoke"

agent-workflow start `
  --file examples\pm_intake_requirement.md `
  --project-profile common-park `
  --task-id $TaskId `
  --run-root $RunRoot
```

Avoid relying on Windows global temp if it has permission issues. For tests and
`check-local.ps1`, prefer a repo-local temp root:

```powershell
$env:TMP = "C:\Users\admin\Documents\c-sdk\.tmp\pytest-tmp"
$env:TEMP = $env:TMP
$env:PYTEST_DEBUG_TEMPROOT = $env:TMP
New-Item -ItemType Directory -Force -Path $env:TMP | Out-Null
.\scripts\check-local.ps1
```

## Safety Boundary

Packaging checks do not add production execution capability.

- Default local validation uses fixture/common-park.
- RTMS, TMS, and cstar-rtms-web are not modified by default.
- Production systems are not touched by default.
- Real credentials are not read by default.
- Real Codex/OpenAI is not called by default.
- `workspace_write` must pass through HumanApproval.
- `workspace_write` must also pass a `safe_project_policy` gate. Unknown,
  readonly, RTMS/TMS/cstar-rtms-web, or forbidden-path profiles block even after
  approval.
- Current `resume` uses local safe common-park/fake full-closure, not a
  production business executor.

## Help Commands Check

Before release or handoff, verify:

```powershell
.\.venv\Scripts\agent-workflow.exe --help
.\.venv\Scripts\agent-workflow.exe start --help
.\.venv\Scripts\agent-workflow.exe status --help
.\.venv\Scripts\agent-workflow.exe artifacts --help
.\.venv\Scripts\agent-workflow.exe approve --help
.\.venv\Scripts\agent-workflow.exe resume --help
.\.venv\Scripts\python.exe -m agent_workflow_sdk --help
```

## Release Checklist

- Check working tree state with `git status --short`.
- Verify packaging metadata in `pyproject.toml`.
- Verify `src\agent_workflow_sdk\__main__.py` exists.
- Run the help commands above.
- Run the safe PM lifecycle smoke:
  `.\scripts\smoke-pm-intake-lifecycle.ps1`.
- Run the install smoke:
  `.\scripts\smoke-install-cli.ps1`.
- Spot check artifact output is summarized and does not dump raw source,
  credentials, or protected input text.
- Run targeted tests:
  `.\.venv\Scripts\python.exe -m pytest tests\test_requirement_intake.py tests\test_cli.py -q`.
- Run full local checks:
  `.\scripts\check-local.ps1`.
- Do not commit or push unless the user explicitly asks.

## Install Smoke Script

The install smoke creates a repo-local temporary venv, installs the package in
editable mode with `--no-deps`, verifies help commands, and runs the safe PM
intake lifecycle using fixture/common-park.

```powershell
.\scripts\smoke-install-cli.ps1
```

It is a local packaging smoke, not a production execution test.

## Troubleshooting

- Console script not found: activate `.venv` or use
  `.\.venv\Scripts\agent-workflow.exe`.
- Wrong venv activated: check `Get-Command python` and
  `Get-Command agent-workflow`.
- `python -m agent_workflow_sdk` fails: reinstall with
  `python -m pip install -e .[dev]` and confirm `src\agent_workflow_sdk\__main__.py`
  exists.
- Windows temp `PermissionError`: set `TMP`, `TEMP`, and
  `PYTEST_DEBUG_TEMPROOT` to a repo-local directory as shown above.
- Execution policy blocks `.ps1`: run the explicit commands manually, or use a
  PowerShell session whose execution policy allows local scripts.
- Stale run root: remove the old `.awf-*` directory or choose a new `--run-root`.
- Bad run root: pass the root that contains the task directory and `task.json`.
- Resume without approval: run `agent-workflow approve` first.
- Rejected run cannot resume: start a revised run or record a new approval on a
  run paused at HumanApproval.
