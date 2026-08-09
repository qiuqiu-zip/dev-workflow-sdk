from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from agent_workflow_sdk.desktop.app_server import AppServerConfig, _checksum_payload, _command_line_matches, _desktop_paths, _normalized_command_hash, build_server, create_demo_task
import threading
import time
from urllib import error, request

import pytest

import agent_workflow_sdk.desktop.app_server as app_server_module
from agent_workflow_sdk.desktop.client import AppServerScopeMismatch, DesktopClientConfig, SseStreamSession, create_conversation, fetch_conversation_detail, fetch_event_replay, iter_sse_events, run_once, send_conversation_message
from agent_workflow_sdk.desktop.client import read_event_stream
from agent_workflow_sdk.desktop.protocol import PROTOCOL_VERSION, ok_envelope
from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.core.models import Artifact, ContextPackage, RunEvent, TaskCheckpoint, TaskSession
from agent_workflow_sdk.desktop.conversation_service import DesktopConversationWorkflowRunner
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.task_store import FileTaskStore
from agent_workflow_sdk.project_resolver import FileProjectRegistry, FileWorktreeSessionStore, ProjectProfile, WorkspaceProfile
from agent_workflow_sdk.scheduler import FilePersistentTaskQueue, WorkerProcessRegistry, _registry_checksum
from agent_workflow_sdk.workspace import WorktreeCleanupPlan, WorktreeSession
from agent_workflow_sdk.cli import main
from tests.helpers import workspace_temp_dir


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_server_instances(root: Path, server_instance_id: str = "server-test") -> None:
    process_dir = root / "_desktop" / "processes"
    process_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "run_root": str(root.resolve()),
        "server_instances": [{"server_instance_id": server_instance_id, "owner": "desktop-test"}],
    }
    payload["checksum"] = _checksum_payload(payload)
    (process_dir / "server-instances.json").write_text(json.dumps(payload), encoding="utf-8")


def _signed_child_process_record(**values) -> dict:
    record = dict(values)
    record.setdefault("schema_version", "1.0")
    record.setdefault("attempt_id", f"{record.get('worker_id', 'worker')}-attempt")
    record.setdefault("worker_instance_id", f"{record.get('worker_id', 'worker')}-instance")
    record.setdefault("server_instance_id", "server-test")
    record.setdefault("executable", sys.executable)
    record.setdefault("argv", [sys.executable, "-c", "import time; time.sleep(60)"])
    record.setdefault("command_hash", _normalized_command_hash(record["argv"]))
    record.setdefault("lease_generation", 1)
    record.setdefault("queue_generation", 1)
    record.setdefault("started_at", _now_iso())
    record.setdefault("heartbeat_at", _now_iso())
    record.setdefault("lifecycle_state", record.get("status") or "running")
    record.setdefault("ended_at", "")
    record.setdefault("exit_code", None)
    record.setdefault("exit_reason", "")
    record["checksum"] = _registry_checksum(record)
    return record


def _write_child_registry(root: Path, records: list[dict]) -> None:
    payload = {"schema_version": "1.0", "run_root": str(root.resolve()), "records": records}
    payload["checksum"] = _registry_checksum(payload)
    registry = root / "_scheduler" / "child-process-registry.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps(payload), encoding="utf-8")


def _write_detail_fixture(root, task_id: str = "desktop-task") -> None:
    create_demo_task(root, task_id=task_id)
    FileCheckpointStore(root).save(
        TaskCheckpoint(
            task_id=task_id,
            workflow_id="desktop-phase1",
            current_stage="desktop_phase1_demo",
            status=TaskStatus.PENDING,
            stage_run_count=1,
            last_stage_run_id="stage-run-1",
        )
    )
    store = FileArtifactStore(root)
    store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="artifact-alpha",
            stage_id="desktop_phase1_demo",
            name="artifact-alpha",
            kind="analysis",
            schema="analysis_artifact",
            content={"summary": "alpha"},
        )
    )
    store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="approval-decision",
            stage_id="approval",
            name="approval-decision",
            kind="approval_decision",
            schema="approval_decision",
            content={"status": "APPROVED", "approval_id": "approval-1"},
        )
    )
    FileEventStore(root).append(
        RunEvent(
            task_id=task_id,
            stage_id="desktop_phase1_demo",
            stage_run_id="stage-run-1",
            event_type="task_detail_updated",
            message="Second event for detail comparison.",
            lifecycle_source="desktop_test",
        )
    )


def test_protocol_envelope_has_phase1_required_fields():
    envelope = ok_envelope("task.list", {"tasks": []}, request_id="req-test")

    assert envelope["protocol_version"] == PROTOCOL_VERSION
    assert envelope["request_id"] == "req-test"
    assert envelope["kind"] == "task.list"
    assert "created_at" in envelope


def test_app_server_reads_real_file_task_store():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")

        assert FileTaskStore(temp_dir).exists("desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        try:
            tasks = [task.task_id for task in FileTaskStore(temp_dir).list()]
        finally:
            server.server_close()

        assert tasks == ["desktop-task"]


def test_app_server_allows_only_local_desktop_ui_origins():
    with workspace_temp_dir() as temp_dir:
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            local = request.Request(
                f"http://{host}:{port}/api/tasks",
                method="OPTIONS",
                headers={"Origin": "http://127.0.0.1:1420"},
            )
            with request.urlopen(local, timeout=5) as response:
                assert response.status == 204
                assert response.headers["Access-Control-Allow-Origin"] == "http://127.0.0.1:1420"
                assert response.headers["Access-Control-Allow-Methods"] == "GET, POST, OPTIONS"

            remote = request.Request(
                f"http://{host}:{port}/api/tasks",
                method="OPTIONS",
                headers={"Origin": "https://example.com"},
            )
            with pytest.raises(error.HTTPError) as exc_info:
                request.urlopen(remote, timeout=5)
            assert exc_info.value.code == 403
        finally:
            server.shutdown()
            server.server_close()


def test_app_server_rejects_second_server_on_same_port():
    with workspace_temp_dir() as temp_dir:
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        try:
            with pytest.raises(OSError):
                build_server(AppServerConfig(run_root=temp_dir, host=host, port=port))
        finally:
            server.server_close()


def test_desktop_once_auto_starts_server_and_lists_persisted_task():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        payload = run_once(
            DesktopClientConfig(
                run_root=temp_dir,
                server_url="http://127.0.0.1:18765",
                auto_start_server=True,
            )
        )

        assert payload["status"] == "ok"
        assert payload["app_server_started_by_client"] is True
        assert payload["task_count"] == 1
        assert payload["tasks"][0]["source"] == "FileTaskStore"


def test_desktop_auto_start_does_not_seed_empty_run_root():
    with workspace_temp_dir() as temp_dir:
        before = FileTaskStore(temp_dir).list()
        payload = run_once(
            DesktopClientConfig(
                run_root=temp_dir,
                server_url="http://127.0.0.1:18764",
                auto_start_server=True,
            )
        )
        after = FileTaskStore(temp_dir).list()

        assert before == []
        assert payload["task_count"] == 0
        assert after == []


def test_app_server_replays_incremental_events_over_json_and_sse():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        import threading

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            replay = fetch_event_replay(url, since=0)
            assert replay["kind"] == "event.replay"
            assert replay["payload"]["events"][0]["event_seq"] == 1

            with request.urlopen(url + "/api/events/stream?since=0&timeout=1", timeout=5) as response:
                body = response.read().decode("utf-8")
            assert "event: run_event" in body
            assert '"event_seq": 1' in body
            assert "task_seeded" in body
        finally:
            server.shutdown()
            server.server_close()


def test_event_stream_delivers_event_added_after_connection():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        result: dict[str, list[dict]] = {}

        def read_stream() -> None:
            result["events"] = read_event_stream(url, since=1, timeout_seconds=2.0)

        reader = threading.Thread(target=read_stream, daemon=True)
        reader.start()
        time.sleep(0.4)
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="desktop-task",
                stage_id="desktop_phase1_demo",
                stage_run_id="stream-test",
                event_type="task_refreshed",
                message="Event appended after SSE connection opened.",
                lifecycle_source="desktop_app_server_test",
            )
        )
        reader.join(timeout=5)
        try:
            assert result["events"][0]["event_seq"] == 2
            assert result["events"][0]["event_type"] == "task_refreshed"
        finally:
            server.shutdown()
            server.server_close()


def test_event_stream_latest_cursor_skips_historical_replay():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        result: dict[str, str] = {}

        def read_stream() -> None:
            with request.urlopen(
                url + "/api/events/stream?since=latest&timeout=2", timeout=5
            ) as response:
                result["body"] = response.read().decode("utf-8")

        reader = threading.Thread(target=read_stream, daemon=True)
        reader.start()
        time.sleep(0.4)
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="desktop-task",
                stage_id="desktop_phase1_demo",
                stage_run_id="latest-cursor-test",
                event_type="task_refreshed",
                message="Only the event after the latest cursor should arrive.",
                lifecycle_source="desktop_app_server_test",
            )
        )
        reader.join(timeout=5)
        try:
            assert '"event_seq": 1' not in result["body"]
            assert '"event_seq": 2' in result["body"]
        finally:
            server.shutdown()
            server.server_close()


