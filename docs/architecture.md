# Agent Workflow Control Plane Architecture

## LangGraph Terminology Used By This Control Plane

`TaskSession` is LangGraph State for one task. It keeps task-level status,
role sessions, node execution records, artifact references, checkpoint
references, and graph metadata within the same `task_id`.

Workflow `stages` are LangGraph Node definitions. A node declares its role,
runner, sandbox, inputs, outputs, approval needs, browser needs, and external
API needs.

Stage `on` mappings are LangGraph Edge definitions. They route successful,
failed, or human-paused node results to the next graph node.

`AcceptanceGate` is a LangGraph Conditional Edge for delivery acceptance. It
branches by `acceptance_result.status`, `StageResult.status`, and bounded
runner error state.

`WorkflowEngine` is the graph runtime. It builds node input, calls the node
executor, validates returned results, writes state artifacts, records execution
trace events, saves checkpoints, and resumes graph runs.

`ContextPackage` is the bounded State slice passed into a node executor.
`StageResult` is the node executor result. `Artifact` is a State artifact and
node output. `TaskCheckpoint` is a LangGraph Checkpoint. `RunEvent`,
`ExecutionReplayBuilder`, and `RunReportBuilder` provide graph observability
and execution trace output.

`Runner` implementations are node executors and external execution adapters.
LangGraph Nodes can call Codex-native execution surfaces through those adapters
when explicitly authorized.

## Isolation Boundaries

`TaskSession` is the task isolation boundary for LangGraph State. Every
persisted runtime object must carry the same `task_id` as the task it belongs
to.

`RoleSession` is the role memory boundary. It represents a role-scoped identity
inside one task, not a shared global agent memory.

`Artifact` is the cross-role handoff boundary and State artifact. Nodes should
exchange declared artifacts instead of reading arbitrary state from another node
or task.

`DeliveryContract` describes the requester, supplier, acceptor, deliverable
artifacts, schemas, criteria, and revision policy for a delivery. It makes the
delegation explicit instead of hiding acceptance expectations in free text.

## Execution Boundaries

`WorkflowEngine` is the graph runtime. It chooses nodes, builds bounded State
slices, calls node executors, validates returned results, writes artifacts,
records events, saves checkpoints, and handles local task locks.

`Runner` implementations are replaceable node executors or external execution
adapters. The SDK ships local-only runners such as `MockRunner`,
`DeterministicPlannerRunner`, and fake handoff scaffolds; future real adapters
must declare capabilities before use.
`codex-readonly-check --fake` can explicitly register a fake read-only Codex
handoff adapter for that command only. It does not change the default registry
and does not call real Codex. `codex-browser-check --fake` can explicitly
register a fake browser-check contract adapter for that command only. It does
not change the default registry, open Chrome, call browser plugins, or run
browser automation.

The read-only MVP path is a local control-plane graph:
`requirement_snapshot -> deterministic_planner -> codex_readonly fake/handoff
-> code_investigation or blocked_report/incomplete_report -> report`.
`DeterministicPlannerRunner` is a template node that reads only declared input
artifacts and emits an `investigation_plan`; it does not call an LLM, Codex, a
browser, or external APIs. `CodexReadOnlyRunner` prioritizes that plan when it
builds its handoff prompt. The MVP CLI registers a fake executor by default and
can register the optional Python SDK read-only handoff only when
`--use-python-sdk --allow-external-api` are both supplied. Those flags only
enable the real SDK capability; actual execution also requires
`--confirm-real-codex-call`.
On Windows, the local wrapper resolves Python 3 in this order:
`AGENT_WORKFLOW_PYTHON`, `.venv\Scripts\python.exe`, `py`, then `python`. If
the only available `python` is Python 2.7, the wrapper must fail closed and ask
for an explicit Python 3 path.
Local development should bootstrap `.venv` first with
`.\scripts\bootstrap-local.ps1`, which uses `uv` to install `.[dev,codex]`
inside the repository without modifying system Python or PATH.
`blocked_report` and `incomplete_report` are explicit failure-closure artifacts
for missing requirements, local Codex state/runtime blockers, or incomplete
runner output. A real read-only Codex handoff can fail before model reasoning if
the local Codex state runtime cannot initialize, for example because sqlite state
under the local `.codex` home conflicts with read-only sandboxing. That must
close as a failure artifact plus runner error, not as success and not as an
artifact-free failure.

