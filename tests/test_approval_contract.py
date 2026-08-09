from agent_workflow_sdk import Artifact
from agent_workflow_sdk.approval_contract import generate_approval_request


def _delivery_plan(delivery_type: str, artifact_ref: str = "target-artifact") -> Artifact:
    return Artifact(
        task_id="approval-source",
        artifact_id="delivery_router-delivery_plan",
        stage_id="delivery_router",
        name="delivery_plan",
        kind="delivery_plan",
        schema="delivery_plan",
        content={
            "task_id": "approval-source",
            "task_type": "CODE_CHANGE" if delivery_type == "execution_plan" else "SQL_DATA_FIX",
            "delivery_type": delivery_type,
            "artifact_ref": artifact_ref,
            "router_ref": "delivery_router-delivery_plan_router",
            "approval_required": delivery_type != "analysis_delivery_plan",
            "workspace_write_allowed": False,
            "workspace_write_performed": False,
            "next_stage": "HumanApproval" if delivery_type != "analysis_delivery_plan" else "done",
        },
    )


def _execution_plan(target_files=None, write_scope=None) -> Artifact:
    return Artifact(
        task_id="approval-source",
        artifact_id="target-artifact",
        stage_id="delivery_router",
        name="execution_plan",
        kind="execution_plan",
        schema="execution_plan",
        content={
            "task_id": "approval-source",
            "change_plan_ref": "plan_changes-change_plan",
            "target_files": target_files or ["src/main/java/UserService.java"],
            "write_scope": write_scope or ["src/main/java/**"],
            "forbidden_paths": ["../**"],
            "test_plan": ["Run UserServiceTest"],
            "rollback_plan": ["revert patch"],
            "risk_notes": ["Validation behavior may change."],
            "approval_required": True,
            "workspace_write_allowed": False,
        },
    )


def _sql_delivery_plan() -> Artifact:
    return Artifact(
        task_id="approval-source",
        artifact_id="target-artifact",
        stage_id="delivery_router",
        name="sql_delivery_plan",
        kind="sql_delivery_plan",
        schema="sql_delivery_plan",
        content={
            "task_id": "approval-source",
            "requirement_ref": "requirement_snapshot",
            "sql_type": "configuration_data_fix",
            "target_tables": ["ref_config"],
            "precheck_sql": "SELECT 1;",
            "change_sql": "UPDATE ref_config SET value='x';",
            "verify_sql": "SELECT 1;",
            "rollback_sql": "ROLLBACK;",
            "risk_notes": ["DBA approval required."],
            "execution_required_approval": True,
            "workspace_write_performed": False,
        },
    )


def test_approval_request_from_execution_plan_waits_for_approval():
    result = generate_approval_request(
        task_id="approval-code",
        stage_id="approval_request",
        delivery_plan=_delivery_plan("execution_plan"),
        source_delivery_artifact=_execution_plan(),
    )

    assert result.artifact is not None
    content = result.artifact.content
    assert result.artifact.schema == "approval_request"
    assert content["target_files"] == ["src/main/java/UserService.java"]
    assert content["allowed_write_scope"] == ["src/main/java/**"]
    assert content["approval_required"] is True
    assert content["approved"] is False
    assert content["approval_status"] == "WAITING_APPROVAL"
    assert content["workspace_write_allowed"] is False


def test_approval_request_from_sql_delivery_plan_waits_for_approval():
    result = generate_approval_request(
        task_id="approval-sql",
        stage_id="approval_request",
        delivery_plan=_delivery_plan("sql_delivery_plan"),
        source_delivery_artifact=_sql_delivery_plan(),
    )

    content = result.artifact.content
    assert content["target_tables"] == ["ref_config"]
    assert content["requested_operations"] == ["review_sql", "dba_execute_after_separate_approval"]
    assert content["approved"] is False
    assert content["workspace_write_allowed"] is False


def test_approval_request_blocks_analysis_delivery():
    result = generate_approval_request(
        task_id="approval-analysis",
        stage_id="approval_request",
        delivery_plan=_delivery_plan("analysis_delivery_plan"),
        source_delivery_artifact=Artifact(
            task_id="approval-source",
            artifact_id="target-artifact",
            stage_id="delivery_router",
            name="analysis_delivery_plan",
            kind="analysis_delivery_plan",
            schema="analysis_delivery_plan",
            content={"execution_required": False},
        ),
    )

    assert result.artifact is None
    assert "does not require write approval" in result.blocked_reason


def test_approval_request_blocks_forbidden_scope():
    result = generate_approval_request(
        task_id="approval-invalid",
        stage_id="approval_request",
        delivery_plan=_delivery_plan("execution_plan"),
        source_delivery_artifact=_execution_plan(target_files=["/etc/passwd"]),
    )

    assert result.artifact is None
    assert "forbidden scope" in result.blocked_reason


def test_approval_request_blocks_missing_source_artifact():
    result = generate_approval_request(
        task_id="approval-missing",
        stage_id="approval_request",
        delivery_plan=_delivery_plan("execution_plan"),
        source_delivery_artifact=None,
    )

    assert result.artifact is None
    assert "source delivery artifact is required" in result.blocked_reason