def test_event_stream_yields_run_event_before_stream_eof():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        received: list[dict] = []
        elapsed: list[float] = []

        def read_stream() -> None:
            start = time.monotonic()
            for event in iter_sse_events(url, since=1, timeout_seconds=5.0):
                received.append(event)
                elapsed.append(time.monotonic() - start)
                break

        reader = threading.Thread(target=read_stream, daemon=True)
        reader.start()
        time.sleep(0.4)
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="desktop-task",
                stage_id="desktop_phase1_demo",
                stage_run_id="stream-test-before-eof",
                event_type="task_refreshed",
                message="Event delivered before stream timeout.",
                lifecycle_source="desktop_app_server_test",
            )
        )
        reader.join(timeout=3)
        try:
            assert received[0]["event_type"] == "task_refreshed"
            assert elapsed[0] < 3.0
        finally:
            server.shutdown()
            server.server_close()


def test_event_stream_reconnect_since_does_not_duplicate_events():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="desktop-task",
                stage_id="desktop_phase1_demo",
                stage_run_id="stream-test-2",
                event_type="task_refreshed",
                message="Second event for reconnect replay.",
                lifecycle_source="desktop_app_server_test",
            )
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            first = read_event_stream(url, since=0, timeout_seconds=1.0)
            second = read_event_stream(url, since=1, timeout_seconds=1.0)
            assert [event["event_seq"] for event in first] == [1, 2]
            assert [event["event_seq"] for event in second] == [2]
        finally:
            server.shutdown()
            server.server_close()


def test_event_cursor_is_stable_across_new_tasks_and_server_restart():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="z-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            first = fetch_event_replay(url, since=0)["payload"]["events"]
        finally:
            server.shutdown()
            server.server_close()

        create_demo_task(temp_dir, task_id="a-task")
        server2 = build_server(AppServerConfig(run_root=temp_dir, host=host, port=port))
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        try:
            second = fetch_event_replay(url, since=0)["payload"]["events"]
            replay_after_first = fetch_event_replay(url, since=1)["payload"]["events"]
        finally:
            server2.shutdown()
            server2.server_close()

        assert first[0]["task_id"] == "z-task"
        assert first[0]["event_seq"] == 1
        assert [event["event_seq"] for event in second] == [1, 2]
        assert second[0]["event_id"] == first[0]["event_id"]
        assert [event["task_id"] for event in replay_after_first] == ["a-task"]


def test_event_stream_reconnects_after_server_restart_without_duplicates():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        received: list[dict] = []
        states: list[str] = []
        stop = threading.Event()

        def client_loop() -> None:
            since = 1
            received_ids: set[str] = set()
            while not stop.is_set() and len(received) < 2:
                try:
                    states.append("connected")
                    for event in iter_sse_events(
                        url,
                        since=since,
                        timeout_seconds=1.0,
                        stop_event=stop,
                        received_event_ids=received_ids,
                    ):
                        since = max(since, int(event["event_seq"]))
                        received.append(event)
                        if len(received) >= 2:
                            return
                except Exception:
                    states.append("reconnecting")
                    time.sleep(0.2)

        client = threading.Thread(target=client_loop, daemon=True)
        client.start()
        time.sleep(0.3)
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="desktop-task",
                stage_id="desktop_phase1_demo",
                stage_run_id="event-a",
                event_type="event_a",
                message="Event A while first server is up.",
                lifecycle_source="desktop_app_server_test",
            )
        )
        deadline = time.monotonic() + 3
        while len(received) < 1 and time.monotonic() < deadline:
            time.sleep(0.1)
        server.shutdown()
        server.server_close()
        reconnect_deadline = time.monotonic() + 3
        while "reconnecting" not in states and time.monotonic() < reconnect_deadline:
            time.sleep(0.1)
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="desktop-task",
                stage_id="desktop_phase1_demo",
                stage_run_id="event-b",
                event_type="event_b",
                message="Event B while server is down.",
                lifecycle_source="desktop_app_server_test",
            )
        )
        time.sleep(0.5)
        server2 = build_server(AppServerConfig(run_root=temp_dir, host=host, port=port))
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        client.join(timeout=5)
        stop.set()
        try:
            assert [event["event_type"] for event in received] == ["event_a", "event_b"]
            assert len({event["event_id"] for event in received}) == 2
            assert "reconnecting" in states
            assert FileTaskStore(temp_dir).exists("desktop-task")
        finally:
            server2.shutdown()
            server2.server_close()


def test_protocol_request_id_errors_and_approval_envelope_description():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with request.urlopen(url + "/api/tasks?request_id=req-phase1") as response:
                payload = response.read().decode("utf-8")
            assert '"request_id": "req-phase1"' in payload

            with pytest.raises(error.HTTPError) as version_error:
                request.urlopen(url + "/api/tasks?protocol_version=bad", timeout=5)
            assert version_error.value.code == 400
            assert "PROTOCOL_VERSION_MISMATCH" in version_error.value.read().decode("utf-8")

            with pytest.raises(error.HTTPError) as cursor_error:
                request.urlopen(url + "/api/events?since=not-an-int", timeout=5)
            assert cursor_error.value.code == 400
            assert "INVALID_CURSOR" in cursor_error.value.read().decode("utf-8")

            protocol = request.urlopen(url + "/api/protocol", timeout=5).read().decode("utf-8")
            assert "approval.requested" in protocol
            assert "approval.resolved" in protocol
            assert "duplicate_suppression" in protocol
        finally:
            server.shutdown()
            server.server_close()


