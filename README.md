# Agent Workflow Control Plane

This repository contains `agent-workflow-control-plane`, imported as
`agent_workflow_sdk`.

The initial goal is a small, testable graph/workflow control plane for
coordinating agent-like roles without connecting to real Codex, browser
automation, ChatGPT APIs, or external systems.

## Quickstart

For the product-manager intake and run lifecycle flow, see
[Quickstart: PM Intake Lifecycle](docs/pm-intake-lifecycle.md).
For the current conversation PM product boundary, see
[Conversation PM Product Baseline](docs/conversation-pm-product-baseline.md).
For a safe end-to-end chat transcript and smoke script, see
[Conversation PM Readonly Demo](docs/conversation-pm-readonly-demo.md).

The recommended user entrypoint is now conversation-first:

```powershell
.\.venv\Scripts\agent-workflow.exe chat
```

In chat, users can describe a readonly requirement, ask for status or plan
summaries, reject a paused run, and get natural-language explanations for
policy blockers. The lower-level `start`, `status`, `artifacts`, `approve`,
`resume`, and `project-registry-*` commands remain available for debugging and
automation. Real project writes are still not enabled by the chat wrapper.
Basic shell inputs are handled before PM intake: `help` shows commands,
`clear`/`cls`/`/clear` clears the visible conversation message while preserving
session state, `exit` leaves chat, and greetings such as `你好` or `nihao`
show a short welcome instead of creating a run.
General conversation is also routed before PM intake. Inputs such as `你试试`,
`说英文`, `说中文`, or `你能做什么` use the Codex SDK Conversation Answer Backend
instead of creating a run or showing a PM clarification template. The default
`--chat-backend codex` attempts the Codex SDK backend. If that backend is
unavailable, chat reports the backend error clearly and does not fall back to PM
intake or a fake answer. `--chat-backend fake` is deterministic and intended for
tests/smokes only.
When a run reaches HumanApproval, chat first shows an approval safety summary
covering the run id, stage, project profile, execution mode, safe policy,
allowed and forbidden write paths, and next choices. Only the local
fixture/common-park fake flow can continue after an explicit
`confirm safe execution`; real readonly project profiles remain blocked and do
not enter `workspace_write`.

Chat also prints a compact task card for user-facing checkpoints such as run
creation, status, plan/artifacts, blockers, clarification, and approval review.
The card summarizes task id, session id, stage, intake status, safety state,
approval state, findings, plan, risks, and next actions without dumping raw
artifacts, source, credentials, or sensitive logs.

Chat sessions are resumable:

```powershell
.\.venv\Scripts\agent-workflow.exe chat --session-id my-session
.\.venv\Scripts\agent-workflow.exe chat --resume-last
```

Session state stores only sanitized run pointers and summaries. Resuming a chat
continues the conversation context; it does not approve, resume, or authorize
real `workspace_write`.

For local install and handoff checks, see
[Release Packaging And Install Checklist](docs/release-packaging.md).

For a short current-state handoff and first readonly dogfood guide, see
[Handoff 2026-07-03](docs/handoff-20260703.md).

## Core Concepts

- `TaskSession`: LangGraph State for the task-level isolation boundary.
- `RoleSession`: a role-scoped execution identity inside a task.
- `Artifact`: the trusted State artifact and handoff object between nodes.
- `ArtifactSchema`: a lightweight contract for required fields inside
  `artifact.content`.
- `ContextPackage`: the bounded State slice passed to a node executor.
- `RoleDefinition`: the default contract for what a role may and may not do.
- `RunnerCapabilities`: the local capability declaration for a node executor.
- `StageContract`: a serializable LangGraph Node declaration of role, runner,
  sandbox, inputs, outputs, approvals, and external access needs.
- `DeliveryContract`: the requester/supplier/acceptor contract for a delivery.
- `AcceptanceResult`: the acceptor's decision on delivered artifacts.
- `RevisionRequest`: a structured request to revise a delivery.
- `AcceptanceGate`: a LangGraph Conditional Edge based on acceptance status.
- `WorkflowEngine`: the graph runtime for nodes and edges.
- `Runner`: a local node executor or external execution adapter that receives a
  `ContextPackage` and returns a `StageResult`. In this SDK it is a handoff and
  result contract, not a replacement for Codex-native code, command, or browser
  execution.

## LangGraph Terminology

The JSON DSL still uses `workflow` and `stages` for compatibility. In LangGraph
terms, a workflow file is a graph definition, each stage is a graph node,
`on` mappings are graph edges, and acceptance gates are Conditional Edges.
`TaskSession` is Graph State, `TaskCheckpoint` is a Graph Checkpoint, and
`RunEvent` / replay / report output are graph execution trace material.

Compatibility aliases are available for readers who prefer graph vocabulary:
`GraphState`, `NodeRun`, `NodeContext`, `NodeResult`, `StateArtifact`,
`GraphCheckpoint`, `ConditionalEdgeGate`, and `GraphEvent`.

## Architecture Boundary

`agent-workflow-control-plane` is the graph/workflow control plane. It validates graph
definitions, prepares bounded task context, hands work to named node executors,
stores artifacts, runs acceptance gates, records events/checkpoints, and builds
replay/report output.

