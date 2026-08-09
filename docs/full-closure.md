# Full Closure Release Workflow

Full closure is the release-readiness path for the Agent Workflow Control Plane
plane. It is local, deterministic, and fake/sandbox-safe by default. It does
not call Codex, OpenAI, ChatGPT APIs, browsers, production systems, databases,
or external services.

The supported release fixture is common-park. Use it to validate the full
approval/write/validation/review/conclusion contract without touching protected
business repositories.

## Quickstart

From a source checkout:

```powershell
.\scripts\agent-workflow-local.ps1 validate-workflow examples\common_park_release_full_closure_workflow.json
.\scripts\agent-workflow-local.ps1 dry-run examples\common_park_release_full_closure_workflow.json --task-id common-park-release
.\scripts\agent-workflow-local.ps1 run-full-closure-fake examples\common_park_release_full_closure_workflow.json --task-id common-park-release --root .awf-common-park-release --requirement-summary "common-park release full closure" --target-file src/crawler_platform/flow_closure.py --target-file src/crawler_platform/scheduler.py --must-inspect-path examples/local_html_list.json --feature-keyword plan_lock --feature-keyword rollback --feature-keyword publish_flow --feature-keyword "scheduler/worker split"
```

The command seeds `requirement_snapshot` and `code_investigation` artifacts,
registers deterministic local full-closure runners, validates artifact schemas,
and prints a report. It does not inspect or modify the external common-park
workspace. The fixture names the common-park project shape so release checks
stay bounded and reproducible.

## Stage Contract

The full closure workflow uses these stages:

- `change_plan`: reads the seeded requirement and investigation artifacts,
  then emits a `change_plan` or `blocked_report`.
- `human_approval`: records an explicit `human_approval_record` before any
  workspace-write stage can continue.
- `workspace_write`: emits `workspace_write_plan`, `workspace_write_result`,
  and `rollback_plan` in fake/sandbox-safe mode.
- `local_validation`: emits `local_validation_result` with pass/fail/skip
  checks and redacted log summary.
- `flow_validation`: emits `flow_validation_result` for lock, transfer,
  cancel, rollback, disabled-state, confirmation, and illegal-order guards.
- `reviewer_gate`: emits adversarial `review_findings`.
- `final_safe_conclusion`: emits `final_safe_conclusion` or a resumable blocker.

Every non-terminal stage declares `role`, `runner`, `sandbox`, `inputs`,
`outputs`, `allowed_artifact_schemas`, and explicit transitions.

## Artifact Schemas

Full closure relies on these local schemas:

- `human_approval_record`
- `workspace_write_plan`
- `workspace_write_result`
- `local_validation_result`
- `flow_validation_result`
- `review_findings`
- `final_safe_conclusion`
- `rollback_plan`
- `resume_state`

Schema validation checks required keys only; it intentionally does not become a
general JSON Schema engine.

## Safe Conclusion Payload

`final_safe_conclusion` is designed for supervision handoff summaries. It must
include what was done, validation performed, validation result, remaining
blockers, resume point, recommended verdict, and a safety summary.

It must not include source code, diffs, full logs, request or response bodies,
absolute local paths, business data, credentials, cookies, tokens, or browser
storage material. Raw evidence stays local.

## Failure, Resume, And Rollback

Any recoverable blocker should emit `blocked_report` and, when declared,
`resume_state`. The resume artifact records `current_stage`, `blocker`,
`next_action`, and `resume_point`.

`rollback_plan` is metadata only in fake/sandbox-safe mode. It documents the
allowed rollback target set and follow-up checks; it does not perform a
destructive revert.

## Release Checklist

Before handing off a release-readiness result:

```powershell
.\.venv\Scripts\python.exe -m pytest tests
.\scripts\check-local.ps1
.\scripts\agent-workflow-local.ps1 run-full-closure-fake examples\common_park_release_full_closure_workflow.json --task-id common-park-release --root .awf-common-park-release --requirement-summary "common-park release full closure" --target-file src/crawler_platform/flow_closure.py --target-file src/crawler_platform/scheduler.py --must-inspect-path examples/local_html_list.json --feature-keyword plan_lock --feature-keyword rollback --feature-keyword publish_flow --feature-keyword "scheduler/worker split"
```

The expected local result is a completed task with seven stage runs and the
typed artifacts listed above. Any external model call, production access,
database write, commit, push, credential read, or raw evidence upload is out of
scope for this fake release workflow.
