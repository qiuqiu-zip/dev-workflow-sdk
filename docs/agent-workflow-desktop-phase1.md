# Agent Workflow Desktop Phase 1

## Baseline

- `PHASE1_BASELINE_ID`: `phase1-baseline-no-commit-20260718-01`
- Repository: `C:\Users\admin\Documents\c-sdk`
- Branch: `master`
- HEAD: unavailable, repository has no commits yet.
- Workspace state: existing untracked SDK source, tests, docs, scripts, and historical `.awf-*` evidence files are present. Phase 1 changes are limited to SDK-owned files.

Key baseline SHA256 values before Phase 1 implementation:

| Path | SHA256 |
| --- | --- |
| `pyproject.toml` | `fa28d6fbc47e0a092096599c8206a71659b3f4946e74f841d4e9401855e3432e` |
| `src/agent_workflow_sdk/cli.py` | `ca254be7c9d6fad648c1a88ee115b1d06790f913562523065a801f3533062903` |
| `src/agent_workflow_sdk/memory/task_store.py` | `1a69be8d065bdde2588e94a6af18cd8726034e0146c7ebd60efc05982ff8ad50` |
| `src/agent_workflow_sdk/memory/event_store.py` | `88f4a17e57d334b22a1a6bd1b24a84bc773906a3fbfc11a7f814c0c1f9bc3827` |
| `src/agent_workflow_sdk/memory/artifact_store.py` | `205a2150ef666bffb73dde62fb463c9482a900eb7e5827555e20e2cea6edef19` |
| `src/agent_workflow_sdk/core/models.py` | `04646da9ee6c5ae82360f10ac09d4928bc9243b9f4e05f37a14e51e82ff8d1b1` |

## SDK Capability Matrix

| Capability | Reuse | Phase 1 Use |
| --- | --- | --- |
| `FileTaskStore` | Yes | Real persisted task source for App Server and desktop client. |
| `FileEventStore` | Yes | Event count and replay endpoint. |
| `FileArtifactStore` | Yes | Task detail endpoint artifact listing. |
| CLI command framework | Yes | Adds `desktop-app-server` and `desktop-client`. |
| Approval and repair gates | Preserve | Phase 1 does not bypass existing guarded workflows. |
| Browser automation | Not in scope | Explicitly deferred to later phases. |
| Git/PR automation | Not in scope | Explicitly deferred to later phases. |

Missing capability matrix for later phases:

| Gap | Phase 1 Handling | Later Phase |
| --- | --- | --- |
| Full task editor | Not implemented | Phase 2 |
| Git/PR workbench | Not implemented | Phase 3 |
| Multi-terminal orchestration | Not implemented | Phase 3 |
| Browser automation panel | Not implemented | Phase 3 |
| Skills/MCP/Plugins management | Not implemented | Phase 3 |
| Team workspace permissions | Not implemented | Future master task scope |

## Desktop Technology Choice

| Option | Strengths | Tradeoffs | Decision |
| --- | --- | --- | --- |
| Python Tkinter desktop plus local HTTP App Server | Ships with Python on Windows and remains a useful compatibility client. | Visual polish and information density are limited. | Retained as the legacy diagnostic client. |
| Electron/React plus Python App Server | Rich UI and familiar frontend ecosystem. | Larger runtime and packaging footprint. | Not selected. |
| Tauri 2 plus React/TypeScript and the Python App Server | Native Windows shell with a small wrapper, modern UI, and reuse of the accepted HTTP/SSE contracts. | Requires Rust and Node toolchains for desktop builds. | Selected for the P1-04 modern shell recovery slice. |

The modern shell lives in `desktop-ui/`. It is conversation-first: navigation and persisted conversations on the left, the real transcript and composer in the center, and a collapsible task/activity projection on the right. It talks directly to the existing loopback App Server over versioned JSON and named `run_event` SSE events; it does not duplicate scheduler, persistence, conversation, or Codex backend logic in TypeScript.

## App Server Architecture

`agent_workflow_sdk.desktop.app_server` runs a local `ThreadingHTTPServer` on `127.0.0.1`. It is SDK-owned and reads a configured run root through existing stores.

