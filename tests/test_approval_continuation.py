from __future__ import annotations

import json
import sys

import pytest

from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.core.models import ContextPackage
from agent_workflow_sdk.desktop.conversation_service import (
    ConversationCommandService,
    DesktopConversationWorkflowRunner,
)
from agent_workflow_sdk.desktop.control_service import (
    DesktopControlError,
    DesktopControlService,
)
from agent_workflow_sdk.scheduler import (
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_QUEUED,
    QUEUE_STATUS_WAITING,
)
from tests.helpers import workspace_temp_dir


class ApprovalContinuationBackend:
    name = "codex"

    def __init__(self) -> None:
        self.roles: list[str] = []
        self.reviewer_prompts: list[str] = []

    def execute(self, *, prompt: str, metadata: dict, **_kwargs):
        role = str(metadata.get("agent_role") or "")
        self.roles.append(role)
        diagnostics = {
            "backend_selected": "codex",
            "backend_used": "codex",
            "sdk_call_attempted": True,
            "sdk_call_succeeded": True,
            "fallback_used": False,
            "fake_backend_used": False,
            "model": "gpt-5.3-codex-spark",
            "reasoning_effort": "low",
        }
        if role == "planner":
            return {"text": "Inspect the isolated workspace and prepare the bounded change.", "metadata": diagnostics, "workspace_changes": []}
        if role == "actor":
            return {
                "text": "Prepared one bounded workspace change.",
                "metadata": diagnostics,
                "workspace_changes": [
                    {
                        "path": "docs/approval-continuation.txt",
                        "operation": "create_or_update",
                        "content": "approved once\n",
                    }
                ],
            }
        if role == "reviewer":
            self.reviewer_prompts.append(prompt)
            if metadata.get("loop_phase") == "review_plan":
                return {
                    "text": json.dumps(
                        {
                            "verification_plan": [
                                {
                                    "criterion_id": "approval_change",
                                    "requirement_text": "The approved bounded change is valid.",
                                    "risk_or_boundary": "the controlled check must exit successfully",
                                    "verification_type": "COMMAND",
                                    "command_or_test": [sys.executable, "-c", "print('approval verification pass')"],
                                    "expected_behavior": "exit code 0",
                                }
                            ]
                        }
                    ),
                    "metadata": diagnostics,
                    "workspace_changes": [],
                }
            return {
                "text": json.dumps(
                    {
                        "verdict": "PASS",
                        "criteria_results": [
                            {"criterion_id": "actor_answer_present", "passed": True},
                            {"criterion_id": "requirement_traceability", "passed": True, "evidence": "bounded workspace and approval artifacts"},
                            {"criterion_id": "independent_review_passed", "passed": True, "evidence": "independent reviewer result"},
                            {"criterion_id": "independent_verification_evidence", "passed": True, "evidence": "controlled subprocess result"},
                        ],
                        "findings": [],
                    }
                ),
                "metadata": diagnostics,
                "workspace_changes": [],
            }
        raise AssertionError(f"unexpected role: {role}")


def _run_context(task_id: str) -> ContextPackage:
    return ContextPackage(
        task_id=task_id,
        stage_id="desktop_conversation_agent",
        role="actor",
        runner="desktop_conversation_workflow",
    )


def test_workspace_approval_continues_same_agent_loop_once():
    with workspace_temp_dir() as root:
        workspace = root / "workspace"
        workspace.mkdir()
        backend = ApprovalContinuationBackend()
        conversations = ConversationCommandService(root, backend=backend)
        conversations.create_conversation(conversation_id="approval-continuation", message="")
        accepted = conversations.append_user_message(
            conversation_id="approval-continuation",
            message="Prepare the bounded approval continuation fixture.",
            idempotency_key="approval-continuation-1",
            task_context={"mode": "modify"},
        )
        task_id = accepted["task_id"]
        task_store = DesktopControlService(root).task_store
        task = task_store.load(task_id)
        task.metadata.update(
            {
                "agent_loop_enabled": True,
                "task_mode": "modify",
                "workspace_root": str(workspace),
            }
        )
        task_store.save(task)

        first = DesktopConversationWorkflowRunner(root, backend=backend).run(_run_context(task_id))
        controls = DesktopControlService(root)
        for artifact in first.artifacts:
            controls.artifact_store.write_artifact(artifact)
        controls.queue.mark(task_id, QUEUE_STATUS_WAITING)

        waiting = controls.task_store.load(task_id)
        assert waiting.status is TaskStatus.NEEDS_HUMAN
        approvals = controls.approvals()["approvals"]
        assert len(approvals) == 1
        approval_id = approvals[0]["approval_id"]

        resolved = controls.resolve_approval(approval_id, decision="approve")
        assert resolved["result"]["workspace_write_performed"] is True
        resumed = controls.task_store.load(task_id)
        assert resumed.status is TaskStatus.PENDING
        assert resumed.current_stage == "desktop_conversation_agent"
        assert controls.queue.list_records()[0].status == QUEUE_STATUS_QUEUED
        assert (workspace / "docs" / "approval-continuation.txt").read_text(encoding="utf-8") == "approved once\n"

        second = DesktopConversationWorkflowRunner(root, backend=backend).run(_run_context(task_id))
        assert second.status.value == "success"
        for artifact in second.artifacts:
            controls.artifact_store.write_artifact(artifact)
        controls.queue.mark(task_id, QUEUE_STATUS_COMPLETED)

        completed = controls.task_store.load(task_id)
        assert completed.status is TaskStatus.COMPLETED
        assert backend.roles == ["planner", "actor", "reviewer", "reviewer"]
        assert len(backend.reviewer_prompts) == 2
        assert "workspace_write_approval" in backend.reviewer_prompts[0]
        assert "approval-continuation.txt" in backend.reviewer_prompts[0]
        assert len(controls.approvals()["approvals"]) == 1
        receipts = [
            artifact
            for artifact in controls.artifact_store.list_artifacts(task_id)
            if artifact.schema == "workspace_write_receipt"
        ]
        assert len(receipts) == 1
        with pytest.raises(DesktopControlError) as exc_info:
            controls.resolve_approval(approval_id, decision="approve")
        assert exc_info.value.code == "APPROVAL_ALREADY_RESOLVED"