def test_desktop_shell_paths_projects_sessions_and_processes_endpoints():
    with workspace_temp_dir() as temp_dir:
        workspace = temp_dir / "workspace"
        workspace.mkdir()
        create_demo_task(temp_dir, task_id="task-a")
        registry_path = temp_dir / "_desktop" / "config" / "project-registry.json"
        FileProjectRegistry(registry_path).bind(
            ProjectProfile(
                project_id="common-park",
                name="Common Park",
                workspaces=[
                    WorkspaceProfile(
                        workspace_id="main",
                        root=str(workspace),
                        project_id="common-park",
                    )
                ],
            )
        )
        chat_session_dir = temp_dir / "chat_sessions"
        chat_session_dir.mkdir(parents=True)
        (chat_session_dir / "conversation_registry.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "conversations": [
                        {
                            "conversation_id": "conv-a",
                            "task_id": "task-a",
                            "project_id": "common-park",
                            "status_bucket": "active",
                            "run_root": str(temp_dir.resolve()),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (chat_session_dir / "conv-a.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "session_id": "conv-a",
                    "conversation_id": "conv-a",
                    "task_id": "task-a",
                    "project_id": "common-park",
                    "status": "active",
                    "run_root": str(temp_dir.resolve()),
                }
            ),
            encoding="utf-8",
        )
        process_dir = temp_dir / "_desktop" / "processes"
        process_dir.mkdir(parents=True)
        worktree_session_dir = temp_dir / "_desktop" / "worktree-sessions"
        FileWorktreeSessionStore(worktree_session_dir).save(
            WorktreeSession(
                task_id="task-a",
                branch="codex/task-a",
                worktree_path=str(workspace / "task-a"),
                base_workspace=str(workspace),
                base_head="0" * 40,
                cleanup_plan=WorktreeCleanupPlan(worktree_path=str(workspace / "task-a"), branch="codex/task-a"),
            )
        )
        (worktree_session_dir / "worktree-session-links.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "links": [
                        {
                            "task_id": "task-a",
                            "conversation_id": "conv-a",
                            "project_id": "common-park",
                            "run_root": str(temp_dir.resolve()),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            _write_server_instances(temp_dir)
            process_record = {
                "schema_version": 1,
                "process_id": "worker",
                "pid": worker.pid,
                "owner": "test-owner",
                "server_instance_id": "server-test",
                "run_root": str(temp_dir.resolve()),
                "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                "command_hash": _normalized_command_hash([sys.executable, "-c", "import time; time.sleep(30)"]),
                "executable": sys.executable,
                "started_at": _now_iso(),
                "last_seen": _now_iso(),
                "lifecycle_state": "running",
                "ended_at": "",
                "exit_code": None,
            }
            process_record["checksum"] = _checksum_payload(process_record)
            (process_dir / "worker.json").write_text(
                json.dumps(process_record),
                encoding="utf-8",
            )
            server = build_server(AppServerConfig(run_root=temp_dir, port=0))
            host, port = server.server_address
            url = f"http://{host}:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                paths = json.loads(request.urlopen(url + "/api/desktop/paths", timeout=5).read().decode("utf-8"))["payload"]
                projects = json.loads(request.urlopen(url + "/api/projects", timeout=5).read().decode("utf-8"))["payload"]
                sessions = json.loads(request.urlopen(url + "/api/sessions", timeout=5).read().decode("utf-8"))["payload"]
                processes = json.loads(request.urlopen(url + "/api/processes", timeout=5).read().decode("utf-8"))["payload"]
            finally:
                server.shutdown()
                server.server_close()
        finally:
            worker.terminate()
            worker.wait(timeout=5)

        assert (temp_dir / "_desktop" / "config").is_dir()
        assert Path(paths["data_dir"]).is_dir()
        assert Path(paths["log_dir"]).is_dir()
        assert projects["projects"][0]["project_id"] == "common-park"
        assert len(sessions["sessions"]) == 1
        session = sessions["sessions"][0]
        assert session["task_id"] == "task-a"
        assert session["project_id"] == "common-park"
        assert session["conversation_id"] == "conv-a"
        assert session["worktree_session_id"] == "task-a"
        assert session["validation_state"] == "valid"
        assert set(session["source_stores"]) == {"conversation_registry", "chat_session_store", "worktree_session_store"}
        assert processes["current"]["status"] == "running"
        assert processes["managed"][0]["process_id"] == "worker"
        assert processes["managed"][0]["owner"] == "test-owner"
        assert processes["managed"][0]["pid_alive"] is True


def test_desktop_scheduler_endpoint_projects_real_queue_worker_lease_and_events(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(app_server_module, "_os_process_identity", lambda pid: {"executable": sys.executable, "command_line": "pytest"})
        monkeypatch.setattr(app_server_module, "_command_line_matches", lambda argv, command_line: True)
        _write_server_instances(temp_dir)
        create_demo_task(temp_dir, task_id="scheduler-task")
        queue = FilePersistentTaskQueue(temp_dir)
        task = FileTaskStore(temp_dir).load("scheduler-task")
        queue.enqueue(task, project_key="common-park", metadata={"source": "desktop-p103"}, task_store=FileTaskStore(temp_dir))
        claim = queue.claim_next(owner="worker-a", lease_seconds=60)
        assert claim is not None
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="scheduler-task",
                stage_id="work",
                stage_run_id="worker-a-1",
                event_type="lease_acquired",
                message="lease acquired for scheduler-task",
                lifecycle_source="workflow_scheduler",
                metadata={
                    "worker_id": "worker-a",
                    "lease_owner": claim.lease_owner,
                    "lease_generation": claim.lease_generation,
                    "queue_generation": claim.generation,
                },
            )
        )
        WorkerProcessRegistry(temp_dir).register_running(
            task_id="scheduler-task",
            worker_id="worker-a",
            worker_instance_id=str(claim.metadata["worker_instance_id"]),
            attempt_id=str(claim.metadata["attempt_id"]),
            pid=os.getpid(),
            server_instance_id="server-test",
            lease_generation=claim.lease_generation,
            queue_generation=claim.generation,
            argv=[sys.executable, "-m", "pytest"],
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scheduler = json.loads(request.urlopen(url + "/api/scheduler", timeout=5).read().decode("utf-8"))["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert scheduler["queue_count"] == 1
        record = scheduler["queue_records"][0]
        assert record["task_id"] == "scheduler-task"
        assert record["status"] == "running"
        assert record["worker_id"] == "worker-a"
        assert record["lease_state"] == "active"
        assert record["lease_seconds_remaining"] > 0
        assert record["current_stage"] == "desktop_phase1_demo"
        assert record["source_store"] == "FilePersistentTaskQueue"
        assert record["source_ref"].endswith("_scheduler\\queue.json")
        assert record["task_source_store"] == "FileTaskStore"
        assert record["task_source_ref"].endswith("scheduler-task\\task.json")
        assert scheduler["active_workers"] == ["worker-a"]
        assert scheduler["orphaned_lease_count"] == 0
        assert scheduler["child_processes"][0]["attempt_id"] == claim.metadata["attempt_id"]
        assert scheduler["child_processes"][0]["source_store"] == "child_process_registry"
        assert scheduler["child_processes"][0]["validation_state"] == "verified"
        assert scheduler["child_processes"][0]["active"] is True
        assert scheduler["child_registry_error"] == ""
        assert scheduler["scheduler_events"][0]["event_type"] == "lease_acquired"
        assert scheduler["scheduler_events"][0]["lease_owner"] == "worker-a"
        assert scheduler["scheduler_events"][0]["source_store"] == "FileEventStore"


def test_desktop_scheduler_child_registry_bad_schema_fails_closed():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="scheduler-task")
        queue = FilePersistentTaskQueue(temp_dir)
        task = FileTaskStore(temp_dir).load("scheduler-task")
        queue.enqueue(task, project_key="common-park", task_store=FileTaskStore(temp_dir))
        assert queue.claim_next(owner="worker-a", lease_seconds=60) is not None
        child_registry = temp_dir / "_scheduler" / "child-process-registry.json"
        child_registry.write_text(
            json.dumps({"schema_version": "bad", "records": [{"worker_id": "worker-a", "status": "running"}]}),
            encoding="utf-8",
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scheduler = json.loads(request.urlopen(url + "/api/scheduler", timeout=5).read().decode("utf-8"))["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert scheduler["child_processes"] == []
        assert scheduler["child_process_count"] == 0
        assert "schema_version must be 1.0" in scheduler["child_registry_error"]


def test_desktop_scheduler_child_registry_untrusted_records_not_active():
    with workspace_temp_dir() as temp_dir:
        _write_server_instances(temp_dir)
        create_demo_task(temp_dir, task_id="scheduler-task")
        _write_child_registry(
            temp_dir,
            [
                _signed_child_process_record(
                    task_id="scheduler-task",
                    worker_id="wrong-root",
                    pid=os.getpid(),
                    status="running",
                    run_root=str(temp_dir / "other-root"),
                    worker_instance_id="worker-wrong-root",
                    heartbeat_at="2099-01-01T00:00:00+00:00",
                ),
                _signed_child_process_record(
                    task_id="scheduler-task",
                    worker_id="expired",
                    pid=os.getpid(),
                    status="running",
                    run_root=str(temp_dir),
                    worker_instance_id="worker-expired",
                    heartbeat_at="2000-01-01T00:00:00+00:00",
                ),
                {
                    **_signed_child_process_record(
                        task_id="scheduler-task",
                        worker_id="bad-checksum",
                        pid=os.getpid(),
                        status="running",
                        run_root=str(temp_dir),
                        worker_instance_id="worker-bad-checksum",
                        heartbeat_at="2099-01-01T00:00:00+00:00",
                    ),
                    "checksum": "not-the-record-checksum",
                },
            ],
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scheduler = json.loads(request.urlopen(url + "/api/scheduler", timeout=5).read().decode("utf-8"))["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert scheduler["child_process_count"] == 3
        assert [item["active"] for item in scheduler["child_processes"]] == [False, False, False]
        assert [item["status"] for item in scheduler["child_processes"]] == ["invalid", "invalid", "invalid"]
        assert "run_root_mismatch" in scheduler["child_processes"][0]["validation_errors"]
        assert "heartbeat_expired" in scheduler["child_processes"][1]["validation_errors"]
        assert "checksum_mismatch" in scheduler["child_processes"][2]["validation_errors"]


def test_desktop_scheduler_active_workers_require_verified_child_process():
    with workspace_temp_dir() as temp_dir:
        _write_server_instances(temp_dir)
        create_demo_task(temp_dir, task_id="scheduler-task")
        queue = FilePersistentTaskQueue(temp_dir)
        task = FileTaskStore(temp_dir).load("scheduler-task")
        queue.enqueue(task, project_key="common-park", task_store=FileTaskStore(temp_dir))
        assert queue.claim_next(owner="worker-a", lease_seconds=60) is not None
        _write_child_registry(
            temp_dir,
            [
                _signed_child_process_record(
                    task_id="scheduler-task",
                    worker_id="worker-a",
                    pid=12345,
                    status="running",
                    run_root=str(temp_dir),
                    worker_instance_id="worker-a-instance",
                    heartbeat_at="2099-01-01T00:00:00+00:00",
                )
            ],
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scheduler = json.loads(request.urlopen(url + "/api/scheduler", timeout=5).read().decode("utf-8"))["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert scheduler["child_processes"][0]["active"] is False
        assert "pid_not_alive" in scheduler["child_processes"][0]["validation_errors"]
        assert scheduler["active_workers"] == []
        assert scheduler["orphaned_leases"] == [
            {
                "task_id": "scheduler-task",
                "lease_owner": "worker-a",
                "lease_state": "active",
                "reason": "active_lease_without_verified_child_process_identity_match",
            }
        ]


def test_desktop_scheduler_active_workers_require_matching_lease_generation(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(app_server_module, "_os_process_identity", lambda pid: {"executable": sys.executable, "command_line": "pytest"})
        monkeypatch.setattr(app_server_module, "_command_line_matches", lambda argv, command_line: True)
        _write_server_instances(temp_dir)
        create_demo_task(temp_dir, task_id="scheduler-task")
        queue = FilePersistentTaskQueue(temp_dir)
        task = FileTaskStore(temp_dir).load("scheduler-task")
        queue.enqueue(task, project_key="common-park", task_store=FileTaskStore(temp_dir))
        old_claim = queue.claim_next(owner="worker-a", lease_seconds=1)
        assert old_claim is not None
        queue.recover_expired_leases(now=old_claim.lease_expires_at + 1)
        new_claim = queue.claim_next(owner="worker-a", lease_seconds=60)
        assert new_claim is not None
        WorkerProcessRegistry(temp_dir).register_running(
            task_id="scheduler-task",
            worker_id="worker-a",
            worker_instance_id="worker-a-old-instance",
            attempt_id="worker-a-old-attempt",
            pid=os.getpid(),
            server_instance_id="server-test",
            lease_generation=old_claim.lease_generation,
            queue_generation=old_claim.generation,
            argv=[sys.executable, "-m", "pytest"],
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scheduler = json.loads(request.urlopen(url + "/api/scheduler", timeout=5).read().decode("utf-8"))["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert new_claim.lease_generation != old_claim.lease_generation
        assert scheduler["child_processes"][0]["validation_state"] == "verified"
        assert scheduler["active_workers"] == []
        assert scheduler["orphaned_leases"][0]["reason"] == "active_lease_without_verified_child_process_identity_match"


@pytest.mark.parametrize(
    ("field", "replacement", "expected_error"),
    [
        ("attempt_id", "wrong-attempt", None),
        ("worker_instance_id", "wrong-instance", None),
        ("server_instance_id", "untrusted-server", "server_instance_untrusted"),
    ],
)
def test_desktop_scheduler_active_workers_require_exact_claim_identity_and_trusted_server(
    monkeypatch,
    field,
    replacement,
    expected_error,
):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(app_server_module, "_os_process_identity", lambda pid: {"executable": sys.executable, "command_line": "pytest"})
        monkeypatch.setattr(app_server_module, "_command_line_matches", lambda argv, command_line: True)
        _write_server_instances(temp_dir)
        create_demo_task(temp_dir, task_id="scheduler-task")
        queue = FilePersistentTaskQueue(temp_dir)
        task = FileTaskStore(temp_dir).load("scheduler-task")
        queue.enqueue(task, project_key="common-park", task_store=FileTaskStore(temp_dir))
        claim = queue.claim_next(owner="worker-a", lease_seconds=60)
        assert claim is not None
        record = {
            "task_id": "scheduler-task",
            "worker_id": "worker-a",
            "worker_instance_id": str(claim.metadata["worker_instance_id"]),
            "attempt_id": str(claim.metadata["attempt_id"]),
            "pid": os.getpid(),
            "server_instance_id": "server-test",
            "lease_generation": claim.lease_generation,
            "queue_generation": claim.generation,
            "argv": [sys.executable, "-m", "pytest"],
        }
        record[field] = replacement
        WorkerProcessRegistry(temp_dir).register_running(**record)
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scheduler = json.loads(request.urlopen(url + "/api/scheduler", timeout=5).read().decode("utf-8"))["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert scheduler["active_workers"] == []
        assert scheduler["orphaned_lease_count"] == 1
        assert scheduler["orphaned_leases"][0]["reason"] == "active_lease_without_verified_child_process_identity_match"
        if expected_error is None:
            assert scheduler["child_processes"][0]["validation_state"] == "verified"
        else:
            assert expected_error in scheduler["child_processes"][0]["validation_errors"]


def test_desktop_scheduler_terminal_worker_pid_missing_is_verified():
    with workspace_temp_dir() as temp_dir:
        _write_server_instances(temp_dir)
        create_demo_task(temp_dir, task_id="scheduler-task")
        registry = WorkerProcessRegistry(temp_dir)
        registry.register_running(
            task_id="scheduler-task",
            worker_id="worker-a",
            worker_instance_id="worker-a-instance",
            attempt_id="worker-a-terminal",
            pid=12345,
            server_instance_id="server-test",
            lease_generation=1,
            queue_generation=1,
            argv=[sys.executable, "-c", "print('done')"],
        )
        registry.mark_terminal("worker-a-terminal", lifecycle_state="completed", exit_code=0, exit_reason="completed")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scheduler = json.loads(request.urlopen(url + "/api/scheduler", timeout=5).read().decode("utf-8"))["payload"]
        finally:
            server.shutdown()
            server.server_close()

        child = scheduler["child_processes"][0]
        assert child["pid_alive"] is False
        assert child["lifecycle_state"] == "completed"
        assert child["validation_state"] == "verified"
        assert child["active"] is False


def test_desktop_once_includes_shell_state():
    with workspace_temp_dir() as temp_dir:
        workspace = temp_dir / "workspace"
        workspace.mkdir()
        create_demo_task(temp_dir, task_id="task-a")
        FileProjectRegistry(temp_dir / "_desktop" / "config" / "project-registry.json").bind(
            ProjectProfile(
                project_id="common-park",
                name="Common Park",
                workspaces=[WorkspaceProfile(workspace_id="main", root=str(workspace), project_id="common-park")],
            )
        )
        chat_session_dir = temp_dir / "chat_sessions"
        chat_session_dir.mkdir(parents=True)
        (chat_session_dir / "conversation_registry.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "conversations": [
                        {
                            "conversation_id": "conv-a",
                            "task_id": "task-a",
                            "project_id": "common-park",
                            "status_bucket": "active",
                            "run_root": str(temp_dir.resolve()),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        queue = FilePersistentTaskQueue(temp_dir)
        queue.enqueue(FileTaskStore(temp_dir).load("task-a"), project_key="common-park", task_store=FileTaskStore(temp_dir))
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = run_once(DesktopClientConfig(run_root=temp_dir, server_url=url, auto_start_server=True))
        finally:
            server.shutdown()
            server.server_close()

        assert payload["projects"]["projects"][0]["project_id"] == "common-park"
        assert payload["sessions"]["sessions"][0]["source_stores"] == ["conversation_registry"]
        assert payload["sessions"]["sessions"][0]["task_id"] == "task-a"
        assert payload["processes"]["current"]["status"] == "running"
        assert payload["scheduler"]["queue_records"][0]["task_id"] == "task-a"
        assert payload["scheduler"]["queue_records"][0]["status"] == "queued"
        assert Path(payload["desktop_paths"]["config_dir"]).is_dir()


def test_desktop_conversation_api_supports_same_conversation_followup_and_sse(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setenv("AGENT_WORKFLOW_DESKTOP_CONVERSATION_BACKEND", "test")
        monkeypatch.setenv("AGENT_WORKFLOW_DESKTOP_ENABLE_TEST_BACKEND", "1")
        workspace = temp_dir / "workspace"
        workspace.mkdir()
        FileProjectRegistry(temp_dir / "_desktop" / "config" / "project-registry.json").bind(
            ProjectProfile(
                project_id="common-park",
                name="Common Park",
                workspaces=[WorkspaceProfile(workspace_id="main", root=str(workspace), project_id="common-park")],
            )
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            first = create_conversation(
                url,
                conversation_id="desktop-command-plane",
                message="Check this project and explain the current problem.",
                idempotency_key="desktop-command-plane-turn-1",
            )["payload"]
            first_replay = create_conversation(
                url,
                conversation_id="desktop-command-plane",
                message="Check this project and explain the current problem.",
                idempotency_key="desktop-command-plane-turn-1",
            )["payload"]
            first_ready = False
            for _ in range(150):
                first_detail = fetch_conversation_detail(url, "desktop-command-plane")["payload"]
                if [message["role"] for message in first_detail["messages"]] == ["user", "assistant"] and first_detail.get("task", {}).get("status") == "completed":
                    first_ready = True
                    break
                time.sleep(0.1)
            assert first_ready, first_detail
            second = send_conversation_message(
                url,
                "desktop-command-plane",
                "Also inspect error handling and update the report.",
                idempotency_key="desktop-command-plane-turn-2",
            )["payload"]
            second_ready = False
            for _ in range(150):
                detail = fetch_conversation_detail(url, "desktop-command-plane")["payload"]
                if [message["role"] for message in detail["messages"]] == ["user", "assistant", "user", "assistant"] and detail.get("task", {}).get("status") == "completed":
                    second_ready = True
                    break
                time.sleep(0.1)
            assert second_ready, detail
            detail = fetch_conversation_detail(url, "desktop-command-plane")["payload"]
            events = fetch_event_replay(url, since=0)["payload"]["events"]
            once = run_once(DesktopClientConfig(run_root=temp_dir, server_url=url, auto_start_server=True))
        finally:
            server.shutdown()
            server.server_close()

        assert first["conversation_id"] == "desktop-command-plane"
        assert first_replay["idempotent_replay"] is True
        assert first_replay["task_id"] == first["task_id"]
        assert second["conversation_id"] == "desktop-command-plane"
        assert second["task_id"] != first["task_id"]
        assert second["parent_task_id"] == first["task_id"]
        assert detail["turn_count"] == 4
        assert [message["role"] for message in detail["messages"]] == ["user", "assistant", "user", "assistant"]
        assert "same conversation" in detail["messages"][-1]["message"]
        assert detail["messages"][0]["task_id"] == first["task_id"]
        assert detail["messages"][1]["task_id"] == first["task_id"]
        assert detail["messages"][2]["task_id"] == second["task_id"]
        assert detail["messages"][-1]["task_id"] == second["task_id"]
        assert first["accepted"] is True
        assert first["queue_status"] == "queued"
        assert first["idempotency_key"] == "desktop-command-plane-turn-1"
        assert second["idempotency_key"] == "desktop-command-plane-turn-2"
        assert detail["task"]["workspace_write_performed"] is False
        assert detail["task"]["report_path"] == ""
        assert detail["task"]["before_sha256"] == ""
        assert detail["task"]["after_sha256"] == ""
        assert detail["task"]["diff_ref"] == ""
        assert FileCheckpointStore(temp_dir).load(second["task_id"]).status == TaskStatus.COMPLETED
        assert len({message["conversation_id"] for message in detail["messages"]}) == 1
        assert Path(detail["transcript_ref"]).exists()
        assert any(event["event_type"] == "conversation.user" for event in events)
        assert any(event["event_type"] == "conversation.assistant" for event in events)
        assert any(event["event_type"] == "task.created" for event in events)
        assert any(event["event_type"] == "task.followup_created" for event in events)
        assert any(event["event_type"] == "stage_started" for event in events)
        assert any(event["event_type"] == "model.invocation_started" for event in events)
        assert any(event["event_type"] == "model.invocation_completed" for event in events)
        assert any(event["event_type"] == "stage_completed" for event in events)
        assert any(event["event_type"] == "terminal" for event in events)
        assert Path(detail["tasks"][0]["model_input_ref"]).exists()
        assert Path(detail["tasks"][1]["model_input_ref"]).exists()
        assert detail["task"]["status"] == "completed"
        assert once["conversations"]["conversations"][0]["conversation_id"] == "desktop-command-plane"
        assert once["sessions"]["sessions"][0]["conversation_id"] == "desktop-command-plane"


def test_desktop_conversation_runner_fails_closed_when_codex_backend_fails():
    class FailingBackend:
        name = "codex"

        def execute(self, **_kwargs):
            raise RuntimeError("bounded worker failure")

    with workspace_temp_dir() as temp_dir:
        task = TaskSession(
            task_id="desktop-fail-closed",
            current_stage="desktop_conversation_agent",
            status=TaskStatus.RUNNING,
            metadata={
                "conversation_id": "desktop-fail-closed-conversation",
                "model_input": "test failure",
                "model_invocation_id": "failure-model",
                "workflow_stage_run_id": "failure-stage",
            },
        )
        FileTaskStore(temp_dir).save(task)
        runner = DesktopConversationWorkflowRunner(temp_dir, backend=FailingBackend())
        context = ContextPackage(
            task_id=task.task_id,
            stage_id="desktop_conversation_agent",
            role="executor",
            runner=runner.name,
            sandbox="workspace_write",
        )

        with pytest.raises(RuntimeError, match="bounded worker failure"):
            runner.run(context)

        failed_task = FileTaskStore(temp_dir).load(task.task_id)
        checkpoint = FileCheckpointStore(temp_dir).load(task.task_id)
        event_types = {event.event_type for event in FileEventStore(temp_dir).list(task.task_id)}
        assert failed_task.status == TaskStatus.FAILED
        assert failed_task.metadata["queue_status"] == "failed"
        assert checkpoint.status == TaskStatus.FAILED
        assert {"model.invocation_failed", "conversation.turn_failed", "workflow.stage_failed"} <= event_types


@pytest.mark.parametrize(
    ("action", "lifecycle_state", "expected_status", "queue_status"),
    [
        ("pause", "paused", TaskStatus.NEEDS_HUMAN, "waiting"),
        ("stop", "stopped", TaskStatus.FAILED, "failed"),
        ("cancel", "cancelled", TaskStatus.FAILED, "failed"),
    ],
)
def test_desktop_conversation_runner_preserves_lifecycle_control_on_worker_exit(
    action, lifecycle_state, expected_status, queue_status
):
    class InterruptedBackend:
        name = "codex"

        def __init__(self, root: Path):
            self.root = root

        def execute(self, *, task_id: str, **_kwargs):
            control_path = self.root / "_desktop" / "controls" / f"{task_id}.json"
            control_path.parent.mkdir(parents=True, exist_ok=True)
            control_path.write_text(
                json.dumps({"task_id": task_id, "action": action}),
                encoding="utf-8",
            )
            raise RuntimeError("worker terminated by desktop control")

    with workspace_temp_dir() as temp_dir:
        task = TaskSession(
            task_id=f"desktop-{action}-control",
            current_stage="desktop_conversation_agent",
            status=TaskStatus.RUNNING,
            metadata={
                "conversation_id": f"desktop-{action}-conversation",
                "model_input": "controlled interruption",
                "model_invocation_id": f"{action}-model",
                "workflow_stage_run_id": f"{action}-stage",
            },
        )
        FileTaskStore(temp_dir).save(task)
        runner = DesktopConversationWorkflowRunner(
            temp_dir, backend=InterruptedBackend(temp_dir)
        )
        context = ContextPackage(
            task_id=task.task_id,
            stage_id="desktop_conversation_agent",
            role="executor",
            runner=runner.name,
            sandbox="workspace_write",
        )

        with pytest.raises(RuntimeError, match="desktop control"):
            runner.run(context)

        controlled = FileTaskStore(temp_dir).load(task.task_id)
        assert controlled.status == expected_status
        assert controlled.metadata["desktop_lifecycle_state"] == lifecycle_state
        assert controlled.metadata["queue_status"] == queue_status
        assert not FileCheckpointStore(temp_dir).exists(task.task_id)


def _tree_fingerprint(root: Path) -> dict[str, str]:
    result = {}
    if not root.exists():
        return result
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        result[str(path.relative_to(root))] = path.read_bytes().hex()
    return result


def test_desktop_bootstrap_rejects_directory_mismatch_even_with_valid_checksum():
    with workspace_temp_dir() as temp_dir:
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        server.server_close()
        bootstrap_path = Path(_desktop_paths(temp_dir)["bootstrap_record"])
        payload = json.loads(bootstrap_path.read_text(encoding="utf-8"))
        payload["directories"]["data_dir"] = str((temp_dir / "wrong-data").resolve())
        payload["checksum"] = _checksum_payload(payload)
        bootstrap_path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(ValueError, match="directories mismatch"):
            build_server(AppServerConfig(run_root=temp_dir, port=0))


@pytest.mark.parametrize(
    ("mutation", "match"),
    [
        ("schema", "schema_version"),
        ("run_root", "run_root mismatch"),
        ("checksum", "checksum mismatch"),
    ],
)
def test_desktop_bootstrap_rejects_corrupt_existing_record(mutation, match):
    with workspace_temp_dir() as temp_dir:
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        server.server_close()
        bootstrap_path = Path(_desktop_paths(temp_dir)["bootstrap_record"])
        payload = json.loads(bootstrap_path.read_text(encoding="utf-8"))
        if mutation == "schema":
            payload["schema_version"] = 2
            payload["checksum"] = _checksum_payload(payload)
        elif mutation == "run_root":
            payload["run_root"] = str((temp_dir / "other-root").resolve())
            payload["checksum"] = _checksum_payload(payload)
        elif mutation == "checksum":
            payload["checksum"] = "bad"

        bootstrap_path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(ValueError, match=match):
            build_server(AppServerConfig(run_root=temp_dir, port=0))


def test_desktop_shell_get_endpoints_do_not_mutate_bootstrapped_tree():
    with workspace_temp_dir() as temp_dir:
        workspace = temp_dir / "workspace"
        workspace.mkdir()
        create_demo_task(temp_dir, task_id="task-a")
        FileProjectRegistry(temp_dir / "_desktop" / "config" / "project-registry.json").bind(
            ProjectProfile(
                project_id="common-park",
                name="Common Park",
                workspaces=[WorkspaceProfile(workspace_id="main", root=str(workspace), project_id="common-park")],
            )
        )
        chat_session_dir = temp_dir / "chat_sessions"
        chat_session_dir.mkdir(parents=True)
        (chat_session_dir / "conversation_registry.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "conversations": [
                        {
                            "conversation_id": "conv-a",
                            "task_id": "task-a",
                            "project_id": "common-park",
                            "run_root": str(temp_dir.resolve()),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            before = _tree_fingerprint(temp_dir)
            for endpoint in ("/health", "/api/desktop/paths", "/api/projects", "/api/sessions", "/api/processes"):
                request.urlopen(url + endpoint, timeout=5).read()
            after = _tree_fingerprint(temp_dir)
        finally:
            server.shutdown()
            server.server_close()

        assert after == before


def test_desktop_sessions_mark_invalid_schema_and_missing_task():
    with workspace_temp_dir() as temp_dir:
        workspace = temp_dir / "workspace"
        workspace.mkdir()
        FileProjectRegistry(temp_dir / "_desktop" / "config" / "project-registry.json").bind(
            ProjectProfile(
                project_id="common-park",
                name="Common Park",
                workspaces=[WorkspaceProfile(workspace_id="main", root=str(workspace), project_id="common-park")],
            )
        )
        chat_session_dir = temp_dir / "chat_sessions"
        chat_session_dir.mkdir(parents=True)
        (chat_session_dir / "conversation_registry.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "conversations": [
                        {
                            "conversation_id": "conv-missing",
                            "task_id": "missing-task",
                            "project_id": "common-park",
                            "run_root": str(temp_dir.resolve()),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (chat_session_dir / "bad.json").write_text(json.dumps({"schema_version": "bad"}), encoding="utf-8")
        (chat_session_dir / "missing-run-root.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "session_id": "missing-run-root",
                    "conversation_id": "missing-run-root",
                    "task_id": "missing-task",
                    "project_id": "common-park",
                    "status": "active",
                }
            ),
            encoding="utf-8",
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            sessions = json.loads(request.urlopen(url + "/api/sessions", timeout=5).read().decode("utf-8"))["payload"]["sessions"]
        finally:
            server.shutdown()
            server.server_close()

        by_id = {session["session_id"]: session for session in sessions}
        assert by_id["conv-missing"]["validation_state"] == "invalid"
        assert "task_id not found" in by_id["conv-missing"]["error"]
        assert by_id["invalid-bad"]["validation_state"] == "invalid"
        assert by_id["invalid-missing-run-root"]["validation_state"] == "invalid"
        assert "run_root mismatch" in by_id["invalid-missing-run-root"]["error"]


def test_desktop_sessions_reject_copied_records_from_other_run_root():
    with workspace_temp_dir() as temp_dir:
        root_a = temp_dir / "a"
        root_b = temp_dir / "b"
        for root, label in ((root_a, "a"), (root_b, "b")):
            workspace = root / "workspace"
            workspace.mkdir(parents=True)
            create_demo_task(root, task_id="same-task")
            FileProjectRegistry(root / "_desktop" / "config" / "project-registry.json").bind(
                ProjectProfile(
                    project_id="same-project",
                    name=f"Project {label}",
                    workspaces=[WorkspaceProfile(workspace_id=f"main-{label}", root=str(workspace), project_id="same-project")],
                )
            )
        chat_a = root_a / "chat_sessions"
        chat_a.mkdir(parents=True)
        (chat_a / "conversation_registry.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "conversations": [
                        {
                            "conversation_id": "copied-conv",
                            "task_id": "same-task",
                            "project_id": "same-project",
                            "run_root": str(root_a.resolve()),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (chat_a / "copied-conv.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "session_id": "copied-conv",
                    "conversation_id": "copied-conv",
                    "task_id": "same-task",
                    "project_id": "same-project",
                    "run_root": str(root_a.resolve()),
                }
            ),
            encoding="utf-8",
        )
        wdir_a = root_a / "_desktop" / "worktree-sessions"
        FileWorktreeSessionStore(wdir_a).save(
            WorktreeSession(
                task_id="same-task",
                branch="codex/same-task",
                worktree_path=str(root_a / "workspace" / "same-task"),
                base_workspace=str(root_a / "workspace"),
                base_head="0" * 40,
                cleanup_plan=WorktreeCleanupPlan(worktree_path=str(root_a / "workspace" / "same-task"), branch="codex/same-task"),
            )
        )
        (wdir_a / "worktree-session-links.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "links": [
                        {
                            "task_id": "same-task",
                            "conversation_id": "copied-conv",
                            "project_id": "same-project",
                            "run_root": str(root_a.resolve()),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        chat_b = root_b / "chat_sessions"
        chat_b.mkdir(parents=True)
        (chat_b / "conversation_registry.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "conversations": [
                        {
                            "conversation_id": "normal-b-conv",
                            "task_id": "same-task",
                            "project_id": "same-project",
                            "run_root": str(root_b.resolve()),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        shutil.copy2(chat_a / "copied-conv.json", chat_b / "copied-conv.json")
        wdir_b = root_b / "_desktop" / "worktree-sessions"
        wdir_b.mkdir(parents=True, exist_ok=True)
        shutil.copy2(wdir_a / "same-task.json", wdir_b / "same-task.json")
        shutil.copy2(wdir_a / "worktree-session-links.json", wdir_b / "worktree-session-links.json")

        server = build_server(AppServerConfig(run_root=root_b, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            sessions = json.loads(request.urlopen(url + "/api/sessions", timeout=5).read().decode("utf-8"))["payload"]["sessions"]
        finally:
            server.shutdown()
            server.server_close()

        by_id = {session["session_id"]: session for session in sessions}
        assert by_id["normal-b-conv"]["validation_state"] == "valid"
        assert by_id["invalid-copied-conv"]["validation_state"] == "invalid"
        assert "run_root mismatch" in by_id["invalid-copied-conv"]["error"]
        assert by_id["invalid-same-task"]["validation_state"] == "invalid"
        assert "run_root mismatch" in by_id["invalid-same-task"]["error"]


def test_desktop_process_registry_statuses_and_identity_validation():
    with workspace_temp_dir() as temp_dir:
        process_dir = temp_dir / "_desktop" / "processes"
        process_dir.mkdir(parents=True)
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            _write_server_instances(temp_dir)
            running = {
                "schema_version": 1,
                "process_id": "running",
                "pid": worker.pid,
                "owner": "test-owner",
                "server_instance_id": "server-test",
                "run_root": str(temp_dir.resolve()),
                "lifecycle_state": "running",
                "executable": sys.executable,
                "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                "command_hash": _normalized_command_hash([sys.executable, "-c", "import time; time.sleep(30)"]),
                "started_at": _now_iso(),
                "last_seen": _now_iso(),
            }
            running["checksum"] = _checksum_payload(running)
            (process_dir / "running.json").write_text(json.dumps(running), encoding="utf-8")
            wrong_root = {**running, "process_id": "wrong-root", "run_root": str((temp_dir / "other").resolve())}
            wrong_root["checksum"] = _checksum_payload(wrong_root)
            (process_dir / "wrong-root.json").write_text(json.dumps(wrong_root), encoding="utf-8")
            bad_checksum = {**running, "process_id": "bad-checksum", "checksum": "bad"}
            (process_dir / "bad-checksum.json").write_text(json.dumps(bad_checksum), encoding="utf-8")
            identity = {**running, "process_id": "identity", "executable": str(temp_dir / "other-python.exe")}
            identity["checksum"] = _checksum_payload(identity)
            (process_dir / "identity.json").write_text(json.dumps(identity), encoding="utf-8")
            untrusted = {**running, "process_id": "untrusted", "server_instance_id": "other-server"}
            untrusted["checksum"] = _checksum_payload(untrusted)
            (process_dir / "untrusted.json").write_text(json.dumps(untrusted), encoding="utf-8")
            exited_live = {
                **running,
                "process_id": "exited-live",
                "lifecycle_state": "exited",
                "ended_at": _now_iso(),
                "exit_code": 0,
            }
            exited_live["checksum"] = _checksum_payload(exited_live)
            (process_dir / "exited-live.json").write_text(json.dumps(exited_live), encoding="utf-8")
            server = build_server(AppServerConfig(run_root=temp_dir, port=0))
            host, port = server.server_address
            url = f"http://{host}:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                processes = json.loads(request.urlopen(url + "/api/processes", timeout=5).read().decode("utf-8"))["payload"]["managed"]
                worker.terminate()
                worker.wait(timeout=5)
                exited = {
                    **running,
                    "lifecycle_state": "exited",
                    "ended_at": "2026-07-18T00:00:01Z",
                    "exit_code": 0,
                }
                exited["checksum"] = _checksum_payload(exited)
                (process_dir / "running.json").write_text(json.dumps(exited), encoding="utf-8")
                after_exit = json.loads(request.urlopen(url + "/api/processes", timeout=5).read().decode("utf-8"))["payload"]["managed"]
            finally:
                server.shutdown()
                server.server_close()
        finally:
            if worker.poll() is None:
                worker.terminate()
                worker.wait(timeout=5)

        by_id = {process["process_id"]: process for process in processes}
        after_exit_by_id = {process["process_id"]: process for process in after_exit}
        assert by_id["running"]["status"] == "running"
        assert by_id["running"]["server_instance_trusted"] is True
        assert by_id["running"]["heartbeat_fresh"] is True
        assert by_id["running"]["os_command_line_matches"] is True
        assert by_id["running"]["os_executable_matches"] is True
        assert by_id["running"]["identity_validation_state"] == "verified"
        assert after_exit_by_id["running"]["status"] == "exited"
        assert after_exit_by_id["running"]["exit_code"] == 0
        assert by_id["identity"]["status"] == "identity_mismatch"
        assert by_id["exited-live"]["status"] == "identity_mismatch"
        assert by_id["untrusted"]["status"] == "invalid"
        assert "server_instance_id is not trusted" in by_id["untrusted"]["error"]
        assert by_id["wrong-root"]["status"] == "invalid"
        assert "run_root mismatch" in by_id["wrong-root"]["error"]
        assert by_id["bad-checksum"]["status"] == "invalid"
        assert "checksum mismatch" in by_id["bad-checksum"]["error"]


def test_desktop_process_identity_unverified_keeps_runtime_status(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        process_dir = temp_dir / "_desktop" / "processes"
        process_dir.mkdir(parents=True)
        _write_server_instances(temp_dir)
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            argv = [sys.executable, "-c", "import time; time.sleep(30)"]
            record = {
                "schema_version": 1,
                "process_id": "unverified",
                "pid": worker.pid,
                "owner": "test-owner",
                "server_instance_id": "server-test",
                "run_root": str(temp_dir.resolve()),
                "lifecycle_state": "running",
                "executable": sys.executable,
                "argv": argv,
                "command_hash": _normalized_command_hash(argv),
                "started_at": _now_iso(),
                "last_seen": _now_iso(),
            }
            record["checksum"] = _checksum_payload(record)
            (process_dir / "unverified.json").write_text(json.dumps(record), encoding="utf-8")
            monkeypatch.setattr(app_server_module, "_os_process_identity", lambda pid: {"executable": "", "command_line": ""})
            server = build_server(AppServerConfig(run_root=temp_dir, port=0))
            host, port = server.server_address
            url = f"http://{host}:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                process = json.loads(request.urlopen(url + "/api/processes", timeout=5).read().decode("utf-8"))["payload"]["managed"][0]
            finally:
                server.shutdown()
                server.server_close()
        finally:
            worker.terminate()
            worker.wait(timeout=5)

        assert process["status"] == "running"
        assert process["identity_validation_state"] == "unverified"
        assert "unavailable" in process["identity_validation_reason"]


def test_desktop_process_identity_mismatch_requires_parsed_command_mismatch(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        process_dir = temp_dir / "_desktop" / "processes"
        process_dir.mkdir(parents=True)
        _write_server_instances(temp_dir)
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            argv = [sys.executable, "-c", "import time; time.sleep(30)"]
            record = {
                "schema_version": 1,
                "process_id": "mismatch",
                "pid": worker.pid,
                "owner": "test-owner",
                "server_instance_id": "server-test",
                "run_root": str(temp_dir.resolve()),
                "lifecycle_state": "running",
                "executable": sys.executable,
                "argv": argv,
                "command_hash": _normalized_command_hash(argv),
                "started_at": _now_iso(),
                "last_seen": _now_iso(),
            }
            record["checksum"] = _checksum_payload(record)
            (process_dir / "mismatch.json").write_text(json.dumps(record), encoding="utf-8")
            monkeypatch.setattr(
                app_server_module,
                "_os_process_identity",
                lambda pid: {"executable": sys.executable, "command_line": f'"{sys.executable}" -c "print(1)"'},
            )
            server = build_server(AppServerConfig(run_root=temp_dir, port=0))
            host, port = server.server_address
            url = f"http://{host}:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                process = json.loads(request.urlopen(url + "/api/processes", timeout=5).read().decode("utf-8"))["payload"]["managed"][0]
            finally:
                server.shutdown()
                server.server_close()
        finally:
            worker.terminate()
            worker.wait(timeout=5)

        assert process["status"] == "identity_mismatch"
        assert process["identity_validation_state"] == "mismatch"
        assert process["os_command_line_matches"] is False


def test_desktop_command_line_matches_parsed_arguments_without_substring_fallback():
    python_path = Path(sys.executable).resolve()
    mixed_case = str(python_path).swapcase()
    assert _command_line_matches([mixed_case, "-c", "print('hello world')"], f'"{python_path}" -c "print(\'hello world\')"')

    relative_equivalent = str(Path(".venv") / "Scripts" / ".." / "Scripts" / Path(sys.executable).name)
    assert _command_line_matches([relative_equivalent, "-m", "agent_workflow_sdk.cli"], f'"{python_path}" -m agent_workflow_sdk.cli')

    spaced_path = Path("C:/Program Files/Python/python.exe")
    assert _command_line_matches([str(spaced_path), "-c", "import time"], f'"{spaced_path}" -c "import time"')

    assert not _command_line_matches([str(python_path), "-c", "print(10)"], f'"{python_path}" -c "print(100)"')
    assert not _command_line_matches([str(python_path), "-m", "module"], f'"{python_path}" module -m')
    assert not _command_line_matches([str(python_path), "-m"], f'"{python_path}" -m module')


def test_desktop_running_record_with_dead_pid_is_stale():
    with workspace_temp_dir() as temp_dir:
        process_dir = temp_dir / "_desktop" / "processes"
        process_dir.mkdir(parents=True)
        _write_server_instances(temp_dir)
        argv = [sys.executable, "-c", "import time; time.sleep(30)"]
        record = {
            "schema_version": 1,
            "process_id": "dead-running",
            "pid": 999999,
            "owner": "test-owner",
            "server_instance_id": "server-test",
            "run_root": str(temp_dir.resolve()),
            "lifecycle_state": "running",
            "executable": sys.executable,
            "argv": argv,
            "command_hash": _normalized_command_hash(argv),
            "started_at": _now_iso(),
            "last_seen": _now_iso(),
        }
        record["checksum"] = _checksum_payload(record)
        (process_dir / "dead-running.json").write_text(json.dumps(record), encoding="utf-8")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            process = json.loads(request.urlopen(url + "/api/processes", timeout=5).read().decode("utf-8"))["payload"]["managed"][0]
        finally:
            server.shutdown()
            server.server_close()

        assert process["status"] == "stale"
        assert process["identity_validation_state"] == "not_applicable"


def test_task_detail_reads_checkpoint_artifacts_receipts_manifest_and_approval():
    with workspace_temp_dir() as temp_dir:
        _write_detail_fixture(temp_dir)
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            detail = request.urlopen(url + "/api/tasks/desktop-task", timeout=5).read().decode("utf-8")
            payload = json.loads(detail)["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert payload["checkpoint"]["workflow_id"] == "desktop-phase1"
        assert [item["artifact_id"] for item in payload["artifacts"]] == ["approval-decision", "artifact-alpha"]
        assert all(item["receipt"] for item in payload["artifact_details"])
        assert all(item["manifest"] for item in payload["artifact_details"])
        assert payload["approval"]["state"] == "approved"
        assert payload["approval"]["decision"] == "APPROVED"
        assert payload["approval"]["source_artifact_id"] == "approval-decision"
        assert payload["approval"]["approval_id"] == "approval-1"
        assert payload["approval"]["artifact_ids"] == ["approval-decision"]
        assert payload["artifact_repair"] == {"state": "absent"}
        assert payload["resume_repair"] == {"state": "absent"}
        assert [event["event_type"] for event in payload["events"]] == ["task_seeded", "task_detail_updated"]


def test_task_detail_surfaces_artifact_repair_without_failing():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        artifact_dir = temp_dir / "desktop-task" / "artifacts"
        artifact_dir.mkdir(parents=True)
        (artifact_dir / "artifact-alpha.json").write_text("{}", encoding="utf-8")
        transaction_dir = temp_dir / "desktop-task" / "artifact-transactions"
        transaction_dir.mkdir(parents=True)
        (transaction_dir / "pending.json").write_text('{"status":"pending"}', encoding="utf-8")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            detail = request.urlopen(url + "/api/tasks/desktop-task", timeout=5).read().decode("utf-8")
            payload = json.loads(detail)["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert payload["artifact_repair"]["state"] == "present"
        assert payload["artifact_repair"]["status"] == "repair_required"
        assert payload["artifact_read_error"]
        assert payload["artifacts"] == []


def test_task_detail_reads_scheduler_resume_repair_path():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        repair_dir = temp_dir / "_scheduler" / "resume-repair-required"
        repair_dir.mkdir(parents=True)
        repair_payload = {"task_id": "desktop-task", "repair_required": True, "reason": "receipt_recovery_failed"}
        (repair_dir / "desktop-task.json").write_text(json.dumps(repair_payload), encoding="utf-8")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            detail = request.urlopen(url + "/api/tasks/desktop-task", timeout=5).read().decode("utf-8")
            payload = json.loads(detail)["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert payload["resume_repair"]["state"] == "present"
        assert payload["resume_repair"]["source"] == "per-task"
        assert payload["resume_repair"]["repair"]["reason"] == "receipt_recovery_failed"


def test_task_detail_reads_global_scheduler_resume_repair_path():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        repair_payload = {"task_id": "*", "repair_required": True, "reason": "global_repair_gate"}
        repair_path = temp_dir / "_scheduler" / "resume-repair-required.json"
        repair_path.parent.mkdir(parents=True)
        repair_path.write_text(json.dumps(repair_payload), encoding="utf-8")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            detail = request.urlopen(url + "/api/tasks/desktop-task", timeout=5).read().decode("utf-8")
            payload = json.loads(detail)["payload"]
        finally:
            server.shutdown()
            server.server_close()

        assert payload["resume_repair"]["state"] == "present"
        assert payload["resume_repair"]["source"] == "global"
        assert payload["resume_repair"]["reason"] == "global_repair_gate"


def test_task_detail_outputs_real_approval_states():
    cases = [
        ("absent", None, "absent", ""),
        ("pending", ("approval_request", {}), "pending", "PENDING"),
        ("approved", ("approval_decision", {"status": "APPROVED", "approval_id": "approval-1"}), "approved", "APPROVED"),
        ("rejected", ("approval_decision", {"status": "REJECTED", "approval_id": "approval-2"}), "rejected", "REJECTED"),
    ]
    for case_name, artifact_spec, expected_state, expected_decision in cases:
        with workspace_temp_dir() as temp_dir:
            create_demo_task(temp_dir, task_id="desktop-task")
            if artifact_spec is not None:
                schema, content = artifact_spec
                FileArtifactStore(temp_dir).write_artifact(
                    Artifact(
                        task_id="desktop-task",
                        artifact_id=f"{case_name}-approval",
                        stage_id="approval",
                        name=f"{case_name}-approval",
                        kind=schema,
                        schema=schema,
                        content=content,
                    )
                )
            server = build_server(AppServerConfig(run_root=temp_dir, port=0))
            host, port = server.server_address
            url = f"http://{host}:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                detail = request.urlopen(url + "/api/tasks/desktop-task", timeout=5).read().decode("utf-8")
                approval = json.loads(detail)["payload"]["approval"]
            finally:
                server.shutdown()
                server.server_close()

            assert approval["state"] == expected_state
            assert approval["decision"] == expected_decision


def test_task_detail_uses_latest_approval_revision():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="desktop-task",
                artifact_id="approval-decision",
                stage_id="approval",
                name="approval-decision",
                kind="approval_decision",
                schema="approval_decision",
                content={"status": "APPROVED", "approval_id": "approval-1"},
            )
        )
        store.write_artifact(
            Artifact(
                task_id="desktop-task",
                artifact_id="approval-decision",
                stage_id="approval",
                name="approval-decision",
                kind="approval_decision",
                schema="approval_decision",
                content={"status": "REJECTED", "approval_id": "approval-1"},
            )
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            detail = request.urlopen(url + "/api/tasks/desktop-task", timeout=5).read().decode("utf-8")
            approval = json.loads(detail)["payload"]["approval"]
        finally:
            server.shutdown()
            server.server_close()

        assert approval["state"] == "rejected"
        assert approval["decision"] == "REJECTED"
        assert approval["source_artifact_id"] == "approval-decision"


def test_task_list_and_desktop_snapshot_show_repair_required():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        artifact_dir = temp_dir / "desktop-task" / "artifacts"
        artifact_dir.mkdir(parents=True)
        (artifact_dir / "artifact-alpha.json").write_text("{}", encoding="utf-8")
        transaction_dir = temp_dir / "desktop-task" / "artifact-transactions"
        transaction_dir.mkdir(parents=True)
        (transaction_dir / "pending.json").write_text('{"status":"pending"}', encoding="utf-8")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            task_list = json.loads(request.urlopen(url + "/api/tasks", timeout=5).read().decode("utf-8"))["payload"]["tasks"]
            desktop_tasks = run_once(
                DesktopClientConfig(run_root=temp_dir, server_url=url, auto_start_server=True)
            )["tasks"]
        finally:
            server.shutdown()
            server.server_close()

        assert task_list[0]["repair_required"] is True
        assert task_list[0]["artifact_repair_state"] == "present"
        assert desktop_tasks[0]["repair_required"] is True
        assert desktop_tasks[0]["artifact_repair_state"] == "present"


def test_cli_desktop_task_detail_outputs_real_detail_json(capsys):
    with workspace_temp_dir() as temp_dir:
        _write_detail_fixture(temp_dir)
        code = main(["desktop-task-detail", "--run-root", str(temp_dir), "--task-id", "desktop-task", "--json"])

        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["task"]["task_id"] == "desktop-task"
        assert payload["checkpoint"]["workflow_id"] == "desktop-phase1"
        assert [item["artifact_id"] for item in payload["artifacts"]] == ["approval-decision", "artifact-alpha"]


def test_desktop_once_detail_snapshot_matches_app_server_detail():
    with workspace_temp_dir() as temp_dir:
        _write_detail_fixture(temp_dir)
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            app_detail = json.loads(request.urlopen(url + "/api/tasks/desktop-task", timeout=5).read().decode("utf-8"))["payload"]
            desktop = run_once(
                DesktopClientConfig(
                    run_root=temp_dir,
                    server_url=url,
                    auto_start_server=True,
                    detail_task_id="desktop-task",
                )
            )["detail"]
        finally:
            server.shutdown()
            server.server_close()

        assert desktop["task"] == app_detail["task"]
        assert desktop["checkpoint"] == app_detail["checkpoint"]
        assert [item["artifact_id"] for item in desktop["artifacts"]] == [
            item["artifact_id"] for item in app_detail["artifacts"]
        ]
        assert [event["event_id"] for event in desktop["events"]] == [event["event_id"] for event in app_detail["events"]]
        assert desktop["approval"] == app_detail["approval"]
        assert desktop["artifact_repair"] == app_detail["artifact_repair"]
        assert desktop["resume_repair"] == app_detail["resume_repair"]


def test_app_server_rejects_non_loopback_host():
    with workspace_temp_dir() as temp_dir:
        with pytest.raises(ValueError):
            build_server(AppServerConfig(run_root=temp_dir, host="0.0.0.0", port=0))


def test_desktop_rejects_existing_server_for_different_run_root():
    with workspace_temp_dir() as temp_dir:
        root_a = temp_dir / "a"
        root_b = temp_dir / "b"
        create_demo_task(root_a, task_id="a-task")
        create_demo_task(root_b, task_id="b-task")
        server = build_server(AppServerConfig(run_root=root_a, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(AppServerScopeMismatch):
                run_once(DesktopClientConfig(run_root=root_b, server_url=url, auto_start_server=True))
        finally:
            server.shutdown()
            server.server_close()


def test_desktop_rejects_non_loopback_server_url():
    with workspace_temp_dir() as temp_dir:
        with pytest.raises(AppServerScopeMismatch):
            run_once(
                DesktopClientConfig(
                    run_root=temp_dir,
                    server_url="http://example.com:8765",
                    auto_start_server=True,
                )
            )


def test_sse_stream_session_close_unblocks_reader_thread():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        session = SseStreamSession(url, since=1, timeout_seconds=30.0)
        seen: list[dict] = []
        errors: list[str] = []

        def read() -> None:
            try:
                for event in session.events():
                    seen.append(event)
            except Exception as exc:
                errors.append(type(exc).__name__)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        time.sleep(0.4)
        session.close()
        reader.join(timeout=2)
        try:
            assert not reader.is_alive()
            assert seen == []
            assert errors in ([], ["ValueError"])
        finally:
            server.shutdown()
            server.server_close()


def test_event_index_corruption_fails_closed_without_renumbering():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            first = fetch_event_replay(url, since=0)["payload"]["events"]
            (temp_dir / ".desktop-event-index.json").write_text("{broken", encoding="utf-8")
            with pytest.raises(error.HTTPError) as repair_error:
                request.urlopen(url + "/api/events?since=0", timeout=5)
        finally:
            server.shutdown()
            server.server_close()

        assert first[0]["event_seq"] == 1
        assert repair_error.value.code == 500
        assert (temp_dir / "desktop-event-index-repair-required.json").exists()


def test_event_index_repair_marker_fails_closed_even_when_index_missing():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        (temp_dir / "desktop-event-index-repair-required.json").write_text(
            json.dumps({"status": "desktop-event-index-repair-required"}),
            encoding="utf-8",
        )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(error.HTTPError) as repair_error:
                request.urlopen(url + "/api/events?since=0", timeout=5)
        finally:
            server.shutdown()
            server.server_close()

        assert repair_error.value.code == 500
        assert not (temp_dir / ".desktop-event-index.json").exists()


def test_concurrent_event_replay_assigns_unique_stable_sequences():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        for index in range(5):
            FileEventStore(temp_dir).append(
                RunEvent(
                    task_id="desktop-task",
                    stage_id="desktop_phase1_demo",
                    stage_run_id=f"event-{index}",
                    event_type=f"event_{index}",
                    message=f"Event {index}",
                    lifecycle_source="desktop_test",
                )
            )
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        results: list[list[int]] = []

        def fetch() -> None:
            results.append([event["event_seq"] for event in fetch_event_replay(url, since=0)["payload"]["events"]])

        workers = [threading.Thread(target=fetch) for _ in range(2)]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=5)
        finally:
            server.shutdown()
            server.server_close()

        assert results == [[1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6]]


def test_desktop_auto_start_reuses_existing_server_without_owning_it():
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-task")
        server = build_server(AppServerConfig(run_root=temp_dir, port=0))
        host, port = server.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = run_once(
                DesktopClientConfig(
                    run_root=temp_dir,
                    server_url=url,
                    auto_start_server=True,
                )
            )
            assert payload["status"] == "ok"
            assert payload["app_server_started_by_client"] is False
            assert payload["task_count"] == 1
            assert fetch_event_replay(url, since=0)["payload"]["events"]
        finally:
            server.shutdown()
            server.server_close()


def test_cli_desktop_client_once_outputs_json(capsys):
    with workspace_temp_dir() as temp_dir:
        create_demo_task(temp_dir, task_id="desktop-demo-task")
        code = main(
            [
                "desktop-client",
                "--run-root",
                str(temp_dir),
                "--server-url",
                "http://127.0.0.1:18769",
                "--auto-start-server",
                "--once",
                "--json",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert '"task_count": 1' in output
        assert "FileTaskStore" in output


def test_cli_desktop_client_accepts_scheduler_initial_tab_for_once_json(capsys):
    with workspace_temp_dir() as temp_dir:
        task = create_demo_task(temp_dir, task_id="scheduler-cli-task")
        FilePersistentTaskQueue(temp_dir).enqueue(
            task,
            project_key="common-park",
            task_store=FileTaskStore(temp_dir),
        )

        code = main(
            [
                "desktop-client",
                "--run-root",
                str(temp_dir),
                "--server-url",
                "http://127.0.0.1:18770",
                "--auto-start-server",
                "--once",
                "--json",
                "--initial-tab",
                "Scheduler",
            ]
        )

        assert code == 0
        output = json.loads(capsys.readouterr().out)
        assert output["scheduler"]["queue_records"][0]["task_id"] == "scheduler-cli-task"
