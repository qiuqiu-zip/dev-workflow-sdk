# Runner Contract

Runner contracts describe LangGraph Node executors and external execution
adapters. Future real node adapters, including Codex-native handoff adapters,
must satisfy the same local contract used by `MockRunner`.

## Required Interface

Node executors implement:

```python
run(context: ContextPackage) -> StageResult
```

The node executor must not read or write artifacts outside `context.task_id`.

## Capabilities

Each node executor must declare `RunnerCapabilities` before it is registered:

- Supported roles.
- Supported sandboxes.
- Whether it can read or write the workspace.
- Whether it can use a browser.
- Whether it can call external APIs.
- Whether it supports streaming or resume.

`BoundaryValidator` rejects a node if the declared role, sandbox, browser
requirement, or external API requirement is not supported by the executor.

## Results

Each node executor returns `StageResult`.

Successful results may include declared `Artifact` outputs. Artifact names must
match `stage.outputs`, or artifact schemas must match
`stage.allowed_artifact_schemas`. The DSL keeps the `stage` field names while
the runtime treats those entries as graph node definitions.

Node execution success is not the same as requester acceptance. `StageResult`
describes whether a node executor produced outputs. `AcceptanceResult`
describes whether those outputs were accepted, need revision, were rejected, or
need a human decision.

Failed results should include:

- `failure_type`
- `message`
- `runner_error`

`RunnerError` should include the executor name, node/stage ID, retryability, and any
bounded details needed for reporting.

## External Boundaries

Real Codex-native browser or API handoffs are external execution adapters. When
added, they must still obey:

- Task ID isolation.
- Declared artifact outputs.
- Declared node executor capabilities.
- Sandbox declarations.
- No direct access to another task's artifacts, events, sessions, checkpoints,
  or locks.

LangGraph Nodes can call Codex-native SDK/client or browser capability surfaces
through explicitly authorized adapters. This SDK does not turn node executors
into a self-hosted function-calling runtime, and it does not implement the
Codex SDK, browser extension, Playwright, or command execution plane.

## Delivery Acceptance Contract

The SDK models delivery acceptance as a first-class local contract:

- `DeliveryContract` identifies requester, supplier, acceptor, deliverables,
  schemas, criteria, revision schema, and revision-round policy.
- `AcceptanceResult` carries the acceptor decision and any issues, requested
  changes, blocking questions, or accepted artifacts.
- `RevisionRequest` carries the structured work request from acceptor back to
  supplier.
- `AcceptanceGate` maps `accepted`, `needs_revision`, `rejected`, and
  `needs_human` as a graph Conditional Edge.

A node with an `acceptance` config reads a single `acceptance_result` artifact
after the executor succeeds. The graph runtime then routes by the acceptance
status rather than by node success alone. `needs_revision` is not treated as
executor failure; it is a successful acceptance node that asks for a repair
branch.

`max_revision_rounds` is enforced locally for `needs_revision` acceptance
results. The engine counts rounds by task ID, acceptance stage ID, and contract
ID. If the next revision round exceeds the configured limit, the graph routes
to `on_rejected`; if that target is absent it routes to `on_needs_human`; if
both are absent it raises a clear workflow error. Missing or `null`
`max_revision_rounds` means unlimited revisions, while `0` means the first
revision request is over the limit.

An acceptance config can bind a local delivery contract with `contract` or
`delivery_contract`. The validator checks contract ID, requester/supplier/
acceptor roles, deliverable artifact/schema lists, acceptance criteria, optional
revision schema, and max-round conflicts. The first version does not construct a
full artifact lineage graph across all graph nodes.

The acceptance contract and fake check commands are still local-only. They do
not call Codex-native execution, Chrome automation, browser plugins, ChatGPT
APIs, or external systems.

## Full Closure Runners

`register_full_closure_runners(...)` registers deterministic local runners for
release-readiness workflow stages:

- `human_approval`
- `workspace_write`
- `local_validation`
- `browser_or_flow_validation`
- `reviewer_gate`
- `final_safe_conclusion`

The write runner requires a `human_approval_record` before it can produce a
`workspace_write_result`. In fake mode it records the approved write envelope
without mutating the target workspace. `rollback_plan` and `resume_state`
artifacts are metadata for safe continuation and failure closure; they are not
destructive revert operations.

The supported release fixture is common-park. Use
`examples/common_park_release_full_closure_workflow.json` and
`run-full-closure-fake` to validate the stage and artifact contracts locally.