```mermaid
flowchart LR
  Desktop["Tkinter Desktop Client"] -->|"HTTP JSON / SSE"| Server["Local App Server"]
  Server --> Tasks["FileTaskStore"]
  Server --> Events["FileEventStore"]
  Server --> Artifacts["FileArtifactStore"]
  CLI["agent-workflow CLI"] --> Tasks
  CLI --> Events
  CLI --> Artifacts
```

Endpoints:

- `GET /health`: protocol version, server identity, run root, readonly mode, and loopback-only status.
- `GET /api/tasks`: summaries from `FileTaskStore`, with artifact/event counts.
- `GET /api/tasks/{task_id}`: real persisted task detail including task, checkpoint, artifacts, artifact receipts, manifest entries, events, approval artifacts, artifact repair state, and resume repair state.
- `GET /api/events?since=N`: replayable ordered event envelopes.
- `GET /api/events/stream?since=N`: server-sent event replay with `id`, `event`, and JSON `data`.
- `GET /api/protocol`: protocol semantics for cursor replay, duplicate suppression, and approval envelopes.

The App Server is loopback-only in Phase 1. Non-loopback hosts are rejected before bind.

## Protocol

Protocol version: `awf-desktop.v1`.

Every response envelope includes:

- `protocol_version`
- `request_id`
- `kind`
- `idempotency_key`
- `created_at`
- `payload`
- optional `event_seq`
- optional structured `error`

This gives Phase 1 a versioned request/response/event shape with request IDs, idempotency slots, event ordering, JSON replay through `since`, and SSE replay for desktop reconnect/replay.

Clients may pass `request_id` and `protocol_version` query parameters. Responses preserve the request id, and unsupported protocol versions return structured `PROTOCOL_VERSION_MISMATCH` errors. Invalid cursors and arguments return structured `INVALID_CURSOR` or `INVALID_ARGUMENT` errors.

Event cursors use an SDK-owned append-only index stored under the run root. Each `event_id` receives one permanent `event_seq`; adding tasks, appending events, or restarting the App Server does not renumber prior events. The index is guarded by an SDK file lock, written atomically with `schema_version`, `generation`, and checksum, and fails closed with `DESKTOP_EVENT_INDEX_REPAIR_REQUIRED` plus `desktop-event-index-repair-required.json` if corrupted.

## Desktop Lifecycle

`agent_workflow_sdk.desktop.client` can:

- connect to an existing App Server;
- auto-start the App Server with the same Python interpreter;
- terminate the child server when the desktop exits in auto-start mode;
- run as a real Tkinter window;
- run `--once --json` for deterministic smoke validation.
- consume SSE events incrementally and refresh task state when a `run_event` arrives while preserving the manual Refresh command.

Lifecycle states:

```mermaid
stateDiagram-v2
  [*] --> ProbeExistingServer
  ProbeExistingServer --> UseExistingServer: /health ok
  ProbeExistingServer --> StartChildServer: /health unavailable
  StartChildServer --> WaitForHealth
  WaitForHealth --> Connected
  UseExistingServer --> Connected
  Connected --> ConsumeEventStream
  ConsumeEventStream --> RefreshTaskList: run_event received
  ConsumeEventStream --> Reconnect: stream timeout or disconnect
  Reconnect --> ConsumeEventStream: since=last_event_seq
  Connected --> Shutdown
  Shutdown --> StopChildOnly: child server was started by client
  Shutdown --> LeaveExternalServerRunning: existing server reused
```

Paths and process policy:

- Config is CLI arguments only in Phase 1: `--run-root`, `--server-url`, `--port`.
- Data lives under the chosen SDK run root.
- Logs and evidence in this run use `.awf-desktop-phase1-*` files.
- Port conflicts are handled by probing `/health` before auto-start. If an existing compatible server responds, the desktop reuses it and does not terminate it on exit.
- Existing App Servers are reused only when `/health` proves the expected protocol version, service identity, loopback-only status, and normalized `run_root`. Wrong roots, non-loopback URLs, or incompatible health payloads fail closed with structured `SERVER_SCOPE_MISMATCH` or `INCOMPATIBLE_APP_SERVER` errors.
- Direct App Server startup rejects a second server on the same port and returns structured `APP_SERVER_START_FAILED` stderr instead of silently sharing the port.
- If the child server fails to become healthy, the desktop returns a clear startup error in automation mode.
- Normal desktop auto-start does not seed demo data. Smoke tests prepare persisted tasks explicitly before launching the desktop.
- Owned child servers are stopped through terminate, wait, timeout kill, and final wait. Reused external servers are left running.
- The stream thread uses duplicate suppression by `event_id`, tracks `last_event_seq`, closes the active SSE response/socket through a `SseStreamSession`, joins during window shutdown, and stops owned App Server processes through terminate, wait, kill, and final wait. External servers stay alive.

