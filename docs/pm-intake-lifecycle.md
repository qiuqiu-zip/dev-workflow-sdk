# Quickstart: PM Intake Lifecycle

This guide shows the safe local flow for turning a requirement into a managed
Agent Workflow run:

```text
prompt / URL / file / stdin
-> agent-workflow chat
-> internal start
-> status
-> artifacts
-> approve or reject
-> resume
-> final status and artifacts
```

The examples are Windows PowerShell commands for this repository.

## Conversation Entry

For ordinary use, start with the chat entrypoint:

```powershell
.\.venv\Scripts\agent-workflow.exe chat
```

For a repeatable readonly/no-write dogfood transcript, run:

```powershell
.\scripts\smoke-conversation-pm-readonly-demo.ps1
```

The transcript is documented in
[Conversation PM Readonly Demo](conversation-pm-readonly-demo.md).
The overall product boundary is documented in
[Conversation PM Product Baseline](conversation-pm-product-baseline.md).

Then describe the requirement in natural language. The chat wrapper calls the
same PM intake, status, artifacts, approval, resume, profile registry, and
policy blocker logic as the CLI, but users do not need to remember run roots or
artifact names. It defaults to readonly and does not authorize real
`workspace_write`.

Before PM intake, chat handles basic shell UX directly. Empty input prompts for
a requirement or `help`; greetings such as `你好` and `nihao` show a welcome;
`help` lists commands; `clear`, `cls`, and `/clear` clear the visible
conversation message without dropping saved session state; `exit` leaves chat.
These shell inputs do not create runs, generate `change_plan`, or write
requirement artifacts.

General conversation is handled by a Conversation Answer Backend before PM
intake. With the default `--chat-backend codex`, inputs like `你试试`, `说英文`,
`说中文`, and `你能做什么` attempt the Codex SDK answer backend and do not create
a run. If the SDK backend is unavailable, chat reports `Codex SDK conversation
backend unavailable` and does not fall back to the PM clarification template or
a fake answer. `--chat-backend fake` is deterministic and intended for
tests/smokes only. Saved session state records only sanitized
`last_answer_backend`, `last_answer_summary`, and `last_answer_metadata` fields.

Use `--session-id` to reopen a named conversation, or `--resume-last` to reopen
the latest saved chat session:

```powershell
.\.venv\Scripts\agent-workflow.exe chat --session-id pm-demo
.\.venv\Scripts\agent-workflow.exe chat --resume-last
```

The saved session contains sanitized fields such as `current_task_id`,
`last_stage`, `pending_user_action`, `safety_state`, `last_status_summary`, and
`last_artifact_summary`. It does not store credentials, raw source, raw
artifacts, or sensitive logs. Session resume is only a conversation convenience;
it is not a write authorization and never auto-approves or auto-resumes a run.

The lower-level `start`, `status`, `artifacts`, `approve`, `resume`, and
`project-registry-*` commands remain the debugging and automation interface.

When chat reaches HumanApproval, user phrases such as `approve`, `resume`, or
`continue` do not silently continue the run. Chat first prints an approval
safety summary with the current run root, task id, stage/checkpoint,
`workspace_write_performed`, project profile/kind, execution mode,
`safe_execution_enabled`, allowed write paths, forbidden paths, whether this is
the fixture/common-park fake path, whether it is a real readonly blocked
profile, and the next choices. For fixture/common-park fake runs, the user can
reply `confirm safe execution` to approve and resume the local safe flow. For
real readonly profiles, the same confirmation remains blocked and chat explains
the policy instead.

Chat status is presented as a short task card at key checkpoints: after run
creation, when viewing status, when viewing plan/artifacts, while waiting for
HumanApproval, when blocked by policy, and when intake needs clarification. The
card is meant for ordinary users and future UI reuse: it shows the task/session
id, requirement title or summary, current stage/checkpoint, intake status,
workspace write state, safety state, project profile/kind, safe execution flag,
approval state, artifact count, key findings, change plan summary,
blockers/risks, and next actions. It remains sanitized and does not show raw
artifacts, source code, credentials, tokens, cookies, private logs, or sensitive
configuration.

## Safety Boundary

The default validation path is the SDK fixture/common-park path. It is not a
production executor.

- It does not modify RTMS, TMS, cstar-rtms-web, or other business repositories
  by default.
