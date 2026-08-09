from __future__ import annotations

import json
import subprocess
import threading
from urllib import request

import pytest

from agent_workflow_sdk.core.models import ContextPackage
from agent_workflow_sdk.desktop.app_server import AppServerConfig, build_server
from agent_workflow_sdk.desktop.control_service import DesktopControlService
from agent_workflow_sdk.desktop.conversation_service import (
    ConversationBackendUnavailable,
    ConversationCommandService,
    DesktopConversationWorkflowRunner,
)
from tests.helpers import workspace_temp_dir


def _init_git_workspace(path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(path)], capture_output=True, check=True, timeout=10)


def _json_request(url: str):
    with request.urlopen(url, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


class _AnswerBackend:
    name = "codex"

    def __init__(self, *, changes=None):
        self.changes = list(changes or [])

    def execute(self, **_kwargs):
        return {
            "text": "The readonly result is complete and consistent.",
            "metadata": {
                "backend_selected": "codex",
                "backend_used": "codex",
                "sdk_call_attempted": True,
                "sdk_call_succeeded": True,
                "fallback_used": False,
                "fake_backend_used": False,
            },
            "workspace_changes": list(self.changes),
        }


def _run_turn(root, backend, *, mode="readonly"):
    conversations = ConversationCommandService(root, backend=backend)
    accepted = conversations.append_user_message(
        conversation_id="r4-consistency",
        message="Inspect the current project and report the result.",
        idempotency_key=f"r4-{mode}",
        task_context={"mode": mode},
    )
    task_id = accepted["task_id"]
    result = DesktopConversationWorkflowRunner(root, backend=backend).run(
        ContextPackage(
            task_id=task_id,
            stage_id="desktop_conversation_agent",
            role="actor",
            runner="desktop_conversation_workflow",
        )
    )
    controls = DesktopControlService(root)
    for artifact in result.artifacts:
        controls.artifact_store.write_artifact(artifact)
    controls.queue.mark(task_id, "completed")
    return controls, task_id


def test_r4_result_summary_is_consistent_between_task_list_and_detail():
    with workspace_temp_dir() as root:
        controls, task_id = _run_turn(root, _AnswerBackend())
        server = build_server(AppServerConfig(run_root=root, port=0))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://{server.server_address[0]}:{server.server_address[1]}"
            listed = _json_request(base + "/api/tasks")["payload"]["tasks"][0]
            detail = _json_request(base + f"/api/tasks/{task_id}")["payload"]
            assert listed["result_summary"] == "The readonly result is complete and consistent."
            assert detail["summary"]["result_summary"] == listed["result_summary"]
            assert detail["task"]["metadata"]["result_summary"] == listed["result_summary"]
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_r4_readonly_backend_workspace_changes_fail_closed_without_approval_or_write():
    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        _init_git_workspace(workspace)
        controls = DesktopControlService(root)
        controls.create_project({"project_id": "qa", "name": "QA", "root": str(workspace)})
        backend = _AnswerBackend(
            changes=[
                {
                    "path": "blocked.txt",
                    "operation": "create_or_update",
                    "content": "must not be written\n",
                }
            ]
        )
        conversations = ConversationCommandService(root, backend=backend)
        conversations.create_conversation(conversation_id="r4-readonly", message="")
        controls.update_conversation("r4-readonly", "bind_project", {"project_id": "qa"})
        accepted = conversations.append_user_message(
            conversation_id="r4-readonly",
            message="Review this project without modifying files.",
            idempotency_key="r4-readonly-block",
            task_context={"mode": "readonly", "project_id": "qa"},
        )
        with pytest.raises(ConversationBackendUnavailable, match="cannot propose workspace changes"):
            DesktopConversationWorkflowRunner(root, backend=backend).run(
                ContextPackage(
                    task_id=accepted["task_id"],
                    stage_id="desktop_conversation_agent",
                    role="actor",
                    runner="desktop_conversation_workflow",
                )
            )
        assert controls.approvals()["count"] == 0
        assert not (workspace / "blocked.txt").exists()


def test_r4_modify_approval_explains_scope_before_write():
    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        _init_git_workspace(workspace)
        controls = DesktopControlService(root)
        controls.create_project({"project_id": "qa", "name": "QA", "root": str(workspace)})
        backend = _AnswerBackend(
            changes=[
                {
                    "path": "docs/change.md",
                    "operation": "create_or_update",
                    "content": "approved later\n",
                }
            ]
        )
        conversations = ConversationCommandService(root, backend=backend)
        conversations.create_conversation(conversation_id="r4-modify", message="")
        controls.update_conversation("r4-modify", "bind_project", {"project_id": "qa"})
        accepted = conversations.append_user_message(
            conversation_id="r4-modify",
            message="Update the documentation.",
            idempotency_key="r4-modify-proposal",
            task_context={"mode": "modify", "project_id": "qa"},
        )
        result = DesktopConversationWorkflowRunner(root, backend=backend).run(
            ContextPackage(
                task_id=accepted["task_id"],
                stage_id="desktop_conversation_agent",
                role="actor",
                runner="desktop_conversation_workflow",
            )
        )
        for artifact in result.artifacts:
            controls.artifact_store.write_artifact(artifact)
        approval = controls.approvals()["approvals"][0]
        assert approval["workspace_write"] is True
        assert approval["affected_paths"] == ["docs/change.md"]
        assert "approval is required" in approval["reason"]


def test_r4_allow_same_type_resolves_only_current_terminal_approval():
    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        _init_git_workspace(workspace)
        controls = DesktopControlService(root)
        controls.create_project({"project_id": "qa", "name": "QA", "root": str(workspace)})
        terminal = controls.create_terminal({"project_id": "qa"})["session"]
        pending = controls.request_terminal_command(
            terminal["terminal_id"],
            {"command": "python -c \"print(1)\"", "stream": False},
        )["approval"]

        resolved = controls.resolve_approval(
            pending["approval_id"], decision="allow_same_type"
        )

        approval = resolved["approval"]
        assert approval["state"] == "approved"
        assert approval["decision"] == "allow_same_type"
        assert approval["approval_scope"] == "current_task_same_type"
        command = resolved["result"]["session"]["commands"][-1]
        assert command["status"] == "completed"