## UI Information Architecture

Phase 1 P1-01 desktop shows a task table:

- task id
- title
- status
- current stage
- artifact count
- event count

The first screen is the working task list, not a landing page.

P1-02 extends the same desktop surface into a Windows Desktop Shell using a tabbed Tkinter notebook:

- Tasks: persisted task list with repair and approval state.
- Projects: project registry entries from the SDK-owned desktop config directory.
- Sessions: one logical aggregate per conversation/task, merged from validated SDK conversation registry, chat session, and worktree session sources with source refs and foreign-key validation against `FileTaskStore` and the project registry. Formal session sources must carry a normalized `run_root` matching the current App Server scope; copied records without matching scope are invalid.
- Processes: current App Server process plus schema-validated managed process records with owner, normalized run root, command identity, checksum, lifecycle state, live PID state, OS command line readback, trusted `server_instance_id`, and fresh heartbeat state.

P1-03 connects the same Desktop surface to real Scheduler and Worker Pool state:

- Scheduler: persisted queue records from `FilePersistentTaskQueue`, task stage/status from `FileTaskStore`, active worker identity from the current lease owner, lease state and remaining lease seconds, child process registry entries, and scheduler/worker/lease events from `FileEventStore`.

P1-02 shell state is served by the same loopback App Server and `awf-desktop.v1` protocol. It adds:

- `GET /api/desktop/paths`: SDK-owned config, data, log, session, process, and project registry paths.
- `GET /api/projects`: project profiles from `_desktop/config/project-registry.json`.
- `GET /api/sessions`: unified session aggregates from `chat_sessions/conversation_registry.json`, `chat_sessions/*.json`, `_desktop/worktree-sessions/*.json`, and `_desktop/worktree-sessions/worktree-session-links.json`.
- `GET /api/processes`: current App Server process and managed process entries from `_desktop/processes/*.json`; managed entries require `schema_version=1`, `owner`, `process_id`, normalized `run_root`, lifecycle state, checksum, trusted `_desktop/processes/server-instances.json`, command hash recomputed from `argv`, and fresh `last_seen`. Process `status` is one of `running`, `exited`, `stale`, `identity_mismatch`, or `invalid`. Identity confidence is carried separately as `identity_validation_state`: `verified`, `unverified`, `mismatch`, `not_applicable`, or `invalid`. Schema/checksum/run-root/command-hash/server-instance/I/O/JSON failures are `invalid`. A live process whose OS identity cannot be read remains `running` or `stale` according to heartbeat, with `identity_validation_state=unverified`. A record marked `exited` while its PID is still alive is not treated as a clean exit.
- `GET /api/scheduler`: real Scheduler/Worker snapshot with queue records, queue counts, active workers, lease state, child process registry data, and scheduler/worker/lease event history. This endpoint is read-only and reuses the accepted Scheduler/Worker SDK primitives instead of maintaining a parallel scheduler model.

The shell does not bypass P1-01 server scope validation, stable event cursor, repair projection, or owned/external process lifecycle behavior.
P1-02 dogfood evidence uses SDK-owned `common-park` data. RTMS/TMS/WMS/cstar-rtms-web paths are not used as formal Desktop Shell acceptance data.
Desktop directories are created only during explicit App Server bootstrap. Read endpoints compute paths and read stores without creating directories or rewriting files.
Existing `_desktop/bootstrap.json` records are fail-closed: schema, normalized `run_root`, checksum, and the `directories` map must match the current `_desktop_paths()` calculation. A self-consistent checksum with stale or copied directories is rejected.
`desktop-client --initial-tab` selects a Tk notebook tab deterministically for evidence capture, including the P1-03 `Scheduler` tab. It does not change server state or endpoint behavior.

