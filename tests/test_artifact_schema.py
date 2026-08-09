import pytest

from agent_workflow_sdk import (
    Artifact,
    ArtifactSchema,
    ArtifactSchemaRegistry,
    DEFAULT_ARTIFACT_SCHEMAS,
    FileArtifactStore,
    default_artifact_schema_registry,
)
from agent_workflow_sdk.validation.artifact_schema import ArtifactSchemaValidationError
from tests.helpers import workspace_temp_dir


def test_artifact_schema_serializes_round_trip():
    schema = ArtifactSchema(
        schema_name="implementation_result",
        version="1",
        required_content_fields=["status", "summary"],
        optional_content_fields=["files"],
        description="implementation output",
    )

    assert ArtifactSchema.from_dict(schema.to_dict()).to_dict() == schema.to_dict()


def test_artifact_schema_registry_registers_and_gets_schema():
    registry = ArtifactSchemaRegistry()
    schema = ArtifactSchema(schema_name="final_report", version="1")

    registry.register(schema)

    assert registry.get("final_report") is schema
    assert registry.get("final_report:1") is schema


def test_artifact_schema_registry_validates_required_fields():
    registry = ArtifactSchemaRegistry()
    registry.register(
        ArtifactSchema(
            schema_name="implementation_result",
            required_content_fields=["status", "summary"],
        )
    )
    artifact = Artifact(
        task_id="task-a",
        artifact_id="impl",
        stage_id="execute",
        name="implementation",
        kind="mock",
        schema="implementation_result",
        content={"status": "ok", "summary": "done"},
    )

    assert registry.validate_artifact(artifact) is artifact


def test_artifact_schema_registry_rejects_missing_required_fields():
    registry = ArtifactSchemaRegistry()
    registry.register(
        ArtifactSchema(
            schema_name="implementation_result",
            required_content_fields=["status", "summary"],
        )
    )
    artifact = Artifact(
        task_id="task-a",
        artifact_id="impl",
        stage_id="execute",
        name="implementation",
        kind="mock",
        schema="implementation_result",
        content={"status": "ok"},
    )

    with pytest.raises(ArtifactSchemaValidationError, match="summary"):
        registry.validate_artifact(artifact)


def test_artifact_schema_registry_rejects_content_schema_mismatch():
    artifact = Artifact(
        task_id="task-a",
        artifact_id="investigate-code_investigation",
        stage_id="investigate",
        name="code_investigation",
        kind="code_investigation",
        schema="code_investigation",
        content={
            "schema": "incomplete_report",
            "files": ["src/agent_workflow_sdk/runners/codex_readonly_runner.py"],
            "findings": ["Mismatch should be rejected."],
        },
    )

    with pytest.raises(ArtifactSchemaValidationError, match="does not match"):
        default_artifact_schema_registry().validate_artifact(artifact)


