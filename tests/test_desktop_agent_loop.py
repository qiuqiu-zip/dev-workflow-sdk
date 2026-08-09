from __future__ import annotations

import json
import sys

from agent_workflow_sdk.core.enums import StageResultStatus, TaskStatus
from agent_workflow_sdk.core.models import ContextPackage
from agent_workflow_sdk.desktop.conversation_service import ConversationCommandService, DesktopConversationWorkflowRunner
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore
from agent_workflow_sdk.memory.event_store import FileEventStore
from tests.helpers import workspace_temp_dir


class _RevisionThenPassBackend:
    name = "codex"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def execute(self, *, prompt: str, task_id: str, metadata: dict) -> dict:
        self.calls.append(dict(metadata))
        role = metadata.get("agent_role")
        round_number = int(metadata.get("revision_round") or 1)
        base = {
            "backend_selected": "codex",
            "backend_used": "codex",
            "sdk_call_attempted": True,
            "sdk_call_succeeded": True,
            "fallback_used": False,
            "fake_backend_used": False,
        }
        if role == "planner":
            return {"text": f"plan for round {round_number}", "metadata": base, "workspace_changes": []}
        if role == "actor":
            return {"text": f"candidate answer round {round_number}", "metadata": base, "workspace_changes": []}
        if metadata.get("loop_phase") == "review_plan":
            return {
                "text": json.dumps({"verification_plan": [_verification_plan_item()]}),
                "metadata": base,
                "workspace_changes": [],
            }
        verdict = "REVISE" if round_number == 1 else "PASS"
        return {
            "text": json.dumps(
                {
                    "verdict": verdict,
                    "findings": [] if verdict == "PASS" else [{"description": "add the missing verification detail"}],
                    "missing_evidence": [],
                    "revision_instructions": [] if verdict == "PASS" else ["include verification detail"],
                    "unresolved_blockers": [],
                    "criteria_results": [
                        {"criterion_id": "actor_answer_present", "passed": True, "evidence": "actor response"},
                        {"criterion_id": "requirement_traceability", "passed": True, "evidence": "bounded workspace review"},
                        {"criterion_id": "independent_review_passed", "passed": True, "evidence": "independent reviewer result"},
                        {"criterion_id": "independent_verification_evidence", "passed": True, "evidence": "controlled subprocess result"},
                    ],
                    "confidence": 0.99,
                }
            ),
            "metadata": base,
            "workspace_changes": [],
        }


def _verification_plan_item():
    return {
        "criterion_id": "bounded_behavior",
        "requirement_text": "The candidate behavior is executable and bounded.",
        "risk_or_boundary": "controlled command must complete successfully",
        "verification_type": "COMMAND",
        "command_or_test": [sys.executable, "-c", "print('independent verification pass')"],
        "expected_behavior": "exit code 0",
    }


def _run_loop(root, backend):
    service = ConversationCommandService(root, backend=backend)
    accepted = service.create_conversation(
        conversation_id="agent-loop-e2e",
        message="Reach the requested outcome and verify it.",
        idempotency_key="agent-loop-e2e-1",
    )
    task = service.task_store.load(accepted["task_id"])
    task.metadata["agent_loop_enabled"] = True
    service.task_store.save(task)
    result = DesktopConversationWorkflowRunner(root, backend=backend).run(
        ContextPackage(
            task_id=task.task_id,
            stage_id="desktop_conversation_agent",
            role="actor",
            runner="desktop_conversation_workflow",
        )
    )
    for artifact in result.artifacts:
        FileArtifactStore(root).write_artifact(artifact)
    return service, task.task_id, result