The Scheduler view is read-only over the existing SDK stores: `FilePersistentTaskQueue`, `FileTaskStore`, `FileEventStore`, and the `_scheduler/child-process-registry.json` registry. `/api/scheduler` annotates every queue row and scheduler event with `source_store` / `source_ref`, exposes queue recovery state as `queue_repair_required` / `queue_recovery`, and fails closed on malformed child registry schemas. Child process records are not treated as active when their run root does not match the current run root, their heartbeat is stale, their PID is not alive, required identity fields are missing, or their checksum does not match the record payload. `active_workers` is the intersection of a queue active lease and a verified live child process for the same task/worker; an active lease without a verified child process is exposed as `orphaned_leases`.
Realtime Desktop updates continue to arrive through the existing SSE stream. The Scheduler tab refreshes on the same run-event notifications as the other views; it does not add periodic polling.

## Validation Matrix

| Check | Command / Evidence | Result |
| --- | --- | --- |
| Protocol envelope | `python -m pytest tests/test_desktop_phase1.py -q` | Passed |
| App Server reads real task store | `python -m pytest tests/test_desktop_phase1.py -q` | Passed |
| Desktop auto-starts App Server and lists real task | `python -m pytest tests/test_desktop_phase1.py -q` | Passed |
| Event replay and SSE stream | `python -m pytest tests/test_desktop_phase1.py -q` | Passed |
| Event after connection opened | `test_event_stream_delivers_event_added_after_connection` | Passed |
| Event yielded before SSE EOF | `test_event_stream_yields_run_event_before_stream_eof` | Passed |
| Reconnect since de-duplicates events | `test_event_stream_reconnect_since_does_not_duplicate_events` | Passed |
| Stable cursor across task reorder/restart | `test_event_cursor_is_stable_across_new_tasks_and_server_restart` | Passed |
| Server restart recovery without duplicate events | `test_event_stream_reconnects_after_server_restart_without_duplicates` | Passed |
| Protocol request/error/approval envelopes | `test_protocol_request_id_errors_and_approval_envelope_description` | Passed |
| Task detail reads checkpoint/artifacts/receipts/manifests/approval/repair state | `test_task_detail_reads_checkpoint_artifacts_receipts_manifest_and_approval` | Passed |
| Task detail surfaces artifact repair without failing | `test_task_detail_surfaces_artifact_repair_without_failing` | Passed |
| Task detail reads scheduler resume repair path | `test_task_detail_reads_scheduler_resume_repair_path` | Passed |
| Task detail reads global scheduler resume repair path | `test_task_detail_reads_global_scheduler_resume_repair_path` | Passed |
| Task detail outputs absent/pending/approved/rejected approval states | `test_task_detail_outputs_real_approval_states` | Passed |
| Task detail selects latest approval revision | `test_task_detail_uses_latest_approval_revision` | Passed |
| Task list and desktop snapshot show repair required | `test_task_list_and_desktop_snapshot_show_repair_required` | Passed |
| CLI desktop task detail emits real JSON payload | `test_cli_desktop_task_detail_outputs_real_detail_json` | Passed |
| Desktop `--once --json --task-id` detail matches App Server detail | `test_desktop_once_detail_snapshot_matches_app_server_detail` | Passed |
| Normal auto-start does not seed empty run root | `test_desktop_auto_start_does_not_seed_empty_run_root` | Passed |
| Non-loopback bind rejected | `test_app_server_rejects_non_loopback_host` | Passed |
| Non-loopback server URL rejected | `test_desktop_rejects_non_loopback_server_url` | Passed |
| Existing App Server wrong run root rejected | `test_desktop_rejects_existing_server_for_different_run_root` | Passed |
| Existing server reused and not owned | `test_desktop_auto_start_reuses_existing_server_without_owning_it` | Passed |
| Port conflict rejected | `test_app_server_rejects_second_server_on_same_port` | Passed |
| Event index corruption fails closed | `test_event_index_corruption_fails_closed_without_renumbering` | Passed |
| Event index repair marker prevents silent reinitialization | `test_event_index_repair_marker_fails_closed_even_when_index_missing` | Passed |
| Concurrent event replay keeps stable event sequences | `test_concurrent_event_replay_assigns_unique_stable_sequences` | Passed |
| Active SSE close unblocks stream thread | `test_sse_stream_session_close_unblocks_reader_thread` | Passed |
| Desktop shell paths/projects/sessions/process endpoints | `test_desktop_shell_paths_projects_sessions_and_processes_endpoints` | Passed |
| Desktop `--once --json` includes shell state | `test_desktop_once_includes_shell_state` | Passed |
| Desktop Shell GET endpoints are read-only after bootstrap | `test_desktop_shell_get_endpoints_do_not_mutate_bootstrapped_tree` | Passed |
| Desktop bootstrap rejects stale directory records | `test_desktop_bootstrap_rejects_directory_mismatch_even_with_valid_checksum` | Passed |
| Desktop bootstrap rejects bad schema/root/checksum | `test_desktop_bootstrap_rejects_corrupt_existing_record` | Passed |
| Desktop Sessions reject missing tasks, invalid schemas, and missing run roots | `test_desktop_sessions_mark_invalid_schema_and_missing_task` | Passed |
| Desktop Sessions reject copied records from another run root | `test_desktop_sessions_reject_copied_records_from_other_run_root` | Passed |
| Desktop Process Registry validates checksum, run root, trusted server instance, OS command line, heartbeat, identity, and exited state | `test_desktop_process_registry_statuses_and_identity_validation` | Passed |
| Desktop Process Registry preserves running status when OS identity is unavailable | `test_desktop_process_identity_unverified_keeps_runtime_status` | Passed |
| Desktop Process Registry requires exact parsed command match before mismatch | `test_desktop_process_identity_mismatch_requires_parsed_command_mismatch` | Passed |
| Desktop Process Registry marks dead running PID as stale | `test_desktop_running_record_with_dead_pid_is_stale` | Passed |
| Desktop Scheduler endpoint projects real queue, worker lease, child process, and scheduler events | `test_desktop_scheduler_endpoint_projects_real_queue_worker_lease_and_events` | Passed |
| Desktop `--once --json` includes Scheduler state | `test_desktop_once_includes_shell_state` | Passed |
| CLI smoke | `.\.venv\Scripts\agent-workflow.exe desktop-client --run-root .awf-desktop-phase1-smoke --server-url http://127.0.0.1:18766 --auto-start-server --once --json` | Passed |
| CLI/App Server/Desktop same-task detail consistency | `.awf-desktop-phase1-final-evidence-20260718-04.json` | Passed, `changed_count=0`; CLI source is real `agent-workflow.exe desktop-task-detail --json` output |

