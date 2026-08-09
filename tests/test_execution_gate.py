from agent_workflow_sdk import Artifact
from agent_workflow_sdk.execution_gate import generate_execution_gate


def _approval_decision(status="APPROVED", scope=None) -> Artifact:
    return Artifact(
        task_id="decision",
        artifact_id="approval_decision-approval_decision",
        stage_id="approval_decision",
        name="approval_decision",
        kind="approval_decision",
        schema="approval_decision",
        content={
            "task_id": "decision",
            "approval_request_ref": "approval_request-approval_request",
            "decision": status,
            "approved_scope": scope
            if scope is not None
            else {
                "target_files": ["src/main/java/UserService.java"],
                "allowed_write_scope": ["src/main/java/**"],
                "requested_operations": ["modify_files"],
            },
            "rejected_reason": "" if status == "APPROVED" else "rejected",
            "decided_by": "tester",
            "decided_at": "2026-07-11T00:00:00+00:00",
            "decision_status": status,
            "workspace_write_permission_granted": False,
            "execution_allowed": False,
        },
    )


def _approval_request() -> Artifact:
    return Artifact(
        task_id="approval",
        artifact_id="approval_request-approval_request",
        stage_id="approval_request",
        name="approval_request",
        kind="approval_request",
        schema="approval_request",
        content={
            "target_files": ["src/main/java/UserService.java"],
            "target_tables": [],
            "allowed_write_scope": ["src/main/java/**"],
        },
    )


def test_execution_gate_ready_for_approved_decision_without_execution():
    result = generate_execution_gate(
        task_id="gate",
        stage_id="execution_gate",
        approval_decision=_approval_decision(),
        approval_request=_approval_request(),
    )

    assert result.artifact is not None
    content = result.artifact.content
    assert content["gate_status"] == "READY_FOR_EXECUTION"
    assert content["validation_result"] == "passed"
    assert content["execution_allowed"] is False
    assert content["workspace_write_allowed"] is False
    assert content["approval_decision_ref"] == "approval_decision-approval_decision"


def test_execution_gate_blocks_rejected_decision():
    result = generate_execution_gate(
        task_id="gate",
        stage_id="execution_gate",
        approval_decision=_approval_decision("REJECTED"),
        approval_request=_approval_request(),
    )

    assert result.artifact is None
    assert "not APPROVED" in result.blocked_reason


def test_execution_gate_blocks_scope_mismatch():
    result = generate_execution_gate(
        task_id="gate",
        stage_id="execution_gate",
        approval_decision=_approval_decision(
            scope={"target_files": ["src/main/java/Other.java"]}
        ),
        approval_request=_approval_request(),
    )

    assert result.artifact is None
    assert "expands target_files" in result.blocked_reason


def test_execution_gate_blocks_production_table_scope():
    result = generate_execution_gate(
        task_id="gate",
        stage_id="execution_gate",
        approval_decision=_approval_decision(
            scope={"target_tables": ["production.ref_config"]}
        ),
        approval_request=None,
    )

    assert result.artifact is None
    assert "production SQL" in result.blocked_reason


def test_execution_gate_blocks_missing_decision():
    result = generate_execution_gate(
        task_id="gate",
        stage_id="execution_gate",
        approval_decision=None,
    )

    assert result.artifact is None
    assert "approval_decision is required" in result.blocked_reason