Codex native capabilities are the execution plane. Code reading, file changes,
command execution, test runs, browser navigation, clicks, screenshots, page
validation, and browser-plugin interactions belong to Codex-native SDK, client,
or browser capability surfaces when a real run is explicitly authorized.

This package must not grow its own model tool surface such as `write_file`,
`apply_patch`, or `run_command`. It must not implement its own Playwright
wiring, Chrome extension protocol, clicker, screenshotter, DOM operator, or
model execution runtime. Local fake commands exist only to validate handoff
envelopes, artifact schemas, acceptance gates, replay, and reporting.

Every cross-task object carries a `task_id`. The file artifact store validates
that artifacts read for a task actually belong to that same task.

## Current Scope

Implemented in this first batch:

- Dataclass models and JSON serialization helpers.
- File-based JSON artifact storage.
- File-based task and role-session storage.
- A context builder that only loads artifacts declared by the current stage.
- Base runner abstraction and `MockRunner`.
- A minimal workflow engine with success, failed, and needs-human transitions.
- A JSON workflow loader and validator.
- Run events, JSON Lines event storage, retry policy, and dry-run planning.
- Runner registry, boundary validation, run reports, and a minimal CLI.
- Delivery and acceptance contracts that separate supplier execution success
  from requester acceptance.
- Role definitions, runner capability declarations, stage contracts, and
  standard failure types for the pre-real-runner contract layer.
- Artifact schema registry, optional artifact-store schema validation, output
  contract checks, and structured runner error summaries.
- Deterministic read-only MVP graph support for
  `requirement_snapshot -> deterministic_planner -> codex_readonly fake/handoff
  -> code_investigation or blocked_report/incomplete_report -> report`.
- A guarded `run-readonly-mvp` CLI entry that seeds a requirement snapshot and
  validates the local read-only handoff path without real Codex execution.
- A dry-guarded real read-only preview that now reports network/API environment
  key presence without printing values, so retries can distinguish endpoint or
  proxy issues from local `.codex` state problems.
- Task checkpoints, resumable mock runs, and local file task locks.
- Task summaries, event queries, execution replay, and report export commands.
- Tests covering model serialization, artifact isolation, context building, and
  a small workflow loop.

## Workflow Files

The first loader supports graph/workflow dictionaries and JSON files. YAML
files are not supported yet, because this package currently avoids runtime
third-party dependencies.

The validator checks:

- `entry` and `stages` are present.
- `entry` points to a known stage.
- Non-terminal stages define a runner.
- Non-terminal stages define a non-empty `role` and `runner`.
- Transition targets point to known stages.
- `max_stage_runs`, when provided, is a positive integer.
- `inputs` and `outputs`, when provided, are lists.
- `allowed_artifact_schemas`, when provided, is a list of non-empty strings.
- `sandbox`, when provided, is one of `read_only`, `workspace_write`,
  `full_access`, or `none`.
- `requires_approval`, `requires_browser`, and `requires_external_api`, when
  provided, are booleans.

Stage `role`, `runner`, `sandbox`, and `outputs` are graph node contract fields.
A real node executor must declare matching capabilities before it can be
admitted by the SDK. The current package ships local-only mock, deterministic
planner, and fake handoff contracts; real Codex and browser execution remain
outside this SDK.

Stages may also declare an `acceptance` gate. The gate reads one
`acceptance_result` artifact from a successful stage and routes by acceptance
status:

- `accepted` -> `on_accepted`
- `needs_revision` -> `on_needs_revision`
- `rejected` -> `on_rejected`
- `needs_human` -> `on_needs_human`

`StageResult.status=success` means a supplier node produced a declared artifact.
Only `AcceptanceResult.status=accepted` means the requester or acceptor accepted
that delivery. `max_revision_rounds` now records local revision rounds and
routes an over-limit `needs_revision` result to `on_rejected` first, or to
`on_needs_human` when no rejected target is configured. A missing or `null`
limit means unlimited revision rounds; `0` means the first revision request is
already over the limit.

An acceptance gate may also bind a local `contract` or `delivery_contract`:

```json
{
  "result_artifact": "acceptance_result",
  "contract": {
    "contract_id": "implementation-contract",
    "requester_role": "planner",
    "supplier_role": "executor",
    "acceptor_role": "reviewer",
    "deliverable_artifacts": ["execute-implementation_result"],
    "deliverable_schemas": ["implementation_result"],
    "acceptance_criteria": ["must satisfy the approved change plan"],
    "revision_schema": "revision_request",
    "max_revision_rounds": 2
  },
  "on_accepted": "final_report",
  "on_needs_revision": "repair_loop",
  "on_rejected": "human_review",
  "on_needs_human": "human_review"
}
```

This first contract binding is local validation of the contract shape and gate
metadata. It does not yet build a full cross-stage artifact lineage graph.

## Run Events and Dry Run

`WorkflowEngine` can optionally receive a `FileEventStore`. When provided, the
engine records deterministic `RunEvent` entries for stage start, completion,
failure, retry, transition, and terminal stages.

Stages can define `max_retries`. Failed stages retry deterministically until the
configured retry count is exhausted, then follow the `on.failed` transition.

`WorkflowEngine.dry_run(task)` previews the stage path that would be followed
assuming success transitions. It does not call runners, write artifacts, or
mutate the task.

## Runner Registry and Boundary Validation