CLI smoke produced:

- `task_id`: `desktop-demo-task`
- `source`: `FileTaskStore`
- `event_count`: `1`
- app server started by desktop client: `true`

Evidence files:

- `.awf-desktop-phase1-smoke-20260718-01.json`
- `.awf-desktop-phase1-smoke/desktop-demo-task/task.json`
- `.awf-desktop-phase1-smoke/desktop-demo-task/events/events.jsonl`
- `.awf-desktop-phase1-window-20260718-01.png`
- `.awf-desktop-phase1-window-20260718-02.png`
- `.awf-desktop-phase1-cli-list-tasks-20260718-01.txt`
- `.awf-desktop-phase1-app-server-tasks-20260718-01.json`
- `.awf-desktop-phase1-events-replay-20260718-01.json`
- `.awf-desktop-phase1-events-stream-20260718-01.txt`
- `.awf-desktop-phase1-live-sse-evidence-20260718-01.json`
- `.awf-desktop-phase1-deep-evidence-20260718-01.json`
- `.awf-desktop-phase1-final-evidence-20260718-04.json`
- `.awf-desktop-phase1-window-20260718-04.png`
- `.awf-desktop-phase1-focused-pytest-20260718-12.out`
- `.awf-desktop-phase1-check-local-20260718-12.out`
- `.awf-desktop-phase1-workflow-validate-20260718-01.out`

## Next Work Package

Recommended next package after P1-02 acceptance: continue P1-03 evidence review for the Desktop Scheduler/Worker projection, then move only to the next ChatGPT-approved Phase 1 slice. This document does not claim Phase 1 or the three-phase master task complete.

## Safety Boundary

- RTMS/TMS/cstar-rtms-web modified: no
- Production touched: no
- Credentials read or printed: no
- Commit/push/PR: no
- Fake backend used for final desktop smoke: no
- Workspace writes outside SDK-owned repo/evidence roots: no

## Deferred

- Full editor experience
- Git/PR flows
- browser automation UI
- Skills/MCP/Plugins management
- remote/team workspace center
- production packaging