The real read-only MVP workflow example is separate from the fake/local example.
Its Codex stage must declare `requires_external_api=true` and
`sandbox=read_only`; browser execution and workspace writes remain out of scope.
Real mode can consume Codex usage and send workspace content, and therefore
requires explicit user confirmation before the command is run against the SDK.
The current supervised model override strategy is `gpt-5.3-codex-spark`.
Unsupported-model guesses, privilege escalation, and unrelated model switching
are not the first diagnostic step for local state initialization failures; fix
the Codex state/sandbox write conflict before the next real call.
The SDK wrapper can pass runtime configuration through to the Codex Python SDK
for the next dry-guarded experiment: Codex config overrides, process environment
keys, and process cwd. Environment values are intentionally redacted in CLI
output, and sensitive key names are rejected. This is a planning surface for
safe experiments, not permission to edit `.codex`, escalate privileges, delete
sqlite/tmp files, or retry a real call without a fresh dry guard.
The dry guard now also prints a Network/API Environment Summary with
`present`/`absent` status for proxy and OpenAI API-related keys only; it never
prints the values themselves.

Before the real command is run, `run-readonly-mvp --prepare-real-run
--use-python-sdk --allow-external-api` is the dry guard. It reads and validates
the workflow, then prints a `real_run_confirmation` packet and command draft
without executing the graph, calling Codex, creating task artifacts, installing
dependencies, or using the network. The dry guard does not need
`--confirm-real-codex-call` because it cannot call Codex; the command draft it
prints includes that flag for the eventual real run. The packet is the
control-plane preview of model strategy, usage warning, read-only sandboxing,
forbidden capabilities, allowed outputs, and failure closure. It does not
replace the final human confirmation required before a real Codex handoff.
Recent real evidence confirms this path can advance as far as the Responses API
request stage. If the runner reports `stream disconnected before completion`
while sending a request to `https://api.openai.com/v1/responses`, treat that as
an API stream, network, proxy, or base URL investigation. Do not treat it as a
local `.codex` sqlite/tmp diagnosis by default, and do not jump to model
switching, privilege escalation, or `.codex` permission edits as the first fix.

Runner success and delivery acceptance are different boundaries.
`StageResult.status=success` means the supplier node produced its declared
outputs. `AcceptanceResult.status=accepted` means the requester or acceptor has
accepted those outputs. A successful supplier stage can still route to a
revision or human-review branch.

`BoundaryValidator` prevents capability and responsibility leaks by checking
task IDs, declared runners, role support, sandbox declarations, browser/API
requirements, and declared outputs.

`AcceptanceGate` is the graph-level Conditional Edge for acceptance. It reads a
single `acceptance_result` artifact from a successful node and maps
`accepted`, `needs_revision`, `rejected`, or `needs_human` to explicit workflow
targets. It records revision rounds per task, acceptance stage, and contract ID.
When `max_revision_rounds` is exceeded, the engine routes to `on_rejected`
first, or `on_needs_human` when no rejected target exists. A missing or `null`
limit is unlimited; `0` means the first revision request is over the limit.

An acceptance gate can bind a local `DeliveryContract` through `contract` or
`delivery_contract` config. The validator checks contract shape, roles,
deliverables, criteria, and conflicting max-round declarations. This is a local
contract binding, not a complete cross-stage artifact lineage graph.

Planner, reviewer, or human roles can act as requesters or acceptors. Executor,
investigator, or browser-tester roles can act as suppliers depending on the
artifact being delivered.

## Recovery And Audit

`TaskCheckpoint` and `FileCheckpointStore` make local runs resumable.

`FileTaskLockStore` prevents two local executors from running the same task at
the same time. It is a local filesystem lock, not a distributed lock.

`ExecutionReplayBuilder` creates an audit timeline from local task, event,
artifact, and checkpoint records. Replay never re-executes a workflow.
Acceptance events are included in the replay timeline and summarized in their
own section when present, including revision round and limit-exceeded metadata
when available.

The current acceptance and fake-check layers remain local and deterministic.
They do not call Codex-native execution, Chrome automation, browser plugins,
ChatGPT APIs, or external systems.

The full-closure release path is also local and deterministic. It composes
change planning, human approval, a fake/sandbox-safe workspace-write result,
local validation, flow validation, reviewer findings, final safe conclusion,
rollback metadata, and checkpoint-safe resume state. The common-park release
fixture is the supported validation carrier for this path. The SDK records
typed artifacts and reports, but it does not inspect or mutate the external
common-park workspace, and it does not call Codex, OpenAI, ChatGPT APIs,
browsers, production systems, or databases.

The ChatGPT webpage supervision loop remains outside the SDK. It can review and
direct local work, but the SDK itself does not become a ChatGPT client or move
all high-level planning, review, and approval decisions into Codex execution.

The Agent Workflow Control Plane is the control plane for workflow validation, boundary
checks, persistence, reporting, and replay. Codex-native SDK/client
capabilities are the code and command execution plane. Codex-native browser
capability is the browser execution plane. The control plane must not implement
model function calling tools such as `write_file`, `apply_patch`, or
`run_command`, and it must not implement Playwright wiring, Chrome extension
protocols, clickers, DOM operators, or screenshot tooling. Repository reads,
file writes, command execution, tests, and browser behavior belong to
explicitly authorized Codex-native handoff stages.