`RunnerRegistry` maps workflow runner names to local runner instances or
factories. The default registry includes only `mock` and `mock_runner`.

`BoundaryValidator` checks deterministic boundaries before and after a stage:

- Context and task IDs match.
- Input and output artifacts belong to the current task.
- The requested runner is registered.
- Sandbox declarations are one of `read_only`, `workspace_write`, `full_access`,
  or `none`.
- The runner capabilities support the requested role and sandbox.
- Stages that require browser or external API access are rejected unless the
  runner declares those capabilities.
- Output artifacts must be declared in the stage outputs.
- Output artifact schemas, when present, must be declared in
  `allowed_artifact_schemas`.

## Contract Layer

The SDK includes the first pre-real-runner contract layer:

- `RoleDefinition` and `DEFAULT_ROLE_DEFINITIONS` for `planner`,
  `investigator`, `executor`, `reviewer`, `browser_tester`, and `human`.
- `RunnerCapabilities` for local runner declarations. `MockRunner` declares
  support for common local roles and `none`, `read_only`, and `workspace_write`
  sandboxes, but not browser or external API access.
- `StageContract` for serializing a stage's role, runner, sandbox, declared
  inputs and outputs, approval requirement, and external access flags.
- `FailureType` for standard failure metadata such as `validation_error`,
  `runner_not_found`, `boundary_violation`, `artifact_error`, `workflow_error`,
  `retry_exhausted`, `needs_human`, and `runner_error`.

This layer is deterministic. It does not call models, browsers, ChatGPT APIs,
or external services.

## Artifact Schemas and Runner Errors

`ArtifactSchema` is a deliberately small schema contract. It checks only that
required keys exist in `artifact.content`; it does not implement JSON Schema or
type validation.

`ArtifactSchemaRegistry` can register schemas and validate artifacts by
`schema_name` or `schema_name:version`. `default_artifact_schema_registry()`
includes first-pass schemas for:

- `requirement_snapshot`
- `requirement_analysis`
- `investigation_plan`
- `code_investigation`
- `blocked_report`
- `incomplete_report`
- `change_plan`
- `approval_record`
- `human_approval_record`
- `workspace_write_plan`
- `workspace_write_result`
- `local_validation_result`
- `flow_validation_result`
- `review_findings`
- `final_safe_conclusion`
- `rollback_plan`
- `resume_state`
- `implementation_result`
- `git_diff`
- `acceptance_review`
- `repair_request`
- `impact_review`
- `browser_test_result`
- `delivery_contract`
- `acceptance_result`
- `revision_request`
- `final_report`

`FileArtifactStore` keeps its legacy behavior by default. When constructed with
an `ArtifactSchemaRegistry`, it validates artifacts before writing them.

`RunnerError` gives failed `StageResult` objects a structured error summary:
`failure_type`, `message`, `runner_name`, `stage_id`, `retryable`, and
`details`. `RunReportBuilder` includes failed stage summaries, runner error
messages, and artifact schema summaries when those fields are present.

For the real read-only MVP path, evidence now shows the handoff can reach the
Responses API request stage. A failure such as `stream disconnected before
completion` against `https://api.openai.com/v1/responses` should be treated as
an API stream or network diagnostic, not as proof that local `.codex` tmp or
sqlite state is the active blocker. The next dry guard should confirm
proxy/network/base URL strategy before any real retry, and the recommended fix
path is not privilege escalation, arbitrary model switching, or direct `.codex`
permission edits.

## Checkpoints, Resume, and Task Locks

`TaskCheckpoint` captures resumable task state: `task_id`, `workflow_id`,
`current_stage`, `status`, `stage_run_count`, `last_stage_run_id`, `updated_at`,
and metadata.

`FileCheckpointStore` stores one checkpoint per task at
`<root>/<task_id>/checkpoint.json` and validates that loaded checkpoints belong
to the requested task.

`FileTaskLockStore` stores local task locks at `<root>/<task_id>/task.lock`.
It uses standard-library atomic file creation to prevent two local executors
from acquiring the same task at the same time. This is a local filesystem lock,
not a distributed lock and not a cross-machine coordination primitive.

`WorkflowEngine` can optionally receive a checkpoint store and lock store. It
saves checkpoints after stage progress and terminal stages, can resume from an
existing checkpoint, and releases local locks in a `finally` path after normal
completion or errors.

## Reports and CLI

`RunReportBuilder` can generate a dictionary or Markdown summary from a
`TaskSession` graph state, artifacts, and events.

Reports include acceptance summaries when `acceptance_result` or
`revision_request` artifacts are present. Execution replay surfaces acceptance
events emitted by `AcceptanceGate`. When revision events are present, reports
and replay include revision-round counts, limit-exceeded markers, contract IDs,
and requester/supplier/acceptor roles when available.

## Local-Only Usage / 本地运行模式

This repository can run as a local-only source checkout. You do not need a
remote repository, a commit, a package publish, or an editable install for the
current mock workflows.

Use the local PowerShell wrapper when the package has not been installed. The
wrapper derives the repository root from the script path, prepends `src` to
`PYTHONPATH`, and forwards all arguments to the SDK CLI:

```powershell
.\scripts\agent-workflow-local.ps1 validate-workflow examples\mock_workflow.json
.\scripts\agent-workflow-local.ps1 dry-run examples\mock_workflow.json --task-id demo
.\scripts\agent-workflow-local.ps1 run-mock examples\mock_workflow.json --task-id demo --root .awf-demo
.\scripts\agent-workflow-local.ps1 validate-workflow examples\read_only_mvp_cma_workflow.json
.\scripts\agent-workflow-local.ps1 dry-run examples\read_only_mvp_cma_workflow.json --task-id readonly-mvp-demo --root .awf-readonly-mvp-demo
.\scripts\agent-workflow-local.ps1 run-readonly-mvp examples\read_only_mvp_cma_workflow.json --task-id readonly-mvp-demo --root .awf-readonly-mvp-demo
.\scripts\agent-workflow-local.ps1 validate-workflow examples\common_park_release_full_closure_workflow.json
.\scripts\agent-workflow-local.ps1 run-full-closure-fake examples\common_park_release_full_closure_workflow.json --task-id common-park-release --root .awf-common-park-release --requirement-summary "common-park release full closure" --target-file src/crawler_platform/flow_closure.py --target-file src/crawler_platform/scheduler.py --must-inspect-path examples/local_html_list.json --feature-keyword plan_lock --feature-keyword rollback --feature-keyword publish_flow --feature-keyword "scheduler/worker split"
```

Run the local smoke check before handing off local changes:

```powershell
.\scripts\check-local.ps1
```

On Windows, run the local bootstrap first:

```powershell
.\scripts\bootstrap-local.ps1
```

That creates or refreshes `.venv` with the local development dependencies and
the optional Codex SDK extra. After bootstrap, both `check-local.ps1` and
`agent-workflow-local.ps1` resolve a Python 3 interpreter in this order:
`AGENT_WORKFLOW_PYTHON`, `.venv\Scripts\python.exe`, `py`, then `python`.
They fail closed if the only available `python` is Python 2.7. If you do not
want to create `.venv`, or your shell does not expose a usable Python 3
launcher, set:

```powershell
$env:AGENT_WORKFLOW_PYTHON="C:\path\to\python.exe"
```

`openai-codex` remains an optional extra and is not installed by default.
`bootstrap-local.ps1` installs `.[dev,codex]` into `.venv` with `uv`, while
`check-local.ps1` expects the selected Python 3 environment to already have the
test dependency `pytest` available.