- It does not touch production systems by default.
- It does not read real credentials by default.
- It does not call real Codex/OpenAI by default.
- `workspace_write` is still behind the HumanApproval gate.
- `resume` currently uses the local safe common-park/fake full-closure workflow.
  That is not the same as a production write runner.
- Chat approval is not a bypass. It is a guided confirmation wrapper around
  HumanApproval and `safe_project_policy`.

Linear is only one input adapter. The recommended entrypoint is
`agent-workflow start`; `start --url <Linear URL>` is one URL input form, not
the only supported requirement source.

## Setup

```powershell
cd C:\Users\admin\Documents\c-sdk

.\.venv\Scripts\agent-workflow.exe --help
.\.venv\Scripts\agent-workflow.exe chat --help
.\.venv\Scripts\agent-workflow.exe start --help
.\.venv\Scripts\agent-workflow.exe status --help
.\.venv\Scripts\agent-workflow.exe artifacts --help
.\.venv\Scripts\agent-workflow.exe approve --help
.\.venv\Scripts\agent-workflow.exe resume --help

.\.venv\Scripts\python.exe -m agent_workflow_sdk --help
```

Use a fresh run root for each experiment:

```powershell
$RunRoot = ".awf-quickstart-demo"
$TaskId = "quickstart-demo"
```

## Start From A Prompt

Start with read-only planning and a fixture/common-park profile:

```powershell
.\.venv\Scripts\agent-workflow.exe start `
  --prompt "Title: Quickstart demo; Problem: verify lifecycle commands; Expected effect: create a safe change plan; Acceptance: status artifacts approve resume work" `
  --project-profile common-park `
  --task-id $TaskId `
  --run-root $RunRoot
```

Expected result:

- `Intake status: READY_FOR_READONLY_INVESTIGATION`
- `Current stage: human_approval`
- `Workspace write performed: false`
- `HumanApproval before workspace_write: true`

## Start From A URL

```powershell
.\.venv\Scripts\agent-workflow.exe start `
  --url "https://linear.app/example/team/issue/AI-123/demo" `
  --fetch-linear `
  --project-profile common-park `
  --task-id "quickstart-url" `
  --run-root ".awf-quickstart-url"
```

If the URL is not supported, or the content cannot be safely fetched, the run
returns `BLOCKED` instead of fabricating a requirement.

## Start From A File

```powershell
.\.venv\Scripts\agent-workflow.exe start `
  --file examples\pm_intake_requirement.md `
  --project-profile common-park `
  --task-id "quickstart-file" `
  --run-root ".awf-quickstart-file"
```

## Start From Stdin

```powershell
@"
Title: Stdin lifecycle demo
Problem: Verify stdin requirement intake.
Expected effect: Produce a safe change plan and pause.
Acceptance: HumanApproval is required before resume.
"@ | .\.venv\Scripts\agent-workflow.exe start `
  --stdin `
  --project-profile common-park `
  --task-id "quickstart-stdin" `
  --run-root ".awf-quickstart-stdin"
```

Empty stdin returns `BLOCKED`.

## Check Status

```powershell
.\.venv\Scripts\agent-workflow.exe status --run-root $RunRoot
.\.venv\Scripts\agent-workflow.exe status --run-root $RunRoot --task-id $TaskId --json
```

Status output includes:

- task id and run id
- current status and current stage
- checkpoint state
- paused reason
- whether HumanApproval is required
- approval state
- `workspace_write_performed`
- requirement intake status
- blocker state
- artifact count
- resume guidance

## Inspect Artifacts

```powershell
.\.venv\Scripts\agent-workflow.exe artifacts --run-root $RunRoot
.\.venv\Scripts\agent-workflow.exe artifacts --run-root $RunRoot --json
.\.venv\Scripts\agent-workflow.exe artifacts --run-root $RunRoot --name requirement_intake_result
```

Default artifact output is a sanitized summary. It shows artifact ids, schemas,
stages, local paths, content keys, and selected safe scalar fields. It does not
dump full source code, credentials, protected page text, or sensitive raw input.

To inspect raw artifact JSON, open the local artifact file path shown in the
summary.

Common artifacts:

- `requirement_source`: source kind, safe source metadata, and input hash.
- `requirement_intake_result`: READY / clarification / blocker state.
- `normalized_requirement`: normalized product requirement fields.
- `requirement_snapshot`: frozen requirement summary for workflow stages.
- `memory pack`: retrieved memory context, when a workflow produces one.
- `code_investigation`: read-only findings.
- `change_plan`: proposed changes and safety boundary before writes.
- `human_approval_record`: approve/reject decision.
- `final_safe_conclusion`: final local safe closure summary.

