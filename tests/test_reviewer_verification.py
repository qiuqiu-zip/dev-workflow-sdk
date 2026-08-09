from __future__ import annotations

import json
import sys

from agent_workflow_sdk.core.enums import StageResultStatus
from agent_workflow_sdk.core.models import ContextPackage
from agent_workflow_sdk.desktop.agent_loop import AgentLoopOrchestrator
from agent_workflow_sdk.desktop.conversation_service import ConversationCommandService, DesktopConversationWorkflowRunner
from agent_workflow_sdk.desktop.reviewer_verification import (
    execute_reviewer_verification,
    verification_capability_manifest,
    verification_capability_manifest_hash,
    verification_gate,
)
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from tests.helpers import workspace_temp_dir


def _command(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_independent_verification_executes_current_round_and_binds_evidence():
    with workspace_temp_dir() as root:
        result = execute_reviewer_verification(
            task_id="verification-task",
            reviewer_invocation_id="reviewer-001",
            revision_round=1,
            attempt_id="attempt-001",
            workspace_root=root,
            verification_plan=[
                {
                    "criterion_id": "safe-cap",
                    "requirement_text": "The result stays within the requested cap.",
                    "risk_or_boundary": "boundary value",
                    "verification_type": "COMMAND",
                    "command_or_test": _command("assert 10 <= 10; print('pass')"),
                    "expected_behavior": "exit code 0",
                }
            ],
        )
        assert result["execution_status"] == "PASS"
        assert result["items"][0]["exit_code"] == 0
        assert verification_gate(result, task_id="verification-task", revision_round=1, attempt_id="attempt-001")["passed"] is True
        assert result["workspace_write_performed"] is False


def test_failed_or_stale_independent_evidence_cannot_pass():
    with workspace_temp_dir() as root:
        result = execute_reviewer_verification(
            task_id="verification-task",
            reviewer_invocation_id="reviewer-001",
            revision_round=2,
            attempt_id="attempt-002",
            workspace_root=root,
            verification_plan=[
                {
                    "criterion_id": "safe-cap",
                    "verification_type": "COMMAND",
                    "command_or_test": _command("raise SystemExit(3)"),
                    "expected_behavior": "exit code 0",
                }
            ],
        )
        assert result["execution_status"] == "FAIL"
        failed_gate = verification_gate(result, task_id="verification-task", revision_round=2, attempt_id="attempt-002")
        assert failed_gate["passed"] is False
        stale_gate = verification_gate(result, task_id="verification-task", revision_round=1, attempt_id="attempt-002")
        assert stale_gate["passed"] is False
        claimed_only = {
            **result,
            "execution_status": "PASS",
            "errors": [],
            "items": [{"verification_type": "COMMAND", "status": "PASS", "exit_code": None}],
        }
    assert verification_gate(claimed_only, task_id="verification-task", revision_round=2, attempt_id="attempt-002")["passed"] is False


def test_structured_read_file_uses_shared_capability_manifest():
    with workspace_temp_dir() as root:
        (root / "source.txt").write_text("bounded source evidence", encoding="utf-8")
        result = execute_reviewer_verification(
            task_id="capability-task",
            reviewer_invocation_id="reviewer-001",
            revision_round=1,
            attempt_id="attempt-001",
            workspace_root=root,
            verification_plan={
                "capability_manifest_hash": verification_capability_manifest_hash(),
                "verification_plan": [
                    {
                        "criterion_id": "source-read",
                        "verification_type": "READ_FILE",
                        "capability_id": "READ_FILE",
                        "arguments": {"path": "source.txt"},
                        "expected_behavior": "bounded source is readable",
                    }
                ],
            },
        )
        assert result["execution_status"] == "PASS"
        assert result["plan_validation_status"] == "VALID"
        assert result["items"][0]["capability_id"] == "READ_FILE"
        assert "bounded source evidence" in result["items"][0]["stdout"]
        assert verification_gate(result, task_id="capability-task", revision_round=1, attempt_id="attempt-001")["passed"] is True
        assert verification_capability_manifest()["global_constraints"]["arbitrary_shell_allowed"] is False


def test_unsupported_shell_plan_is_plan_invalid_with_actionable_capabilities():
    with workspace_temp_dir() as root:
        result = execute_reviewer_verification(
            task_id="capability-task",
            reviewer_invocation_id="reviewer-001",
            revision_round=1,
            attempt_id="attempt-001",
            workspace_root=root,
            verification_plan=[
                {
                    "criterion_id": "source-read",
                    "verification_type": "COMMAND",
                    "command_or_test": ["powershell.exe", "-Command", "Get-Content README.md"],
                }
            ],
        )
        assert result["execution_status"] == "PLAN_INVALID"
        assert result["failure_kind"] == "VERIFICATION_PLAN_INVALID"
        assert result["plan_errors"][0]["code"] == "UNSAFE_COMMAND"
        assert "READ_FILE" in result["plan_errors"][0]["allowed_capability_ids"]
        assert verification_gate(result, task_id="capability-task", revision_round=1, attempt_id="attempt-001")["passed"] is False


def test_capability_manifest_mismatch_is_rejected_before_execution():
    with workspace_temp_dir() as root:
        result = execute_reviewer_verification(
            task_id="capability-task",
            reviewer_invocation_id="reviewer-001",
            revision_round=1,
            attempt_id="attempt-001",
            workspace_root=root,
            verification_plan={
                "capability_manifest_hash": "stale-manifest",
                "verification_plan": [{"capability_id": "READ_FILE", "arguments": {"path": "missing.txt"}}],
            },
        )
        assert result["execution_status"] == "PLAN_INVALID"
        assert result["plan_errors"][0]["code"] == "CAPABILITY_MANIFEST_MISMATCH"
        assert result["items"] == []


class _IndependentVerificationBackend:
    name = "codex"

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.revision_prompt_seen = False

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
            return {"text": "plan", "metadata": base, "workspace_changes": []}
        if role == "actor":
            if metadata.get("revision_round") == 2:
                self.revision_prompt_seen = "fix the independent verification failure" in prompt
            return {"text": "fixed candidate" if round_number == 2 else "initial candidate", "metadata": base, "workspace_changes": []}
        if metadata.get("loop_phase") == "review_plan":
            code = "print('fixed')" if round_number == 2 else "raise SystemExit(3)"
            return {
                "text": json.dumps(
                    {
                        "verification_plan": [
                            {
                                "criterion_id": "cap-boundary",
                                "requirement_text": "The returned value must not exceed the cap.",
                                "risk_or_boundary": "exact cap boundary",
                                "verification_type": "COMMAND",
                                "command_or_test": _command(code),
                                "expected_behavior": "exit code 0",
                            }
                        ]
                    }
                ),
                "metadata": base,
                "workspace_changes": [],
            }
        payload = json.loads(prompt)
        verification = payload["independent_verification"]
        verdict = "PASS" if verification["execution_status"] == "PASS" else "REVISE"
        return {
            "text": json.dumps(
                {
                    "verdict": verdict,
                    "criteria_results": [
                        {"criterion_id": "actor_answer_present", "passed": True, "evidence": "actor result"},
                        {"criterion_id": "requirement_traceability", "passed": True, "evidence": "requirement mapped to cap-boundary"},
                        {"criterion_id": "independent_review_passed", "passed": True, "evidence": "current reviewer recheck"},
                        {"criterion_id": "independent_verification_evidence", "passed": verdict == "PASS", "evidence": "controlled result"},
                    ],
                    "findings": [] if verdict == "PASS" else [{"description": "independent verification failed"}],
                    "revision_instructions": [] if verdict == "PASS" else ["fix the independent verification failure"],
                    "missing_evidence": [],
                    "unresolved_blockers": [],
                    "confidence": 0.9,
                }
            ),
            "metadata": base,
            "workspace_changes": [],
        }


def test_independent_verification_failure_enters_revision_loop_then_passes():
    with workspace_temp_dir() as root:
        backend = _IndependentVerificationBackend()
        service = ConversationCommandService(root, backend=backend)
        accepted = service.create_conversation(conversation_id="independent-verification", message="Validate the bounded cap behavior.", idempotency_key="verification-1")
        task = service.task_store.load(accepted["task_id"])
        task.metadata.update({"agent_loop_enabled": True, "workspace_root": str(root)})
        service.task_store.save(task)
        result = DesktopConversationWorkflowRunner(root, backend=backend).run(
            ContextPackage(task_id=task.task_id, stage_id="desktop_conversation_agent", role="actor", runner="desktop_conversation_workflow")
        )
        assert result.status is StageResultStatus.SUCCESS
        assert service.read_detail("independent-verification")["messages"][-1]["message"] == "fixed candidate"
        assert backend.revision_prompt_seen is True
        assert [item["loop_phase"] for item in backend.calls] == [
            "plan", "act", "review_plan", "review_recheck",
            "plan", "act", "review_plan", "review_recheck",
        ]
        verification_artifacts = [
            artifact for artifact in FileArtifactStore(root).list_artifacts(task.task_id)
            if artifact.schema == "agent_independent_verification"
        ]
        assert [artifact.content["execution_status"] for artifact in verification_artifacts] == ["FAIL", "PASS"]
        assert all(artifact.content["verification_gate"]["passed"] is (artifact.content["execution_status"] == "PASS") for artifact in verification_artifacts)