def test_default_artifact_schemas_include_core_types():
    assert {
        "requirement_intake",
        "requirement_snapshot",
        "acceptance_contract_seed",
        "memory_pack",
        "memory_candidate",
        "memory_review",
        "graph_memory",
        "skill_candidate_seed",
        "requirement_analysis",
        "investigation_plan",
        "code_investigation",
        "blocked_report",
        "incomplete_report",
        "real_run_confirmation",
        "change_plan",
        "sql_delivery_plan",
        "execution_plan",
        "delivery_plan_router",
        "delivery_plan",
        "analysis_delivery_plan",
        "approval_request",
        "approval_decision",
        "execution_gate",
        "safe_execution_run",
        "validation_report",
        "rollback_verification",
        "execution_failure_report",
        "recovery_plan",
        "task_lifecycle_report",
        "lifecycle_timeline",
        "reviewer_report",
        "final_conclusion",
        "approval_record",
        "human_approval_record",
        "safe_project_policy",
        "workspace_write_plan",
        "workspace_write_result",
        "local_validation_result",
        "flow_validation_result",
        "review_findings",
        "final_safe_conclusion",
        "rollback_plan",
        "resume_state",
        "implementation_result",
        "git_diff",
        "acceptance_review",
        "delivery_contract",
        "acceptance_result",
        "revision_request",
        "repair_request",
        "impact_review",
        "browser_test_result",
        "final_report",
    }.issubset(DEFAULT_ARTIFACT_SCHEMAS)
    assert default_artifact_schema_registry().get("final_report").schema_name == "final_report"
    browser_schema = default_artifact_schema_registry().get("browser_test_result")
    assert "summary" in browser_schema.optional_content_fields
    assert "console_errors" in browser_schema.optional_content_fields
    confirmation_schema = default_artifact_schema_registry().get("real_run_confirmation")
    assert "next_command" in confirmation_schema.required_content_fields
    assert "failure_closure" in confirmation_schema.optional_content_fields
    change_plan_schema = default_artifact_schema_registry().get("change_plan")
    assert "summary" in change_plan_schema.required_content_fields
    assert "validation_plan" in change_plan_schema.required_content_fields
    assert "context_memory" in change_plan_schema.optional_content_fields
    sql_delivery_schema = default_artifact_schema_registry().get("sql_delivery_plan")
    assert "precheck_sql" in sql_delivery_schema.required_content_fields
    assert "change_sql" in sql_delivery_schema.required_content_fields
    assert "rollback_sql" in sql_delivery_schema.required_content_fields
    execution_plan_schema = default_artifact_schema_registry().get("execution_plan")
    assert "target_files" in execution_plan_schema.required_content_fields
    assert "approval_required" in execution_plan_schema.required_content_fields
    assert "workspace_write_allowed" in execution_plan_schema.required_content_fields
    delivery_schema = default_artifact_schema_registry().get("delivery_plan")
    assert "delivery_type" in delivery_schema.required_content_fields
    assert "artifact_ref" in delivery_schema.required_content_fields
    router_schema = default_artifact_schema_registry().get("delivery_plan_router")
    assert "selected_delivery_type" in router_schema.required_content_fields
    analysis_schema = default_artifact_schema_registry().get("analysis_delivery_plan")
    assert "execution_required" in analysis_schema.required_content_fields
    approval_request_schema = default_artifact_schema_registry().get("approval_request")
    assert "delivery_plan_ref" in approval_request_schema.required_content_fields
    assert "approved" in approval_request_schema.required_content_fields
    assert "workspace_write_allowed" in approval_request_schema.required_content_fields
    approval_decision_schema = default_artifact_schema_registry().get("approval_decision")
    assert "approval_request_ref" in approval_decision_schema.required_content_fields
    assert "decision_status" in approval_decision_schema.required_content_fields
    assert "execution_allowed" in approval_decision_schema.required_content_fields
    execution_gate_schema = default_artifact_schema_registry().get("execution_gate")
    assert "gate_status" in execution_gate_schema.required_content_fields
    assert "execution_allowed" in execution_gate_schema.required_content_fields
    assert "workspace_write_allowed" in execution_gate_schema.required_content_fields
    safe_execution_schema = default_artifact_schema_registry().get("safe_execution_run")
    assert "simulation_only" in safe_execution_schema.required_content_fields
    assert "workspace_write_performed" in safe_execution_schema.required_content_fields
    validation_report_schema = default_artifact_schema_registry().get("validation_report")
    assert "execution_run_ref" in validation_report_schema.required_content_fields
    rollback_schema = default_artifact_schema_registry().get("rollback_verification")
    assert "diff_after_rollback" in rollback_schema.required_content_fields
    failure_schema = default_artifact_schema_registry().get("execution_failure_report")
    assert "failure_type" in failure_schema.required_content_fields
    recovery_schema = default_artifact_schema_registry().get("recovery_plan")
    assert "retry_policy" in recovery_schema.required_content_fields
    task_report_schema = default_artifact_schema_registry().get("task_lifecycle_report")
    assert "lifecycle_status" in task_report_schema.required_content_fields
    timeline_schema = default_artifact_schema_registry().get("lifecycle_timeline")
    assert "events" in timeline_schema.required_content_fields
    assert "stage_history" in timeline_schema.optional_content_fields
    reviewer_report_schema = default_artifact_schema_registry().get("reviewer_report")
    assert "verdict" in reviewer_report_schema.required_content_fields
    final_conclusion_schema = default_artifact_schema_registry().get("final_conclusion")
    assert "final_status" in final_conclusion_schema.required_content_fields
    intake_schema = default_artifact_schema_registry().get("requirement_intake")
    assert "default_safety_boundaries" in intake_schema.required_content_fields
    contract_seed_schema = default_artifact_schema_registry().get(
        "acceptance_contract_seed"
    )
    assert "frozen_ready" in contract_seed_schema.required_content_fields
    memory_pack_schema = default_artifact_schema_registry().get("memory_pack")
    assert "token_budget" in memory_pack_schema.required_content_fields


def test_blocked_report_schema_validates_failure_closure_fields():
    artifact = Artifact(
        task_id="task-a",
        artifact_id="investigate-blocked_report",
        stage_id="investigate",
        name="blocked_report",
        kind="blocked_report",
        schema="blocked_report",
        content={
            "blocked_at": "investigate",
            "reason": "Codex state runtime could not initialize.",
            "missing_artifacts": ["code_investigation"],
            "next_action": "Check Codex state/sandbox configuration.",
            "retryable": False,
        },
    )

    assert default_artifact_schema_registry().validate_artifact(artifact) is artifact


def test_file_artifact_store_uses_optional_schema_registry():
    with workspace_temp_dir() as temp_dir:
        registry = ArtifactSchemaRegistry()
        registry.register(
            ArtifactSchema(
                schema_name="final_report",
                required_content_fields=["summary", "status"],
            )
        )
        store = FileArtifactStore(temp_dir, schema_registry=registry)
        artifact = Artifact(
            task_id="task-a",
            artifact_id="report",
            stage_id="done",
            name="final_report",
            kind="markdown",
            schema="final_report",
            content={"summary": "done", "status": "completed"},
        )

        store.write_artifact(artifact)

        assert store.read_artifact("task-a", "report").schema == "final_report"


def test_file_artifact_store_without_schema_registry_keeps_old_behavior():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        artifact = Artifact(
            task_id="task-a",
            artifact_id="legacy",
            stage_id="plan",
            name="legacy",
            kind="json",
            content={},
        )

        store.write_artifact(artifact)

        assert store.read_artifact("task-a", "legacy").schema is None