## Codex Read-Only Handoff Scaffold

`CodexReadOnlyRunner` is a safe scaffold for read-only investigation handoff and
artifact parsing. It does not import `openai_codex`, does not call `codex.exe`,
does not access the network, and does not trigger login or authorization. Tests
inject a fake executor as a contract harness instead.

The scaffold declares:

- `supported_roles=["investigator"]`
- `supported_sandboxes=["read_only"]`
- `can_read_workspace=True`
- `can_write_workspace=False`
- `can_use_browser=False`
- `can_call_external_api=False`

If no executor is injected, the runner returns a failed `StageResult` with a
`RunnerError` instead of attempting a real Codex call.

The prompt builder must use only the provided `ContextPackage`, including
declared input artifacts and role boundaries. It must not read environment
variables, credentials, cookies, or arbitrary history.
When an `investigation_plan` artifact is present, the prompt builder must
prioritize that plan over generic investigation phrasing so the read-only
handoff follows the planner output.

The executor output is parsed as JSON and converted into a `code_investigation`
artifact. At minimum the output must include:

- `files`
- `findings`

Optional fields include `logic_summary`, `entry_points`, `call_chain`,
`plan_mapping`, `unknowns`, `risks`, and `confidence`.

If executor output is invalid JSON or omits the required `files` and `findings`
fields, the runner should emit `incomplete_report` when the stage declares that
output. This gives reports a structured failure closure instead of an opaque
runner failure.
If the executor raises before producing parseable output, the runner must keep
the stage failed and preserve `runner_error`. When the stage declares
`blocked_report`, the runner should also emit that artifact with `blocked_at`,
`reason`, `missing_artifacts`, `next_action`, and `retryable`; if only
`incomplete_report` is declared, it may use that schema for the same closure.

Before any Codex-native handoff adapter is added, the user must explicitly
confirm:

- Python package versus CLI / `codex.exe` integration.
- Authentication mode.
- Whether the runner requires external API/network access.
- How read-only sandboxing is enforced beyond prompt instructions.

## Read-Only MVP Runner Chain

The read-only MVP chain is:

```text
requirement_snapshot -> deterministic_planner -> codex_readonly fake/handoff
-> code_investigation or blocked_report/incomplete_report -> report
```

`DeterministicPlannerRunner` is a local template node, not an LLM, Codex, or
browser executor. It reads the declared `requirement_snapshot` input artifact
from `ContextPackage` and emits an `investigation_plan` with deterministic
steps. If the requirement artifact is missing and the stage declares
`blocked_report`, it returns that artifact as a failure closure.

`run-readonly-mvp` seeds a `requirement_snapshot`, registers
`DeterministicPlannerRunner`, and registers `CodexReadOnlyRunner` with a fake
executor by default. The default command validates the local handoff chain and
report surface without installing dependencies, using the network, calling
`codex.exe`, opening Chrome, invoking browser plugins, or sending a real Codex
prompt.

The same CLI has a guarded real SDK entry:

```powershell
.\scripts\agent-workflow-local.ps1 run-readonly-mvp examples\read_only_mvp_cma_real_workflow.json --task-id readonly-mvp-real --root .awf-readonly-mvp-real --use-python-sdk --allow-external-api --confirm-real-codex-call
```

That command must be treated as a draft until the user explicitly confirms
Codex usage. `--use-python-sdk` and `--allow-external-api` must appear together
to enable the real SDK capability, and actual execution also requires
`--confirm-real-codex-call`. Missing confirmation fails closed because a real
Codex call may consume usage and send workspace content. `--model` is accepted
only with the capability pair. In real mode the MVP registry keeps
`DeterministicPlannerRunner` local and registers `codex_readonly` through
`CodexPythonSdkExecutor(model=...)` with external API capability enabled. The
workflow stage must declare `requires_external_api=true` and `sandbox=read_only`;
browser execution and workspace writes are rejected.
On Windows, the wrapper resolves Python 3 in this order:
`AGENT_WORKFLOW_PYTHON`, `.venv\Scripts\python.exe`, `py`, then `python`. If
the only visible `python` is Python 2.7, the wrapper must reject it and ask for
an explicit Python 3 path.
For local development, prefer `.\scripts\bootstrap-local.ps1` so `.venv` is
created in-repo and populated with `.[dev,codex]` through `uv` before local
checks or dry guards are run.

Before the real command is executed, use the dry guard:

