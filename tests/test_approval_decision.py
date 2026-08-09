from agent_workflow_sdk import Artifact
from agent_workflow_sdk.approval_decision import generate_approval_decision


def _approval_request() -> Artifact:
    return Artifact(
        task_id="approval-result",
        artifact_id="approval_request-approval_request",
        stage_id="approval_request",
        name="approval_request",
        kind="approval_request",
        schema="approval_request",
        content={
            "task_id": "approval-result",
            "delivery_plan_ref": "delivery_router-delivery_plan",
            "source_delivery_artifact_ref": "delivery_router-execution_plan",
            "task_type": "CODE_CHANGE",
            "delivery_type": "execution_plan",
            "target_files": ["src/main/java/UserService.java"],
            "target_tables": [],
            "requested_operations": ["modify_files"],
            "allowed_write_scope": ["src/main/java/**"],
            "forbidden_paths": ["RTMS/**", "/**", "../**"],
            "test_plan": ["Run UserServiceTest"],
            "rollback_plan": ["revert patch"],
            "risk_notes": ["Validation behavior may change."],
            "approval_required": True,
            "approved": False,
            "approval_status": "WAITING_APPROVAL",
            "workspace_write_allowed": False,
        },
    )


def test_approval_decision_approve_records_scope_without_execution():
    result = generate_approval_decision(
        task_id="decision-approved",
        stage_id="approval_decision",
        approval_request=_approval_request(),
        decision="APPROVED",
        approved_scope={
            "target_files": ["src/main/java/UserService.java"],
            "allowed_write_scope": ["src/main/java/**"],
            "requested_operations": ["modify_files"],
        },
    )

    assert result.artifact is not None
    content = result.artifact.content
    assert content["decision_status"] == "APPROVED"
    assert content["approved_scope"]["target_files"] == ["src/main/java/UserService.java"]
    assert content["approval_granted"] is True
    assert content["execution_gate_required"] is True
    assert content["workspace_write_permission_granted"] is False
    assert content["execution_allowed"] is False


def test_approval_decision_reject_records_reason_without_execution():
    result = generate_approval_decision(
        task_id="decision-rejected",
        stage_id="approval_decision",
        approval_request=_approval_request(),
        decision="REJECTED",
        rejected_reason="Scope is not acceptable.",
    )

    content = result.artifact.content
    assert content["decision_status"] == "REJECTED"
    assert content["rejected_reason"] == "Scope is not acceptable."
    assert content["workspace_write_permission_granted"] is False
    assert content["execution_allowed"] is False


def test_approval_decision_blocks_scope_expansion():
    result = generate_approval_decision(
        task_id="decision-blocked",
        stage_id="approval_decision",
        approval_request=_approval_request(),
        decision="APPROVED",
        approved_scope={"target_files": ["src/main/java/Other.java"]},
    )

    assert result.artifact is None
    assert "expands target_files" in result.blocked_reason


def test_approval_decision_blocks_forbidden_path():
    request = _approval_request()
    request.content["target_files"] = ["/etc/passwd"]
    result = generate_approval_decision(
        task_id="decision-blocked",
        stage_id="approval_decision",
        approval_request=request,
        decision="APPROVED",
    )

    assert result.artifact is None
    assert "forbidden path syntax" in result.blocked_reason


def test_approval_decision_blocks_missing_request():
    result = generate_approval_decision(
        task_id="decision-missing",
        stage_id="approval_decision",
        approval_request=None,
        decision="APPROVED",
    )

    assert result.artifact is None
    assert "approval_request is required" in result.blocked_reason