def test_agent_loop_revises_without_user_followup_and_gates_final_response():
    with workspace_temp_dir() as root:
        backend = _RevisionThenPassBackend()
        service, task_id, result = _run_loop(root, backend)

        assert result.status is StageResultStatus.SUCCESS
        task = service.task_store.load(task_id)
        assert task.status is TaskStatus.COMPLETED
        assert task.metadata["agent_loop_status"] == "passed"
        assert task.metadata["final_response_gate"] == "passed"
        assert task.metadata["revision_round"] == 2
        assert task.metadata["total_model_calls"] == 8
        roles = [call["agent_role"] for call in backend.calls]
        assert roles == ["planner", "actor", "reviewer", "reviewer", "planner", "actor", "reviewer", "reviewer"]
        assert backend.calls[2]["thread_config"] == {"new_thread": True}

        transcript = service.read_detail("agent-loop-e2e")["messages"]
        assert [item["role"] for item in transcript] == ["user", "assistant"]
        assert transcript[-1]["message"] == "candidate answer round 2"

        artifacts = FileArtifactStore(root).list_artifacts(task_id)
        schemas = {artifact.schema for artifact in artifacts}
        assert {"agent_goal_contract", "agent_plan", "agent_validation_result", "agent_review_result", "model_invocation", "desktop_conversation_result"} <= schemas
        reviews = [artifact for artifact in artifacts if artifact.schema == "agent_review_result"]
        assert {artifact.content["verdict"] for artifact in reviews} == {"REVISE", "PASS"}
        contract = next(artifact for artifact in artifacts if artifact.schema == "agent_goal_contract")
        assert contract.content["schema"] == "agent_goal_contract.v1"
        assert FileCheckpointStore(root).load(task_id).metadata["state_ref"]
        assert any(event.event_type == "agent_loop_review_recheck_started" for event in FileEventStore(root).list(task_id))


def test_reviewer_pass_without_requirement_traceability_is_blocked():
    """A structurally valid PASS cannot bypass semantic requirement review."""

    class FalsePassBackend(_RevisionThenPassBackend):
        def execute(self, *, prompt: str, task_id: str, metadata: dict) -> dict:
            result = super().execute(prompt=prompt, task_id=task_id, metadata=metadata)
            if metadata.get("agent_role") == "reviewer" and metadata.get("loop_phase") == "review_recheck":
                result["text"] = json.dumps(
                    {
                        "verdict": "PASS",
                        "criteria_results": [
                            {"criterion_id": "actor_answer_present", "passed": True},
                            {"criterion_id": "independent_review_passed", "passed": True},
                        ],
                        "findings": [],
                        "missing_evidence": [],
                        "revision_instructions": [],
                        "unresolved_blockers": [],
                        "confidence": 0.99,
                    }
                )
            return result

    with workspace_temp_dir() as root:
        backend = FalsePassBackend()
        service, task_id, result = _run_loop(root, backend)

        assert result.status is StageResultStatus.NEEDS_HUMAN
        assert service.task_store.load(task_id).status is TaskStatus.NEEDS_HUMAN
        assert [item["role"] for item in service.read_detail("agent-loop-e2e")["messages"]] == ["user"]
        review = [
            artifact
            for artifact in FileArtifactStore(root).list_artifacts(task_id)
            if artifact.schema == "agent_review_result"
        ][-1]
        assert review.content["verdict"] == "PASS"
        assert review.content["review_gate"]["passed"] is False
        assert "requirement_traceability" in review.content["review_gate"]["missing_criteria"]
        assert "independent_verification_evidence" in review.content["review_gate"]["missing_criteria"]


def test_agent_loop_malformed_reviewer_fails_closed_without_final_transcript():
    class MalformedReviewer(_RevisionThenPassBackend):
        def execute(self, *, prompt: str, task_id: str, metadata: dict) -> dict:
            result = super().execute(prompt=prompt, task_id=task_id, metadata=metadata)
            if metadata.get("agent_role") == "reviewer" and metadata.get("loop_phase") == "review_recheck":
                result["text"] = "looks good"
            return result

    with workspace_temp_dir() as root:
        backend = MalformedReviewer()
        service, task_id, result = _run_loop(root, backend)
        assert result.status is StageResultStatus.NEEDS_HUMAN
        task = service.task_store.load(task_id)
        assert task.status is TaskStatus.NEEDS_HUMAN
        assert task.metadata["final_response_gate"] == "blocked"
        transcript = service.read_detail("agent-loop-e2e")["messages"]
        assert [item["role"] for item in transcript] == ["user"]
        review = [artifact for artifact in FileArtifactStore(root).list_artifacts(task_id) if artifact.schema == "agent_review_result"][-1]
        assert review.content["verdict"] == "NEEDS_HUMAN"
        assert review.content["parse_failed"] is True