```powershell
.\scripts\agent-workflow-local.ps1 run-readonly-mvp examples\read_only_mvp_cma_real_workflow.json --task-id readonly-mvp-real --root .awf-readonly-mvp-real --prepare-real-run --use-python-sdk --allow-external-api
```

`--prepare-real-run` requires the real-mode flag pair but does not run the
workflow, create task artifacts, call Codex, install dependencies, use the
network, or run `codex.exe`. It validates the real workflow boundary and prints a
`real_run_confirmation` packet plus the next real command draft. The dry guard
does not need `--confirm-real-codex-call`; the next command draft must include
that flag. The packet's
required fields are `workflow`, `task_id`, `root`, `mode`, `sandbox`,
`external_api`, `codex_usage_warning`, `model`, `allowed_outputs`,
`not_allowed`, and `next_command`. Optional fields include
`expected_artifacts`, `failure_closure`, `retryable`, and `notes`.

The failure closure rules must be explicit and must not turn real SDK problems
into success. Unsupported models, quota exhaustion, and SDK runtime errors route
to a blocked or incomplete report path or `needs_human`; invalid JSON and
missing `files`/`findings` route to `incomplete_report` when declared. `54.min`
is known to be unsupported for the current ChatGPT account and should not be
used as the default suggestion. Omitting `--model` uses Codex's default model
selection, which can still hit account or quota limits.
For the current supervised path, the intended explicit model override is
`gpt-5.3-codex-spark`.

Real SDK failure closure should classify common blocker shapes before emitting a
report artifact. In particular, `stream disconnected before completion` against
`https://api.openai.com/v1/responses` indicates the real handoff already reached
the API stream layer, so the next action should point to network/proxy/base URL
checks instead of a generic `.codex` state diagnosis. Local sqlite or
`.codex\tmp\arg0` failures remain separate state-path blockers.

Real Codex SDK read-only execution may fail before any model response if local
state runtime initialization cannot write sqlite state under the local `.codex`
home while the handoff is constrained as read-only. Treat that as a local
state/sandbox blocker: emit `blocked_report` or `incomplete_report`, keep the
runner error visible in events and reports, do not escalate privileges to bypass
the sandbox, do not switch to unrelated models, and do not retry real execution
until the Codex state/sandbox configuration is fixed.

`CodexPythonSdkExecutor` accepts optional runtime pass-through values for this
diagnostic path:

- `codex_config_overrides`
- `codex_env`
- `codex_process_cwd`

When any are provided, the executor must construct the SDK's `CodexConfig` and
pass it into the Codex client factory. If the installed SDK does not expose
`CodexConfig` or does not accept `Codex(config=...)`, the executor fails closed
with `RunnerExecutionError` instead of silently dropping runtime configuration.
These settings must not change the default `Sandbox.read_only`,
`ApprovalMode.deny_all`, model, or prompt boundaries.

The CLI exposes the same pass-through only for
`--use-python-sdk --allow-external-api` modes. Dry guard can preview these
settings without `--confirm-real-codex-call`; real execution still requires the
confirmation flag. `--codex-config KEY=VALUE` may be shown in dry guard output.
`--codex-env KEY=VALUE` must show only the key and must redact the value. Both
reject keys containing `token`, `key`, `secret`, `cookie`, `auth`, or
`credential`; credentials should not be routed through these flags.

`blocked_report` and `incomplete_report` are failure closure artifacts for the
MVP. `blocked_report` means the graph lacks a required input or condition, or a
local environment/state constraint prevents the handoff from producing the
required output. `incomplete_report` means a runner returned output that could
not satisfy the declared artifact contract. Both are designed for reports and
human follow-up.

The MVP does not implement `workspace_write`, real browser execution, full
HumanApproval/Executor/Reviewer roles, a LangGraph runtime dependency, or a
replacement for `WorkflowEngine`. ChatGPT webpage supervision remains outside
the SDK so high-level review and approval do not become implicit Codex runner
work.

## Python Codex SDK Executor Adapter

The selected primary direction for real execution is the Codex-native
ecosystem. The optional Python `openai-codex` SDK adapter is one future handoff
surface. CLI / `codex.exe` integration remains a future fallback and is not
implemented in this phase.

`CodexPythonSdkExecutor` is a lazy optional adapter:

- It imports `openai_codex` only when the executor is called.
- `openai-codex` is declared only as the `codex` optional extra.
- It starts a read-only Codex thread and returns the SDK final response text.
- It rejects missing SDK installation, unsupported SDK shape, SDK failures, and
  empty final responses with `RunnerExecutionError`.