## Approve Or Reject

Approve does not automatically resume:

```powershell
.\.venv\Scripts\agent-workflow.exe approve --run-root $RunRoot
.\.venv\Scripts\agent-workflow.exe approve --run-root $RunRoot --decision approve --json
```

Reject records a reason and blocks resume:

```powershell
.\.venv\Scripts\agent-workflow.exe approve `
  --run-root $RunRoot `
  --decision reject `
  --reason "scope too broad"
```

## Resume After Approval

```powershell
.\.venv\Scripts\agent-workflow.exe resume --run-root $RunRoot
.\.venv\Scripts\agent-workflow.exe status --run-root $RunRoot
.\.venv\Scripts\agent-workflow.exe artifacts --run-root $RunRoot --name final_safe_conclusion
```

An unapproved HumanApproval run cannot resume to `workspace_write`. A rejected
run also cannot resume to `workspace_write`.

## State Meanings

- `READY_FOR_READONLY_INVESTIGATION`: the requirement is clear enough to create
  read-only findings and a change plan.
- `NEEDS_CLARIFICATION`: the request is too vague; answer the listed questions
  and start again.
- `BLOCKED`: the input cannot safely continue, such as unsupported URL, empty
  stdin, or missing project binding.
- `human_approval` / `needs_human`: a change plan exists and the run is paused
  before any workspace write.
- `approved`: a `human_approval_record` permits `resume` to continue the local
  safe workflow.
- `rejected`: a `human_approval_record` blocks `resume`.
- `done`: the workflow reached a terminal stage.

## Recommended First Real Use

For a first real use, stay conservative:

```powershell
.\.venv\Scripts\agent-workflow.exe start `
  --prompt "<your requirement summary>" `
  --mode readonly `
  --project-profile common-park `
  --task-id "first-real-readonly" `
  --run-root ".awf-first-real-readonly"

.\.venv\Scripts\agent-workflow.exe artifacts --run-root ".awf-first-real-readonly" --name change_plan
```

Review the artifacts and change plan first. Then approve/resume only in the
fixture/common-park path. Do not directly write to RTMS/TMS/cstar-rtms-web until
there is an explicit safe profile and approval policy for that project.

## Safe Project Policy

`HumanApproval` is necessary but not sufficient for `workspace_write`. The write
runner also resolves a `safe_project_policy` and blocks when the profile is
unknown, readonly, protected, or targets a forbidden path.

Current defaults:

- `common-park`, `common_park`, `sdk-fixture`, and `fixture` are safe fixture
  profiles for fake/dry-run closure.
- Unknown project profiles are blocked before `workspace_write`.
- RTMS/TMS/cstar-rtms-web style profiles are registered as readonly/dry-run
  real-project profiles and are blocked by default before `workspace_write`.
  The readonly registry is a precondition for identifying and validating real
  workspaces; it is not write authorization.
- `status` reports the resolved policy after a run reaches `workspace_write`.

Policy evidence appears as a `safe_project_policy` artifact. The policy records
the project id/name/kind, workspace root validation, execution mode,
`safe_execution_enabled=false` for real readonly profiles, allowed read paths,
empty allowed write paths, default forbidden write templates, validation policy
draft, profile source, rollback guidance, and the final policy decision.

Register a readonly real-project profile before any real-project planning:

```powershell
.\scripts\agent-workflow-local.ps1 project-registry-bind `
  --registry .awf-project-registry.json `
  --project-id rtms-order-service `
  --workspace-id rtms-local-readonly `
  --workspace-root "D:\IdeaProjects\rtms-order-service" `
  --requirement-host linear.app `
  --requirement-path-prefix /cstarnext/issue/ `
  --readonly-profile `
  --project-kind rtms
```

Even after approval/resume, this profile remains readonly/dry-run and produces a
blocked write policy until a separate future safe execution policy is designed
and explicitly bound.

Inspect readonly registry entries without starting a run:

```powershell
.\scripts\agent-workflow-local.ps1 project-registry-list `
  --registry .awf-project-registry.json

.\scripts\agent-workflow-local.ps1 project-registry-show `
  --registry .awf-project-registry.json `
  --project-id rtms-order-service

.\scripts\agent-workflow-local.ps1 project-registry-validate `
  --registry .awf-project-registry.json `
  --project-id rtms-order-service