def test_goal_contract_followup_increments_version_and_supersedes_previous():
    with workspace_temp_dir() as root:
        backend = _RevisionThenPassBackend()
        service = ConversationCommandService(root, backend=backend)
        first = service.create_conversation(conversation_id="goal-version", message="Start the goal.", idempotency_key="goal-v1")
        task = service.task_store.load(first["task_id"])
        task.metadata["agent_loop_enabled"] = True
        service.task_store.save(task)
        DesktopConversationWorkflowRunner(root, backend=backend).run(ContextPackage(task_id=task.task_id, stage_id="desktop_conversation_agent", role="actor", runner="desktop_conversation_workflow"))
        second = service.append_user_message(conversation_id="goal-version", message="Update the goal with a stricter verification requirement.", idempotency_key="goal-v2")
        second_task = service.task_store.load(second["task_id"])
        # The real service marks the new turn as loop-enabled because its backend
        # is the configured Codex execution backend only; opt in for this test double.
        second_task.metadata["agent_loop_enabled"] = True
        service.task_store.save(second_task)
        DesktopConversationWorkflowRunner(root, backend=backend).run(ContextPackage(task_id=second_task.task_id, stage_id="desktop_conversation_agent", role="actor", runner="desktop_conversation_workflow"))
        contract = json.loads((root / second_task.task_id / "agent-loop" / "goal-contract.json").read_text(encoding="utf-8"))
        assert contract["version"] == 2
        assert contract["supersedes_goal_version"] == 1


def test_agent_loop_restart_resumes_persisted_round_without_repeating_actor():
    class CrashOnceBackend(_RevisionThenPassBackend):
        def __init__(self) -> None:
            super().__init__()
            self.crashed = False

        def execute(self, *, prompt: str, task_id: str, metadata: dict) -> dict:
            if metadata.get("agent_role") == "reviewer" and metadata.get("loop_phase") == "review_recheck" and int(metadata.get("revision_round") or 0) == 2 and not self.crashed:
                self.crashed = True
                raise KeyboardInterrupt("simulated process restart after actor persistence")
            return super().execute(prompt=prompt, task_id=task_id, metadata=metadata)

    with workspace_temp_dir() as root:
        backend = CrashOnceBackend()
        service = ConversationCommandService(root, backend=backend)
        accepted = service.create_conversation(conversation_id="agent-loop-restart", message="Complete the goal.", idempotency_key="restart-1")
        task = service.task_store.load(accepted["task_id"])
        task.metadata["agent_loop_enabled"] = True
        service.task_store.save(task)
        try:
            DesktopConversationWorkflowRunner(root, backend=backend).run(ContextPackage(task_id=task.task_id, stage_id="desktop_conversation_agent", role="actor", runner="desktop_conversation_workflow"))
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("the simulated restart must interrupt the first run")

        first_roles = [call["agent_role"] for call in backend.calls]
        assert first_roles == ["planner", "actor", "reviewer", "reviewer", "planner", "actor", "reviewer"]
        resumed = DesktopConversationWorkflowRunner(root, backend=backend).run(ContextPackage(task_id=task.task_id, stage_id="desktop_conversation_agent", role="actor", runner="desktop_conversation_workflow"))
        assert resumed.status is StageResultStatus.SUCCESS
        assert [call["agent_role"] for call in backend.calls] == ["planner", "actor", "reviewer", "reviewer", "planner", "actor", "reviewer", "reviewer"]
        assert service.task_store.load(task.task_id).metadata["final_response_gate"] == "passed"
