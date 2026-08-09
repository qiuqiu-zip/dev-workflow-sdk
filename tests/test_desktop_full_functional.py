from __future__ import annotations

import json
import base64
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from urllib import error, request

import pytest

from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.core.models import Artifact, ContextPackage, TaskSession
from agent_workflow_sdk.desktop.app_server import AppServerConfig, build_server
from agent_workflow_sdk.desktop.control_service import (
    DesktopControlError,
    DesktopControlService,
)
from agent_workflow_sdk.desktop.conversation_service import (
    ConversationBackendUnavailable,
    ConversationCommandService,
    DesktopConversationWorkflowRunner,
    conversation_title_from_entries,
)
from agent_workflow_sdk.scheduler import (
    QUEUE_STATUS_FAILED,
    QUEUE_STATUS_QUEUED,
    QUEUE_STATUS_WAITING,
    WorkerProcessRegistry,
)
from tests.helpers import workspace_temp_dir


def _init_git_workspace(path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", str(path)],
        capture_output=True,
        check=True,
        timeout=10,
    )


def _queue_status(service: DesktopControlService, task_id: str) -> str:
    return next(
        record.status for record in service.queue.list_records() if record.task_id == task_id
    )


def _json_request(url: str, *, method: str = "GET", payload: dict | None = None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = request.Request(url, method=method, data=data, headers=headers)
    with request.urlopen(req, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def test_desktop_settings_persist_and_reject_invalid_values():
    with workspace_temp_dir() as root:
        service = DesktopControlService(root)

        updated = service.update_settings(
            {
                "reasoning_effort": "low",
                "model": "gpt-5.3-codex-spark",
                "notifications": False,
            }
        )

        assert updated["settings"]["reasoning_effort"] == "low"
        assert DesktopControlService(root).settings()["settings"]["notifications"] is False
        with pytest.raises(DesktopControlError, match="reasoning_effort"):
            service.update_settings({"reasoning_effort": "unbounded"})
        receipts = service.receipts_path.read_text(encoding="utf-8").splitlines()
        assert json.loads(receipts[-1])["action"] == "settings.updated"


def test_desktop_utf8_conversation_round_trip_and_human_title():
    with workspace_temp_dir() as root:
        service = ConversationCommandService(root)
        conversation_id = "conversation-utf8-round-trip"
        message = "中文 UTF-8 round trip 123 !，。"

        accepted = service.create_conversation(
            conversation_id=conversation_id,
            message=message,
            idempotency_key="utf8-round-trip-1",
        )

        detail = service.read_detail(conversation_id)
        assert accepted["conversation_id"] == conversation_id
        assert detail["title"] == message
        assert detail["messages"][0]["message"] == message
        assert json.loads(
            (root / "chat_sessions" / "conversations" / conversation_id / "transcript.jsonl")
            .read_text(encoding="utf-8")
        )["message"] == message
        assert conversation_title_from_entries(detail["messages"], conversation_id) == message


def test_project_and_terminal_command_require_explicit_approval():
    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        _init_git_workspace(workspace)
        service = DesktopControlService(root)
        created = service.create_project(
            {"project_id": "demo", "name": "Demo", "root": str(workspace)}
        )
        assert created["workspace_status"]["git_repository"] is True

        terminal = service.create_terminal({"project_id": "demo"})["session"]
        pending = service.request_terminal_command(
            terminal["terminal_id"],
            {"command": f"{sys.executable} -c print(314159)"},
        )
        before = service.terminals()["sessions"][0]["commands"][0]
        assert before["status"] == "waiting_approval"
        assert "stdout" not in before

        resolved = service.resolve_approval(
            pending["approval"]["approval_id"], decision="approve"
        )
        command = resolved["result"]["command"]
        assert command["status"] == "completed"
        assert command["exit_code"] == 0
        assert command["stdout"].strip() == "314159"
        with pytest.raises(DesktopControlError) as exc_info:
            service.resolve_approval(
                pending["approval"]["approval_id"], decision="approve"
            )
        assert exc_info.value.code == "APPROVAL_ALREADY_RESOLVED"

        assert DesktopControlService(root).terminals()["sessions"][0]["commands"][0][
            "status"
        ] == "completed"
        service.remove_project("demo", confirmed=True)
        assert service.projects()["projects"] == []
        assert workspace.is_dir()


def test_terminal_list_bounds_large_output_for_ui_summary():
    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        _init_git_workspace(workspace)
        service = DesktopControlService(root)
        service.create_project({"project_id": "demo", "name": "Demo", "root": str(workspace)})
        terminal = service.create_terminal({"project_id": "demo"})["session"]
        pending = service.request_terminal_command(
            terminal["terminal_id"], {"command": f"{sys.executable} -c print(1)"}
        )
        payload = json.loads(service.terminals_path.read_text(encoding="utf-8"))
        payload["sessions"][0]["commands"][0].update({"status": "completed", "stdout": "x" * 25_000})
        service.terminals_path.write_text(json.dumps(payload), encoding="utf-8")
        summary = service.terminals()["sessions"][0]["commands"][0]
        assert len(summary["stdout"]) == 4_000
        assert summary["stdout_bytes"] == 25_000
        assert summary["stdout_truncated"] is True
        assert pending["approval"]["state"] == "pending"


def test_streaming_terminal_command_publishes_bounded_incremental_output():
    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        _init_git_workspace(workspace)
        fixture = workspace / "stream_fixture.py"
        fixture.write_text(
            "import sys, time\n"
            "for _ in range(40):\n"
            "    sys.stdout.write('x' * 5000)\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.01)\n",
            encoding="utf-8",
        )
        service = DesktopControlService(root)
        service.create_project({"project_id": "demo", "name": "Demo", "root": str(workspace)})
        terminal = service.create_terminal({"project_id": "demo"})["session"]
        pending = service.request_terminal_command(
            terminal["terminal_id"],
            {"command": f"{sys.executable} {fixture.name}", "stream": True},
        )
        started = time.monotonic()
        resolved = service.resolve_approval(
            pending["approval"]["approval_id"], decision="approve"
        )
        assert (time.monotonic() - started) < 1.0
        assert resolved["result"]["command"]["status"] == "running"

        deadline = time.monotonic() + 10
        observed_running = False
        command = resolved["result"]["command"]
        while time.monotonic() < deadline:
            command = service.terminals()["sessions"][0]["commands"][0]
            observed_running = observed_running or command["status"] == "running"
            if command["status"] in {"completed", "failed", "timeout"}:
                break
            time.sleep(0.05)
        assert observed_running is True
        assert command["status"] == "completed"
        assert command["exit_code"] == 0
        assert command["stdout_bytes"] == 200_000
        assert len(command["stdout"]) <= 4_000
        assert command["output_loss_count"] == 0
        assert command["output_order_error_count"] == 0
        assert command["duplicated_output_chunk_count"] == 0
        assert command["terminal_buffer_is_bounded"] is True


def test_project_can_create_isolated_qa_worktree():
    with workspace_temp_dir() as root:
        source = root / "source"
        _init_git_workspace(source)
        (source / "README.md").write_text("source\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(source), "add", "README.md"],
            capture_output=True,
            check=True,
            timeout=10,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(source),
                "-c",
                "user.name=Agent Workflow Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-m",
                "initial",
            ],
            capture_output=True,
            check=True,
            timeout=10,
        )
        service = DesktopControlService(root)

        created = service.create_project(
            {
                "project_id": "isolated",
                "name": "Isolated",
                "root": str(source),
                "create_qa_worktree": True,
                "qa_worktree_name": "isolated-qa",
            }
        )

        workspace = Path(created["project"]["workspaces"][0]["root"])
        assert created["qa_worktree_created"] is True
        assert workspace != source
        assert root.resolve() in workspace.parents
        assert (workspace / "README.md").read_text(encoding="utf-8") == "source\n"
        assert service.projects()["projects"][0]["workspaces"][0]["git_repository"] is True


def test_codex_workspace_change_waits_for_approval_then_safe_writer_applies():
    class ProposalBackend:
        name = "codex"

        def execute(self, **_kwargs):
            return {
                "text": "I prepared one bounded documentation change for approval.",
                "metadata": {
                    "backend_selected": "codex",
                    "backend_used": "codex",
                    "sdk_call_attempted": True,
                    "sdk_call_succeeded": True,
                    "fallback_used": False,
                    "fake_backend_used": False,
                },
                "workspace_changes": [
                    {
                        "path": "docs/qa/desktop-dogfood.md",
                        "operation": "create_or_update",
                        "content": "# Real desktop dogfood\n",
                    }
                ],
            }

    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        _init_git_workspace(workspace)
        controls = DesktopControlService(root)
        controls.create_project(
            {"project_id": "qa", "name": "QA", "root": str(workspace)}
        )
        conversations = ConversationCommandService(root, backend=ProposalBackend())
        conversations.create_conversation(
            conversation_id="workspace-change",
            message="",
        )
        controls.update_conversation(
            "workspace-change", "bind_project", {"project_id": "qa"}
        )
        accepted = conversations.append_user_message(
            conversation_id="workspace-change",
            message="Create the QA dogfood note.",
            idempotency_key="workspace-change-1",
            task_context={"mode": "modify", "project_id": "qa"},
        )
        task_id = accepted["task_id"]
        result = DesktopConversationWorkflowRunner(
            root, backend=ProposalBackend()
        ).run(
            ContextPackage(
                task_id=task_id,
                stage_id="desktop_conversation_agent",
                role="actor",
                runner="desktop_conversation_workflow",
            )
        )
        for artifact in result.artifacts:
            controls.artifact_store.write_artifact(artifact)

        waiting = controls.task_store.load(task_id)
        assert waiting.status == TaskStatus.NEEDS_HUMAN
        assert waiting.metadata["workspace_write_performed"] is False
        assert not (workspace / "docs" / "qa" / "desktop-dogfood.md").exists()
        approval = controls.approvals()["approvals"][0]
        assert approval["kind"] == "workspace_change"

        resolved = controls.resolve_approval(
            approval["approval_id"], decision="approve"
        )

        assert resolved["result"]["workspace_write_performed"] is True
        assert (
            workspace / "docs" / "qa" / "desktop-dogfood.md"
        ).read_text(encoding="utf-8") == "# Real desktop dogfood\n"
        resumed = controls.task_store.load(task_id)
        assert resumed.status == TaskStatus.PENDING
        assert resumed.current_stage == "desktop_conversation_agent"
        assert resumed.metadata["workspace_change_approval_consumed"] is True
        assert resumed.metadata["workspace_write_consumed"] is True
        assert resumed.metadata["workspace_write_receipt_artifact_id"]
        assert Path(resumed.metadata["diff_ref"]).read_text(encoding="utf-8")
        assert any(
            artifact.schema == "workspace_write_receipt"
            for artifact in controls.artifact_store.list_artifacts(task_id)
        )


def test_codex_workspace_change_rejects_unsafe_path_before_approval():
    class UnsafeProposalBackend:
        name = "codex"

        def execute(self, **_kwargs):
            return {
                "text": "unsafe",
                "metadata": {},
                "workspace_changes": [
                    {
                        "path": "../escape.txt",
                        "operation": "create_or_update",
                        "content": "blocked",
                    }
                ],
            }

    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        workspace.mkdir()
        task = TaskSession(
            task_id="unsafe-workspace-change",
            current_stage="desktop_conversation_agent",
            status=TaskStatus.RUNNING,
            metadata={
                "conversation_id": "unsafe-conversation",
                "workspace_root": str(workspace),
                "model_input": "unsafe",
                "model_invocation_id": "unsafe-model",
                "workflow_stage_run_id": "unsafe-stage",
            },
        )
        DesktopControlService(root).task_store.create(task)
        with pytest.raises(ConversationBackendUnavailable, match="unsafe"):
            DesktopConversationWorkflowRunner(
                root, backend=UnsafeProposalBackend()
            ).run(
                ContextPackage(
                    task_id=task.task_id,
                    stage_id="desktop_conversation_agent",
                    role="actor",
                    runner="desktop_conversation_workflow",
                )
            )
        assert not (root / "escape.txt").exists()


def test_completed_conversation_runner_persists_terminal_lifecycle_state():
    class CompleteBackend:
        name = "codex"

        def execute(self, **_kwargs):
            return {
                "text": "completed",
                "metadata": {
                    "backend_selected": "codex",
                    "backend_used": "codex",
                    "sdk_call_attempted": True,
                    "sdk_call_succeeded": True,
                    "fallback_used": False,
                    "fake_backend_used": False,
                },
                "workspace_changes": [],
            }

    with workspace_temp_dir() as root:
        conversations = ConversationCommandService(root, backend=CompleteBackend())
        accepted = conversations.create_conversation(
            conversation_id="completed-conversation",
            message="Reply with completed.",
            idempotency_key="completed-conversation-turn",
        )
        result = DesktopConversationWorkflowRunner(
            root, backend=CompleteBackend()
        ).run(
            ContextPackage(
                task_id=accepted["task_id"],
                stage_id="desktop_conversation_agent",
                role="actor",
                runner="desktop_conversation_workflow",
            )
        )

        completed = conversations.task_store.load(accepted["task_id"])
        assert completed.metadata["desktop_lifecycle_state"] == "completed"
        assert result.metadata["desktop_lifecycle_state"] == "completed"


def test_terminal_requests_are_serialized_without_lost_approvals():
    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        _init_git_workspace(workspace)
        service = DesktopControlService(root)
        service.create_project(
            {"project_id": "demo", "name": "Demo", "root": str(workspace)}
        )
        terminal = service.create_terminal({"project_id": "demo"})["session"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(
                pool.map(
                    lambda index: DesktopControlService(root).request_terminal_command(
                        terminal["terminal_id"],
                        {"command": f"{sys.executable} -c print({index})"},
                    ),
                    range(4),
                )
            )

        assert len({item["approval"]["approval_id"] for item in results}) == 4
        assert len(service.approvals()["approvals"]) == 4
        assert len(service.terminals()["sessions"][0]["commands"]) == 4


def test_conversation_controls_are_persistent_and_soft_delete_preserves_transcript():
    with workspace_temp_dir() as root:
        conversations = ConversationCommandService(root)
        conversations.create_conversation(
            conversation_id="conversation-control",
            message="",
        )
        service = DesktopControlService(root)

        renamed = service.update_conversation(
            "conversation-control", "rename", {"title": "Persistent title"}
        )
        assert renamed["conversation"]["title"] == "Persistent title"
        assert service.update_conversation(
            "conversation-control", "pin", {}
        )["conversation"]["pinned"]
        assert service.update_conversation(
            "conversation-control", "archive", {}
        )["conversation"]["archived"]
        assert not service.update_conversation(
            "conversation-control", "restore", {}
        )["conversation"]["archived"]
        conversations.create_conversation(
            conversation_id="conversation-control",
            message="",
        )
        persisted = conversations.read_detail("conversation-control")
        assert persisted["title"] == "Persistent title"
        assert persisted["pinned"] is True

        with pytest.raises(DesktopControlError) as exc_info:
            service.update_conversation("conversation-control", "delete", {})
        assert exc_info.value.code == "CONFIRMATION_REQUIRED"
        deleted = service.update_conversation(
            "conversation-control", "delete", {"confirmed": True}
        )
        assert deleted["conversation"]["deleted"] is True
        assert conversations.read_detail("conversation-control")["conversation_id"] == (
            "conversation-control"
        )


def test_conversation_reads_use_registry_paging_and_bounded_transcript_windows():
    with workspace_temp_dir() as root:
        conversation_id = "conversation-paged"
        transcript_dir = (
            root / "chat_sessions" / "conversations" / conversation_id
        )
        transcript_dir.mkdir(parents=True)
        transcript_dir.joinpath("transcript.jsonl").write_text(
            "\n".join(
                json.dumps(
                    {
                        "conversation_id": conversation_id,
                        "role": "user" if sequence % 2 else "assistant",
                        "message": f"message-{sequence}",
                        "sequence": sequence,
                        "turn_id": f"turn-{sequence}",
                    }
                )
                for sequence in range(1, 1001)
            )
            + "\n",
            encoding="utf-8",
        )
        registry_dir = root / "chat_sessions"
        registry_dir.mkdir(exist_ok=True)
        registry_dir.joinpath("conversation_registry.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "conversations": [
                        {
                            "conversation_id": conversation_id,
                            "title": "Paged conversation",
                            "transcript_turn_count": 1000,
                            "task_ids": [],
                            "updated_at": "2026-07-24T00:00:00Z",
                        },
                        {
                            "conversation_id": "conversation-second",
                            "title": "Second conversation",
                            "transcript_turn_count": 0,
                            "task_ids": [],
                            "updated_at": "2026-07-23T00:00:00Z",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        service = ConversationCommandService(root)
        listing = service.read_conversations(limit=1, cursor=0)
        detail = service.read_detail(
            conversation_id,
            message_limit=100,
            before_sequence=901,
            task_limit=20,
        )
        newer = service.read_detail(
            conversation_id,
            message_limit=100,
            after_sequence=900,
            task_limit=20,
        )

        assert listing["count"] == 2
        assert listing["next_cursor"] == 1
        assert listing["conversations"][0]["turn_count"] == 1000
        assert len(detail["messages"]) == 100
        assert detail["messages"][0]["sequence"] == 801
        assert detail["messages"][-1]["sequence"] == 900
        assert detail["message_window"] == {
            "total": 1000,
            "limit": 100,
            "first_sequence": 801,
            "last_sequence": 900,
            "has_more_before": True,
            "before_cursor": 801,
            "has_more_after": True,
            "after_cursor": 900,
        }
        assert [item["sequence"] for item in newer["messages"]] == list(
            range(901, 1001)
        )
        assert newer["message_window"]["has_more_after"] is False


def test_conversation_uses_bound_project_workspace_and_saved_codex_settings():
    with workspace_temp_dir() as root:
        workspace = root / "bound-workspace"
        _init_git_workspace(workspace)
        controls = DesktopControlService(root)
        controls.create_project(
            {"project_id": "bound", "name": "Bound", "root": str(workspace)}
        )
        controls.update_settings(
            {
                "default_project": "bound",
                "model": "gpt-5.3-codex-spark",
                "reasoning_effort": "medium",
            }
        )

        conversations = ConversationCommandService(root)
        assert conversations.backend.model == "gpt-5.3-codex-spark"
        assert conversations.backend.reasoning_effort == "medium"
        conversations.create_conversation(
            conversation_id="conversation-project",
            message="",
        )
        controls.update_conversation(
            "conversation-project",
            "bind_project",
            {"project_id": "bound"},
        )
        task = conversations._create_or_resume_task_for_turn(
            "conversation-project",
            "Inspect the bound project",
            [],
        )
        assert task.metadata["project_id"] == "bound"
        assert task.metadata["workspace_root"] == str(workspace.resolve())
        (workspace / "changed.txt").write_text("workspace evidence", encoding="utf-8")
        files = controls.task_files(task.task_id)
        assert files["workspace_root"] == str(workspace.resolve())
        assert files["files"][0]["relative_path"] == "changed.txt"
        assert files["files"][0]["content"] == "workspace evidence"
        controls.artifact_store.write_artifact(
            Artifact(
                task_id=task.task_id,
                artifact_id="searchable-artifact",
                stage_id="desktop_test",
                name="Searchable artifact",
                kind="analysis",
                schema="analysis_artifact",
                content={"summary": "unique artifact evidence"},
            )
        )
        search_results = controls.search("unique artifact")
        assert search_results["results"][0]["kind"] == "artifact"
        assert search_results["results"][0]["task_id"] == task.task_id
        model_input = conversations._model_input(
            "conversation-project",
            task.task_id,
            "Inspect the bound project",
        )
        assert "project_profile: bound" in model_input
        assert str(workspace.resolve()) in model_input


def test_conversation_attachment_is_bounded_persisted_and_added_to_model_context():
    with workspace_temp_dir() as root:
        conversations = ConversationCommandService(root)
        detail = conversations.create_conversation(
            conversation_id="conversation-attachment",
            message="Review this note",
            idempotency_key="attachment-turn",
            attachments=[
                {
                    "name": "../note.txt",
                    "media_type": "text/plain",
                    "data_base64": base64.b64encode(
                        b"attachment evidence"
                    ).decode("ascii"),
                }
            ],
        )
        task = conversations.task_store.load(detail["task_id"])
        attachment = task.metadata["attachments"][0]
        assert attachment["name"] == "note.txt"
        assert attachment["sha256"]
        assert root.resolve() in Path(attachment["path"]).parents
        assert "attachment evidence" in task.metadata["model_input"]
        assert detail["messages"][-1]["metadata"]["attachments"][0]["name"] == "note.txt"

        before = {item.task_id for item in conversations.task_store.list()}
        with pytest.raises(ValueError, match="at most 4 attachments"):
            conversations.create_conversation(
                conversation_id="conversation-too-many",
                message="invalid",
                attachments=[
                    {
                        "name": f"{index}.txt",
                        "data_base64": base64.b64encode(b"x").decode("ascii"),
                    }
                    for index in range(5)
                ],
            )
        assert {item.task_id for item in conversations.task_store.list()} == before


def test_task_controls_transition_queue_and_create_retry():
    with workspace_temp_dir() as root:
        service = DesktopControlService(root)
        task = TaskSession(
            task_id="desktop-control-task",
            current_stage="desktop_conversation_agent",
            status=TaskStatus.PENDING,
            metadata={"title": "Control task", "conversation_id": "conversation-a"},
        )
        service.task_store.create(task)
        service.queue.enqueue(
            task,
            dedupe_key="desktop-control-task",
            project_key="conversation-a",
            integration_serial=True,
        )

        paused = service.task_action(task.task_id, "pause", {})
        assert paused["task"]["status"] == TaskStatus.NEEDS_HUMAN.value
        assert _queue_status(service, task.task_id) == QUEUE_STATUS_WAITING
        assert (service.control_root / f"{task.task_id}.json").exists()

        resumed = service.task_action(task.task_id, "resume", {})
        assert resumed["task"]["status"] == TaskStatus.PENDING.value
        assert _queue_status(service, task.task_id) == QUEUE_STATUS_QUEUED
        assert not (service.control_root / f"{task.task_id}.json").exists()

        stopped = service.task_action(task.task_id, "stop", {})
        assert stopped["task"]["metadata"]["desktop_lifecycle_state"] == "stopped"
        assert _queue_status(service, task.task_id) == QUEUE_STATUS_FAILED
        failed_task = service.task_store.load(task.task_id)
        failed_task.current_stage = "desktop_workspace_approval"
        failed_task.metadata.update(
            {
                "scheduler_error": "old failure",
                "workspace_change_approval_id": "old-approval",
                "workspace_change_proposal_artifact_id": "old-proposal",
                "approval_required": True,
                "backend_used": "old-backend",
                "worker_pid": 12345,
            }
        )
        service.task_store.save(failed_task)

        retry = service.task_action(task.task_id, "retry", {})
        assert retry["retry_task_id"].startswith(f"{task.task_id}-retry-")
        assert service.task_store.exists(retry["retry_task_id"])
        assert _queue_status(service, retry["retry_task_id"]) == QUEUE_STATUS_QUEUED
        assert retry["task"]["current_stage"] == "desktop_conversation_agent"
        assert "scheduler_error" not in retry["task"]["metadata"]
        assert "workspace_change_approval_id" not in retry["task"]["metadata"]
        assert "backend_used" not in retry["task"]["metadata"]
        assert "worker_pid" not in retry["task"]["metadata"]
        assert retry["task"]["metadata"]["model_invocation_id"].startswith(
            retry["retry_task_id"]
        )
        retry_queue_record = next(
            record
            for record in service.queue.list_records()
            if record.task_id == retry["retry_task_id"]
        )
        assert retry_queue_record.metadata["conversation_id"] == "conversation-a"
        with pytest.raises(DesktopControlError) as exc_info:
            service.task_action(retry["retry_task_id"], "retry", {})
        assert exc_info.value.code == "TASK_ACTION_NOT_ALLOWED"


def test_stop_terminates_only_codex_child_and_never_scheduler_server(monkeypatch):
    with workspace_temp_dir() as root:
        service = DesktopControlService(root)
        task = TaskSession(
            task_id="desktop-running-task",
            current_stage="desktop_conversation_agent",
            status=TaskStatus.RUNNING,
            metadata={"title": "Running task", "conversation_id": "conversation-a"},
        )
        service.task_store.create(task)
        service.queue.enqueue(
            task,
            dedupe_key=task.task_id,
            project_key="conversation-a",
            integration_serial=True,
        )
        registry = WorkerProcessRegistry(root)
        registry.register_running(
            task_id=task.task_id,
            worker_id="desktop-server",
            worker_instance_id="desktop-server",
            attempt_id="scheduler-attempt",
            pid=12340,
            server_instance_id="desktop-server",
            lease_generation=1,
            queue_generation=1,
            argv=["agent-workflow-app-server.exe", "desktop-app-server"],
            executable="agent-workflow-app-server.exe",
            process_role="scheduler_worker",
        )
        registry.register_running(
            task_id=task.task_id,
            worker_id="codex-worker",
            worker_instance_id="codex-worker",
            attempt_id="codex-attempt",
            pid=12341,
            server_instance_id="desktop-server",
            lease_generation=1,
            queue_generation=1,
            argv=[
                "agent-workflow-app-server.exe",
                "--internal-codex-worker",
                "--request",
                "request.json",
            ],
            executable="agent-workflow-app-server.exe",
            process_role="codex_worker",
        )
        commands: list[list[str]] = []
        killed: list[tuple[int, int]] = []

        def fake_run(command, **_kwargs):
            assert (
                service.control_root / f"{task.task_id}.json"
            ).exists()
            commands.append(command)
            return SimpleNamespace(returncode=0)

        def fake_kill(pid, signal):
            killed.append((pid, signal))

        monkeypatch.setattr(
            "agent_workflow_sdk.desktop.control_service.subprocess.run",
            fake_run,
        )
        monkeypatch.setattr(
            "agent_workflow_sdk.desktop.control_service.os.kill",
            fake_kill,
        )

        result = service.task_action(task.task_id, "stop", {})

        if sys.platform == "win32":
            assert commands == [["taskkill", "/PID", "12341", "/T", "/F"]]
            assert killed == []
        else:
            assert commands == []
            assert killed == [(12341, 15)]
        assert result["task"]["metadata"]["terminated_worker_pids"] == [12341]
        records = {
            item["attempt_id"]: item
            for item in registry.read_payload()["records"]
        }
        assert records["scheduler-attempt"]["lifecycle_state"] == "running"
        assert records["codex-attempt"]["lifecycle_state"] == "terminated"


def test_desktop_control_http_routes_return_receipts_and_structured_errors():
    with workspace_temp_dir() as root:
        server = build_server(AppServerConfig(run_root=root, port=0))
        host, port = server.server_address
        base = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            lifecycle = _json_request(base + "/api/desktop/lifecycle")["payload"]
            assert lifecycle["app_version"] == "0.1.1"
            assert lifecycle["run_root"] == str(root.resolve())
            settings = _json_request(
                base + "/api/settings",
                method="POST",
                payload={"reasoning_effort": "low"},
            )
            assert settings["payload"]["settings"]["reasoning_effort"] == "low"
            assert _json_request(base + "/api/search?q=missing")["payload"]["count"] == 0
            created = _json_request(
                base + "/api/conversations",
                method="POST",
                payload={
                    "conversation_id": "http-conversation",
                    "message": "Review attachment",
                    "idempotency_key": "http-attachment",
                    "attachments": [
                        {
                            "name": "http.txt",
                            "media_type": "text/plain",
                            "data_base64": base64.b64encode(b"http evidence").decode(
                                "ascii"
                            ),
                        }
                    ],
                },
            )
            assert created["payload"]["messages"][-1]["metadata"]["attachments"][0][
                "name"
            ] == "http.txt"
            listing = _json_request(base + "/api/conversations?limit=1")
            assert listing["payload"]["count"] == 1
            assert len(listing["payload"]["conversations"]) == 1
            detail = _json_request(
                base + "/api/conversations/http-conversation?message_limit=1"
            )
            assert len(detail["payload"]["messages"]) == 1
            assert detail["payload"]["message_window"]["limit"] == 1
            regenerated = _json_request(
                base + "/api/conversations/http-conversation/actions/regenerate",
                method="POST",
                payload={"idempotency_key": "http-regenerate"},
            )
            assert regenerated["payload"]["task_id"] != created["payload"]["task_id"]

            with pytest.raises(error.HTTPError) as exc_info:
                _json_request(
                    base + "/api/settings",
                    method="POST",
                    payload={"reasoning_effort": "invalid"},
                )
            assert exc_info.value.code == 400
            failure = json.loads(exc_info.value.read().decode("utf-8"))
            assert failure["error"]["code"] == "INVALID_SETTINGS"
            with pytest.raises(error.HTTPError) as attachment_error:
                _json_request(
                    base + "/api/conversations",
                    method="POST",
                    payload={
                        "conversation_id": "invalid-attachment",
                        "message": "invalid",
                        "attachments": [
                            {"name": "bad.txt", "data_base64": "not-base64!"}
                        ],
                    },
                )
            assert attachment_error.value.code == 400
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_task_http_contract_preserves_utf8_summary_and_hides_internal_stage_code():
    with workspace_temp_dir() as root:
        task = TaskSession(
            task_id="utf8-task",
            current_stage="desktop_conversation_agent",
            status=TaskStatus.COMPLETED,
            metadata={
                "title": "中文标题 / English 42!",
                "model_input": "请分析 README，并给出结果。",
                "project_id": "demo-project",
                "project_name": "演示项目",
                "assistant_message": "已完成只读分析，结果已交付。",
            },
        )
        DesktopControlService(root).task_store.create(task)
        server = build_server(AppServerConfig(run_root=root, port=0))
        host, port = server.server_address
        base = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            listed = _json_request(base + "/api/tasks")["payload"]["tasks"][0]
            assert listed["title"] == "中文标题 / English 42!"
            assert listed["summary"] == "请分析 README，并给出结果。"
            assert listed["project_name"] == "演示项目"
            assert listed["result_summary"] == "已完成只读分析，结果已交付。"
            assert listed["current_stage"] == "正在分析项目"
            assert "desktop_conversation_agent" not in listed["current_stage"]

            detail = _json_request(base + "/api/tasks/utf8-task")["payload"]
            assert detail["summary"]["title"] == "中文标题 / English 42!"
            assert detail["summary"]["result_summary"] == "已完成只读分析，结果已交付。"
            assert detail["task"]["current_stage"] == "desktop_conversation_agent"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