If PowerShell execution policy blocks direct script execution, do not change the
system policy. Run the same check with a process-local bypass:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\check-local.ps1
```

The check script runs tests, the mock workflow CLI, `codex-readonly-check
--fake`, the read-only MVP workflow, and `codex-browser-check --fake` in source
mode. It creates `.awf-check`, `.awf-codex-readonly-check`,
`.awf-readonly-mvp-check`, `.awf-change-plan-check`,
`.awf-full-closure-check`, and `.awf-codex-browser-check` during the run and
removes them before exiting. The current local-only mode still does not connect
to Codex-native execution, Codex-native browser capabilities, ChatGPT APIs, or
external systems.

Editable install remains optional for a future packaging check. If installed,
the `agent-workflow` console script should provide the same CLI surface.

The minimal CLI is standard-library only:

```powershell
agent-workflow validate-workflow examples/mock_workflow.json
agent-workflow dry-run examples/mock_workflow.json --task-id demo
agent-workflow run-mock examples/mock_workflow.json --task-id demo --root .awf-demo
agent-workflow run-mock examples/mock_workflow.json --task-id demo --root .awf-demo --resume
agent-workflow run-mock examples/mock_workflow.json --task-id demo --root .awf-demo --use-lock
agent-workflow codex-readonly-check examples/codex_readonly_check_workflow.json --task-id demo --root .awf-codex-readonly-check --fake
agent-workflow run-readonly-mvp examples/read_only_mvp_cma_workflow.json --task-id readonly-mvp-demo --root .awf-readonly-mvp-demo
agent-workflow validate-workflow examples/read_only_mvp_cma_real_workflow.json
agent-workflow codex-browser-check examples/codex_browser_check_workflow.json --task-id demo --root .awf-codex-browser-check --fake
agent-workflow run-full-closure-fake examples/common_park_release_full_closure_workflow.json --task-id common-park-release --root .awf-common-park-release
```

For a Linear-backed real requirement, pass the issue URL directly to the CLI and
enable the explicit fetch gate. The local process reads Linear through the
`LINEAR_API_KEY` environment variable; without that key it writes a blocked
intake artifact instead of silently relying on an external assistant read:

```powershell
$env:LINEAR_API_KEY="<your-linear-api-key>"
agent-workflow intake-requirement-link --task-id AI-200 --root .awf-ai-200 --url "https://linear.app/cstarnext/issue/AI-200/..." --fetch-linear
agent-workflow run-change-plan examples/change_plan_rtms_pilot_workflow.json --task-id AI-200 --root .awf-ai-200 --requirement-url "https://linear.app/cstarnext/issue/AI-200/..." --fetch-linear --target-file D:\IdeaProjects\rtms-order-service --must-inspect-path D:\IdeaProjects\rtms-order-service --feature-keyword cosco_package_unit_export
```

For the AI-200 conversation flow, users do not need to hand-type a long sequence
of chat commands. Ask Codex to run the one-click dogfood, or run this local
readonly script directly:

```powershell
.\scripts\smoke-conversation-pm-ai200-one-click-dogfood.ps1
```

It creates an isolated `.awf-oneclick-dogfood\ai200-<timestamp>` session, writes
a UTF-8 input file, runs `agent-workflow chat --chat-backend codex`, captures a
raw and sanitized transcript, stores rendered terminal evidence, parses the
result into `parsed_result.json`, and reports PASS/FAIL. The script checks
`LINEAR_API_KEY` availability without printing the token. It does not approve,
resume, perform `workspace_write`, or modify RTMS/TMS/cstar-rtms-web. Real
write execution remains closed behind the normal approval and safe-project
policy gates.

For a more natural Codex entrypoint, install the repo skill and then ask Codex
to use `agent-workflow-sdk-interface`:

```powershell
.\scripts\install-agent-workflow-sdk-skill.ps1
```

After installation, ordinary users do not need to remember script paths or chat
flags. They can ask Codex to use the Agent Workflow SDK interface to run the
AI-200 one-click dogfood or perform a readonly Linear requirement analysis.

The CLI supports local graph/workflow runs and guarded `codex-readonly-check` and
`codex-browser-check` entries. The fake check paths do not call Codex-native
execution, ChatGPT APIs, Chrome automation, browser plugins, or external
systems.

## Full Closure Release Workflow

`run-full-closure-fake` is the local release-readiness path for the SDK's
approval/write/validation/review/conclusion contract. It keeps real execution
out of the SDK and produces typed artifacts for the full stage sequence:

```text
change_plan -> human_approval -> workspace_write -> local_validation
-> flow_validation -> reviewer_gate -> final_safe_conclusion
```

The supported release fixture is common-park:

```powershell
.\scripts\agent-workflow-local.ps1 validate-workflow examples\common_park_release_full_closure_workflow.json
.\scripts\agent-workflow-local.ps1 run-full-closure-fake examples\common_park_release_full_closure_workflow.json --task-id common-park-release --root .awf-common-park-release --requirement-summary "common-park release full closure" --target-file src/crawler_platform/flow_closure.py --target-file src/crawler_platform/scheduler.py --must-inspect-path examples/local_html_list.json --feature-keyword plan_lock --feature-keyword rollback --feature-keyword publish_flow --feature-keyword "scheduler/worker split"
```

The fake path validates `human_approval_record`, `safe_project_policy`,
`workspace_write_plan`, `workspace_write_result`, `local_validation_result`,
`flow_validation_result`, `review_findings`, `final_safe_conclusion`,
`rollback_plan`, and `resume_state` contracts. It does not call Codex, OpenAI,
ChatGPT APIs, browsers, production systems, databases, or external services. It also does not
read credentials or print raw source, diffs, full logs, request/response bodies,
absolute local paths, cookies, tokens, or browser storage material.

`HumanApproval` is not the only write gate. `workspace_write` also requires a
passing `safe_project_policy`; unknown project profiles and RTMS/TMS/
cstar-rtms-web style profiles remain blocked by default. The readonly profile
registry can record real project identity, kind, workspace root validation,
allowed read paths, forbidden write templates, and a validation policy draft,
but it does not authorize real business workspace writes.

Use `project-registry-list`, `project-registry-show`, and
`project-registry-validate` to inspect registry entries and root validation
without starting a run or entering `workspace_write`.
Sanitized readonly profile templates for RTMS-like, TMS-like, and
cstar-rtms-web-like projects live in `examples/project_profiles/`; they use
placeholder paths and remain no-write examples only.

To dogfood the templates without touching real RTMS/TMS/cstar-rtms-web
workspaces, run:

```powershell
.\scripts\smoke-readonly-profile-templates.ps1
```

The smoke derives temporary fixture workspaces from the sanitized templates,
runs `project-registry-bind`, `project-registry-list`, `project-registry-show`,
and `project-registry-validate`, then verifies an approved run is still blocked
with `SAFE_PROJECT_PROFILE_REQUIRED` and no `workspace_write`.

Before binding a real local project, use the manual checklist in
`docs/real-project-readonly-onboarding.md` to confirm workspace root,
project kind, marker evidence, forbidden paths, and readonly/no-write gates.

Detailed release guidance lives in `docs/full-closure.md`.

## Codex Read-Only Handoff Scaffold

`CodexReadOnlyRunner` is a safe local contract scaffold for read-only
investigation handoff and artifact parsing. It is intentionally inert by
default and does not perform repository inspection itself:

- It does not install or import `openai_codex`.
- It does not call `codex.exe`.
- It does not access the network.
- It does not trigger login or authorization.
- It does not read or print credential files, API keys, tokens, cookies, or
  refresh tokens.

The runner supports only the `investigator` role and the `read_only` sandbox.
Its capabilities declare workspace reads as allowed, workspace writes as
forbidden, browser access as disabled, and external API access as disabled.

Tests use a fake executor as a local contract harness:

```python
import json

from agent_workflow_sdk import RunnerRegistry, register_codex_readonly_runner


def fake_executor(prompt, context):
    return json.dumps(
        {
            "files": ["src/agent_workflow_sdk/runners/base.py"],
            "findings": ["BaseRunner is the runner entry point."],
        }
    )