- It must not include prompts, secrets, tokens, cookies, or credential file
  contents in error messages.

`CodexReadOnlyRunner` remains local-only and safe by default with
`can_call_external_api=False`. An adapter becomes external-capable only through
an explicit opt-in path such as `register_codex_python_readonly_runner(...)`,
which registers `codex_python_readonly` with `can_call_external_api=True`.

The default registry still does not include any Codex-capable adapter. Real
Codex calls require all of the following before use:

- Explicit user authorization.
- Installed optional extra for the Python SDK.
- Completed authentication.
- A workflow stage that declares `requires_external_api=true`.
- A registered runner whose capabilities declare external API support.
- A confirmed read-only sandbox strategy beyond prompt instructions.

Tests for this adapter must use fake or monkeypatched SDK objects. They must not
install `openai-codex`, access the network, trigger login, run `codex.exe`, or
send a real Codex prompt.

## Codex Read-Only Check CLI

`codex-readonly-check` is a guarded local entry point for validating the
read-only Codex handoff control path. The supported local smoke path is:

```powershell
.\scripts\agent-workflow-local.ps1 codex-readonly-check examples\codex_readonly_check_workflow.json --task-id demo --root .awf-codex-readonly-check --fake
```

`--fake` explicitly registers a deterministic fake executor for the command. It
validates the read-only investigation artifact protocol and future Codex
handoff envelope; it is not a file scanner or model execution runtime. It does
not install dependencies, import `openai_codex`, use the network, read
credentials, authenticate, run `codex.exe`, or send a real Codex prompt. The
default runner registry still does not include any Codex-capable adapter, so
ordinary mock workflows cannot trigger this path.

Codex-native read-only mode is intentionally gated. `--use-python-sdk` must be
paired with `--allow-external-api`; either flag alone is rejected, and `--model`
is rejected unless the full real-mode flag pair is present. Real execution also
requires `--confirm-real-codex-call`, while fake/local mode rejects that flag. A
real Codex stage must declare `requires_external_api=true`, use
`sandbox=read_only`, avoid browser requirements, and run through a registered
handoff adapter whose capabilities declare external API support for boundary
validation.

The Agent Workflow Control Plane is the graph/workflow control plane: it validates graph
definitions, node declarations, capabilities, boundaries, artifacts, events,
checkpoints, and reports.
Codex-native SDK/client capabilities are the execution plane. This SDK must not
grow its own model tool implementation such as `write_file`, `apply_patch`, or
`run_command`; repository reads and workspace-writing behavior belong to
explicitly authorized Codex-native execution stages.

## Codex Browser Check CLI

`codex-browser-check` is a guarded local entry point for validating the
browser-test handoff path and `browser_test_result` contract. The supported
local smoke path is:

```powershell
.\scripts\agent-workflow-local.ps1 codex-browser-check examples\codex_browser_check_workflow.json --task-id demo --root .awf-codex-browser-check --fake
```

`--fake` explicitly registers `codex_browser_fake` for the command. It produces
a `browser_test_result` artifact as a contract smoke test and handoff envelope
check. It does not open Chrome, call browser plugins, use Playwright, use
Computer Use, access the network, authenticate, or send a real Codex prompt.
The default runner registry still does not include any browser-capable adapter,
so ordinary mock workflows cannot trigger this path.

The fake runner declares:

- `supported_roles=["browser_tester"]`
- `supported_sandboxes=["none", "read_only"]`
- `can_write_workspace=False`
- `can_use_browser=False`
- `can_call_external_api=False`

`browser_test_result` is the audit and acceptance material for browser checks.
The contract keeps `status` and `observations` as required fields and supports
optional `tested_url`, `steps`, `actual_results`, `issues`, `screenshots`,
`console_errors`, `network_errors`, and `summary` fields.

Future Codex-native browser mode is intentionally gated. `--use-codex-browser`,
`--allow-browser`, and `--allow-external-api` must be supplied together for a
future real run, and the current implementation still refuses to execute it.
A real browser stage must declare `requires_browser=true`; if it uses external
Codex or model services it must also declare `requires_external_api=true`. It
must run through a registered handoff adapter whose capabilities declare
browser support and, when needed, external API support for boundary validation.

The Agent Workflow Control Plane is the graph/workflow control plane. Codex-native browser
capability is the browser execution plane. This SDK must not implement its own
browser automation surface such as Playwright wiring, Chrome extension
protocols, clickers, DOM operators, screenshots, or Computer Use protocol
handling.