```

These commands are read-only. They summarize project kind, execution mode,
root validation, forbidden write templates, blocked write policy, and next
action without approve/resume or `workspace_write`.

Workspace root validation is evidence-based. For real-like readonly profiles the
SDK checks project-kind markers such as `pom.xml` plus `src/main/java` for
RTMS/TMS-like backend projects, and `package.json`, `src`, and `public/config`
for cstar-rtms-web-like frontend projects. It also reports missing markers,
project-id/path mismatch warnings, and a sanitized git remote summary when a
local `.git/config` is present. These checks reduce accidental misbinding, but
they are still readonly evidence and do not authorize writes.

Sanitized profile templates live under `examples/project_profiles/`:

- `rtms_like_readonly_profile.json`
- `tms_like_readonly_profile.json`
- `cstar_rtms_web_like_readonly_profile.json`

Each template uses placeholder workspace roots, safe project ids, marker
requirements, allowed read paths, conservative forbidden write paths, and a
readonly-only validation policy draft. Replace placeholders locally when binding
a profile; do not commit real production paths, credentials, tokens, cookies, or
private source snippets into templates or docs.

Readonly dogfood can then connect the registry evidence to the intake path:

```powershell
.\scripts\agent-workflow-local.ps1 start `
  --prompt "Title: COSCO package mapping`nProblem: ...`nExpected effect: ...`nAcceptance: ..." `
  --mode readonly `
  --project-profile rtms-order-service `
  --project-registry .awf-project-registry.json `
  --task-id rtms-readonly-dogfood `
  --run-root .awf-rtms-readonly-dogfood
```

This records readonly `safe_project_policy` evidence and pauses at
HumanApproval. Do not run `approve` or `resume` for real-project readonly
profiles until a future explicit safe execution policy exists.

Use the safe template smoke before binding real local workspaces:

```powershell
.\scripts\smoke-readonly-profile-templates.ps1
```

The smoke reads the three sanitized templates, derives temporary fixture
workspaces by replacing `workspace_root` with local sandbox paths, registers
each profile with `project-registry-bind`, checks `project-registry-list`,
`project-registry-show`, and `project-registry-validate`, and verifies an
approved RTMS-like run is still blocked by `SAFE_PROJECT_PROFILE_REQUIRED`.
It does not inspect, modify, approve, resume, or write any real RTMS/TMS/
cstar-rtms-web workspace. Real project onboarding must first run readonly
validation and user-confirm the workspace root/profile; this smoke is not a
production write authorization flow.

## Troubleshooting

- Bad run root: `status` returns a clear error if no tasks are found. Check
  `--run-root` and `--task-id`.
- Empty stdin: `start --stdin` returns `BLOCKED`; provide non-empty text.
- Missing file: `start --file` returns an error; verify the path exists.
- Unsupported URL: `start --url` returns `BLOCKED` unless it is a supported safe
  adapter such as Linear.
- Missing project profile/workspace: a clear requirement still returns
  `WORKSPACE_UNRESOLVED`; pass `--project-profile common-park` or a safe
  workspace binding.
- Unknown or protected write profile: `run-requirement --approve` returns
  `SAFE_PROJECT_PROFILE_REQUIRED` and `status` shows the safe policy summary.
  Bind an explicit safe project policy or fall back to readonly/dry-run.
- Forbidden target path: `workspace_write` returns `FORBIDDEN_WRITE_PATH`;
  inspect `artifacts --name safe_project_policy` and revise target files to an
  allowed fixture path.
- Resume without approval: run `approve` first.
- Reject then resume: rejected runs intentionally cannot continue to
  `workspace_write`.
- Windows temp `PermissionError`: run tests/checks with repo-local temp paths:

```powershell
$env:TMP = "C:\Users\admin\Documents\c-sdk\.tmp\pytest-tmp"
$env:TEMP = $env:TMP
$env:PYTEST_DEBUG_TEMPROOT = $env:TMP
New-Item -ItemType Directory -Force -Path $env:TMP | Out-Null
.\scripts\check-local.ps1
```

## Safe Smoke Script

A safe local smoke script is available:

```powershell
.\scripts\smoke-pm-intake-lifecycle.ps1
.\scripts\smoke-readonly-profile-templates.ps1
```

It uses fixture/common-park only, does not touch RTMS/TMS/cstar-rtms-web, does
not call real Codex/OpenAI, and does not commit or push.