registry = register_codex_readonly_runner(RunnerRegistry(), executor=fake_executor)
```

If no executor is supplied, `CodexReadOnlyRunner.run(...)` returns a failed
`StageResult` with a `RunnerError` instead of attempting any real Codex call.

`examples/codex_readonly_fake_workflow.json` documents a future workflow shape,
but the default CLI registry does not register `codex_readonly`; use it as a
reference or in tests with an explicitly registered fake executor.

`codex-readonly-check` is the first controlled CLI entry for this handoff
contract:

```powershell
.\scripts\agent-workflow-local.ps1 validate-workflow examples\codex_readonly_check_workflow.json
.\scripts\agent-workflow-local.ps1 codex-readonly-check examples\codex_readonly_check_workflow.json --task-id demo --root .awf-codex-readonly-check --fake
```

The `--fake` mode explicitly registers a deterministic fake executor and writes
a `code_investigation` artifact. It validates the read-only investigation
artifact protocol and future Codex handoff envelope; it is not a file scanner or
model execution runtime. It does not import `openai_codex`, install
dependencies, use the network, authenticate, or run a real Codex prompt. The
normal default runner registry still does not include a Codex-capable adapter,
so ordinary `run-mock` cannot accidentally trigger Codex.

## Read-Only MVP

`run-readonly-mvp` is a local demo path for the Agent Workflow Control Plane read-only
MVP. It wires this deterministic chain:

```text
requirement_snapshot -> deterministic_planner -> codex_readonly fake/handoff
-> code_investigation or blocked_report/incomplete_report -> report
```

`DeterministicPlannerRunner` is a local template node. It reads only the
declared `requirement_snapshot` input artifact and emits an `investigation_plan`
with deterministic steps. It does not call an LLM, Codex, ChatGPT, a browser,
the network, or any external API. If the requirement snapshot is missing and the
stage declares `blocked_report`, it closes the graph with a `blocked_report`
instead of improvising hidden state.

`CodexReadOnlyRunner` now prioritizes an incoming `investigation_plan` when it
builds the read-only handoff prompt. By default the MVP CLI registers it with
the same deterministic fake executor used by the local handoff smoke path, so
the run produces `code_investigation` without repository scanning, model
execution, network access, or `codex.exe`. If an injected executor returns
invalid or incomplete investigation JSON and the stage declares
`incomplete_report`, the runner emits that failure-closure artifact.
If the injected executor raises a runtime error before a valid investigation can
be produced, the runner keeps the stage failed and emits `blocked_report` when
the stage declares it; otherwise it falls back to `incomplete_report`.

`blocked_report` and `incomplete_report` are terminal-quality failure closure
artifacts. They make missing requirements and incomplete runner output explicit
for reports and human follow-up instead of treating a failed node as an
unstructured exception.

This MVP still does not implement `workspace_write`, real browser execution,
full HumanApproval/Executor/Reviewer roles, a LangGraph runtime dependency, or
a replacement for `WorkflowEngine`. The ChatGPT webpage remains the supervision
layer for high-level task review and loop control, so the SDK does not turn all
planning and review thinking into Codex usage.

Codex-native read-only mode is gated by explicit flags. The local default stays
fake/local:

```powershell
agent-workflow run-readonly-mvp examples\read_only_mvp_cma_workflow.json --task-id readonly-mvp-demo --root .awf-readonly-mvp-demo
```

The full MVP chain can be pointed at the optional Python SDK only after an
explicit user decision to consume Codex usage and send workspace content. The
real execution command requires the capability flag pair plus the final
confirmation flag:

```powershell
agent-workflow run-readonly-mvp examples\read_only_mvp_cma_real_workflow.json --task-id readonly-mvp-real --root .awf-readonly-mvp-real --use-python-sdk --allow-external-api --confirm-real-codex-call
```

Before running that command, use the dry guard to preview the exact handoff
without consuming Codex usage:

```powershell
agent-workflow run-readonly-mvp examples\read_only_mvp_cma_real_workflow.json --task-id readonly-mvp-real --root .awf-readonly-mvp-real --prepare-real-run --use-python-sdk --allow-external-api
```

`--prepare-real-run` does not execute the workflow, call Codex, create task run
artifacts, install dependencies, or access the network. It validates the real
workflow boundary and prints a `real_run_confirmation` packet with workflow,
task, root, mode, model strategy, usage warning, allowed outputs, forbidden
capabilities, failure closure rules, and the next real command draft. The draft
command includes `--confirm-real-codex-call` and still requires a separate
explicit user confirmation before execution.
Do not use `54.min` as the default model suggestion; it is known not to be
supported for the current ChatGPT account. Omitting `--model` lets Codex choose
its default model, but that can still hit account or quota limits.
For the current supervised real-readonly path, use
`gpt-5.3-codex-spark` when a model override is required.

A real Codex SDK read-only call can fail before model reasoning if the local
Codex state runtime cannot initialize, for example when sqlite state under the
local `.codex` home conflicts with read-only sandboxing. That failure must close
as `blocked_report` or `incomplete_report`, not as success and not as an opaque
artifact-free exception. Do not work around it by escalating privileges,
switching to unrelated models, or blindly retrying real calls. Resolve the local
Codex state/sandbox write conflict before the next real invocation.

The real-mode CLI also exposes a runtime configuration pass-through for
controlled dry-guard experiments:

```powershell
agent-workflow run-readonly-mvp examples\read_only_mvp_cma_real_workflow.json --task-id readonly-mvp-real --root .awf-readonly-mvp-real --prepare-real-run --use-python-sdk --allow-external-api --model gpt-5.3-codex-spark --codex-config windows.sandbox=unelevated --codex-process-cwd C:\path\to\repo
```

`--codex-config KEY=VALUE` is passed as a Codex config override.
`--codex-env KEY=VALUE` is passed to the Codex runtime process environment, but
dry guard output shows only the key and redacts the value. Both options reject
keys containing `token`, `key`, `secret`, `cookie`, `auth`, or `credential`.
This pass-through is only a safe way to prepare the next experiment; it does not
mean the `.codex` sqlite state conflict is solved. Do not pass credentials
through these flags, and keep using `--prepare-real-run` before any real call.

The lower-level single-stage check remains available:

```powershell
agent-workflow codex-readonly-check examples\codex_python_sdk_future_workflow.json --task-id demo --root .awf-real-codex --use-python-sdk --allow-external-api --confirm-real-codex-call
```

Both `--use-python-sdk` and `--allow-external-api` are required together to
enable the real SDK capability. Passing only one flag is rejected. Actual
execution also requires `--confirm-real-codex-call`; missing that flag fails
closed because a real call may consume Codex usage and send workspace content.
`--model` is accepted only when both real mode flags are present. A real stage must declare
`requires_external_api=true`, must use `sandbox=read_only`, and must not require
browser execution. Codex-native execution still requires separate user
authorization, optional dependency installation, network access, completed
authentication, and available account/model quota. The dry guard remains
read-only from the CLI's perspective and does not perform the real handoff.

The SDK is the graph/workflow control plane. Codex-native SDK/client capabilities are
the execution plane. This package must not implement its own model tool surface
such as `write_file`, `apply_patch`, or `run_command`; repository reads and
file edits in future real runs belong to explicitly authorized Codex-native
execution stages.

Before adding a Codex-native handoff adapter, decide and document:

- Python package versus CLI / `codex.exe`.
- Authentication mode.
- Whether the runner requires external API or network access.
- How read-only sandboxing is enforced beyond prompt instructions.

## Codex Browser Handoff Scaffold

`codex-browser-check` is a guarded local entry for rehearsing the browser test
handoff path and `browser_test_result` contract. The current supported path is
fake-only:

```powershell
.\scripts\agent-workflow-local.ps1 validate-workflow examples\codex_browser_check_workflow.json
.\scripts\agent-workflow-local.ps1 codex-browser-check examples\codex_browser_check_workflow.json --task-id demo --root .awf-codex-browser-check --fake
```

`--fake` explicitly registers `codex_browser_fake` for that command only. It
generates a `browser_test_result` artifact with `status`, `tested_url`, `steps`,
`actual_results`, `issues`, `screenshots`, `console_errors`, `network_errors`,
and `summary`. This validates the browser result contract and handoff envelope;
it does not represent real browser execution. It does not open Chrome, call
browser plugins, use Playwright, use Computer Use, access the network,
authenticate, or run a real Codex prompt. The default runner registry still
does not include any browser-capable adapter, so ordinary `run-mock` cannot
accidentally trigger this path.

Future Codex-native browser mode is intentionally gated:

```powershell
agent-workflow codex-browser-check examples/codex_browser_check_workflow.json --task-id demo --root .awf-real-browser --use-codex-browser --allow-browser --allow-external-api
```

All three real-mode flags are required together. Passing only one browser flag
is rejected, and `--allow-external-api` without full browser authorization is
also rejected. The current implementation still refuses to execute real browser
mode because real browser execution belongs to Codex-native browser capability,
not to this control-plane package.

The SDK is the graph/workflow control plane. Codex-native browser capability is the
execution plane. This package must not implement its own browser automation
surface such as Playwright wiring, Chrome extension protocols, clickers, DOM
operators, or screenshot tools. Browser validation in a future real run belongs
to an explicitly authorized Codex-native browser handoff with browser and site
permissions, and authentication when needed.

## Future Python Codex SDK Adapter

The current primary direction for real execution is the Codex-native ecosystem.
The optional Python `openai-codex` SDK adapter is one future handoff surface;
CLI / `codex.exe` support is reserved as a future fallback and is not
implemented in this repository yet.

This package now includes a safe optional adapter:

- `CodexPythonSdkExecutor` lazy-imports `openai_codex` only when called.
- `openai-codex` is an optional extra named `codex`, not a default dependency.
- Missing SDK installation raises a clear `RunnerExecutionError`.
- SDK exceptions and empty final responses are converted to bounded runner
  errors without echoing prompts, keys, tokens, cookies, or credential contents.
- Tests use fake SDK objects only; they do not install dependencies, access the
  network, authenticate, or run a real Codex prompt.

The default `CodexReadOnlyRunner` still declares
`can_call_external_api=False`. External API capability is opt-in only, for
example by explicitly registering a runner through
`register_codex_python_readonly_runner(...)`. The default registry does not
include this adapter, so local mock workflows remain offline and deterministic.
The `codex-readonly-check` command and the `run-readonly-mvp` real-mode flags
register a Codex handoff adapter only for that explicit command invocation.
Fake/local modes register only deterministic local contract harnesses.

When a future user explicitly authorizes real Codex execution, installation can
use the optional extra:

```powershell
pip install "agent-workflow-control-plane[codex]"
```

Do not install that extra for the current local mock workflows.

`examples/codex_python_sdk_future_workflow.json` is a single-stage SDK handoff
example for `codex-readonly-check`. `examples/read_only_mvp_cma_real_workflow.json`
is the full read-only MVP chain example for `run-readonly-mvp` real mode. Both
require explicit real-mode flags and must not be run as real Codex calls without
`--confirm-real-codex-call`. Use `run-readonly-mvp --prepare-real-run` first to
review the confirmation packet and command draft. The dry guard does not need
the confirmation flag because it cannot call Codex; the command draft it prints
includes the confirmation flag for the eventual real run.
The current real-mode model strategy is `gpt-5.3-codex-spark`; if local Codex
state initialization fails, fix the state/sandbox configuration before retrying
and do not substitute a different model as a diagnostic shortcut.
Runtime config pass-through (`--codex-config`, `--codex-env`, and
`--codex-process-cwd`) is available only with
`--use-python-sdk --allow-external-api`. It should be used to inspect and plan a
candidate fix through dry guard before any real Codex SDK call.

`run-mock --resume` resumes from a saved checkpoint when one exists.
`run-mock --use-lock` enables the local task lock for the run.

Additional local observability commands:

```powershell
agent-workflow list-tasks --root .awf-demo
agent-workflow show-task --root .awf-demo --task-id demo
agent-workflow list-events --root .awf-demo --task-id demo --event-type terminal
agent-workflow replay --root .awf-demo --task-id demo
agent-workflow export-report --root .awf-demo --task-id demo --format markdown
agent-workflow export-report --root .awf-demo --task-id demo --format json --output .awf-demo/report.json
```

`replay` is an audit view built from local task, event, artifact, and checkpoint
records. It does not re-run the workflow or call a runner.

The multi-role mock example uses the same local mock runner while exercising a
planner -> investigator -> executor -> reviewer -> browser_tester -> final
report flow:

```powershell
agent-workflow validate-workflow examples/multi_agent_mock_workflow.json
agent-workflow dry-run examples/multi_agent_mock_workflow.json --task-id demo
agent-workflow run-mock examples/multi_agent_mock_workflow.json --task-id demo --root .awf-demo
```

The acceptance mock example exercises a supplier delivery followed by an
acceptor decision:

```powershell
agent-workflow validate-workflow examples/acceptance_mock_workflow.json
agent-workflow dry-run examples/acceptance_mock_workflow.json --task-id demo
agent-workflow run-mock examples/acceptance_mock_workflow.json --task-id demo --root .awf-demo
```

In that example the executor stage can succeed while the reviewer stage decides
whether the delivery is accepted, needs revision, rejected, or needs a human.
Planner, reviewer, or human roles can act as the requester or acceptor;
executor, investigator, or browser tester roles can act as suppliers depending
on the delivered artifact.

## Current Capability Boundary

The package currently provides local deterministic graph/workflow infrastructure:

- Task/session/artifact/event/checkpoint/lock stores.
- Graph/workflow validation, dry-run planning, mock execution, retry, and resume.
- Node executor capability declarations and boundary validation.
- Delivery, revision, acceptance-gate contracts, and local revision-round
  enforcement.
- Artifact schema contracts and structured runner errors.
- Local reports, execution replay, and observability CLI commands.

Still not implemented:

- Authorized Codex-native SDK/client handoff execution.
- Full delivery-contract graph validation across all upstream artifact lineage.
- Codex-native browser handoff beyond local fake contract smoke.
- ChatGPT/API calls.
- Distributed locks or cross-machine coordination.
- Full JSON Schema validation.
- YAML workflow loading.
- Publishing, pull requests, or external system integrations.

## Future Real Handoff Principles

Real handoff adapters should be added only after this local boundary remains
stable. Every real node executor or external execution adapter must:

- Declare `RunnerCapabilities` before registration.
- Respect `BoundaryValidator` decisions.
- Return `StageResult`.
- Output only declared `Artifact` objects.
- Preserve `task_id` isolation.
- Avoid reading or writing another task's artifacts, events, sessions,
  checkpoints, or locks.

Architecture notes live in `docs/architecture.md`. Full closure release
guidance lives in `docs/full-closure.md`. Future runner interface requirements
live in `docs/runner-contract.md`.

## Pre-Submit Checklist

```powershell
py -m pytest
agent-workflow validate-workflow examples/mock_workflow.json
agent-workflow dry-run examples/mock_workflow.json --task-id demo
agent-workflow run-mock examples/mock_workflow.json --task-id demo --root .awf-demo
```

The example workflow declares its stage contract fields explicitly:

```json
{
  "role": "executor",
  "runner": "mock",
  "sandbox": "workspace_write",
  "inputs": ["plan-plan"],
  "outputs": ["implementation"],
  "allowed_artifact_schemas": ["implementation_result"]
}
```

Not implemented yet:

- Authorized Codex-native SDK/client handoff execution.
- Codex-native browser handoff beyond local fake contract smoke.
- ChatGPT/API calls.
- External systems, publishing, pull requests, or complex concurrency.

## Run Tests

Use the Python launcher if `python` or `pytest` are not directly on `PATH`:

```powershell
py -m pytest
```
