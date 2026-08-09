import pytest

from agent_workflow_sdk import (
    Artifact,
    BoundaryValidator,
    ContextPackage,
    RunnerRegistry,
    StageResult,
    StageResultStatus,
    TaskSession,
)
from agent_workflow_sdk.validation.boundary_validator import BoundaryValidationError


def test_boundary_validator_rejects_task_id_mismatch():
    context = ContextPackage(
        task_id="task-b",
        stage_id="plan",
        role="planner",
        runner="mock",
    )

    with pytest.raises(BoundaryValidationError, match="task_id"):
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="plan"),
            context,
            RunnerRegistry.with_defaults(),
        )


def test_boundary_validator_rejects_invalid_sandbox():
    context = ContextPackage(
        task_id="task-a",
        stage_id="plan",
        role="planner",
        runner="mock",
        sandbox="networked",
    )

    with pytest.raises(BoundaryValidationError, match="sandbox"):
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="plan"),
            context,
            RunnerRegistry.with_defaults(),
        )


def test_boundary_validator_accepts_mock_supported_role_and_sandbox():
    context = ContextPackage(
        task_id="task-a",
        stage_id="execute",
        role="executor",
        runner="mock",
        sandbox="workspace_write",
    )

    BoundaryValidator().validate_context(
        TaskSession(task_id="task-a", current_stage="execute"),
        context,
        RunnerRegistry.with_defaults(),
    )


def test_boundary_validator_rejects_runner_unsupported_role():
    context = ContextPackage(
        task_id="task-a",
        stage_id="plan",
        role="unknown_role",
        runner="mock",
    )

    with pytest.raises(BoundaryValidationError, match="role"):
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="plan"),
            context,
            RunnerRegistry.with_defaults(),
        )


def test_boundary_validator_rejects_runner_unsupported_sandbox():
    context = ContextPackage(
        task_id="task-a",
        stage_id="plan",
        role="planner",
        runner="mock",
        sandbox="full_access",
    )

    with pytest.raises(BoundaryValidationError, match="sandbox"):
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="plan"),
            context,
            RunnerRegistry.with_defaults(),
        )


def test_boundary_validator_rejects_unsupported_browser_requirement():
    context = ContextPackage(
        task_id="task-a",
        stage_id="browser",
        role="browser_tester",
        runner="mock",
        requires_browser=True,
    )

    with pytest.raises(BoundaryValidationError, match="browser"):
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="browser"),
            context,
            RunnerRegistry.with_defaults(),
        )


def test_boundary_validator_rejects_unsupported_external_api_requirement():
    context = ContextPackage(
        task_id="task-a",
        stage_id="execute",
        role="executor",
        runner="mock",
        requires_external_api=True,
    )

    with pytest.raises(BoundaryValidationError, match="external API"):
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="execute"),
            context,
            RunnerRegistry.with_defaults(),
        )


def test_boundary_validator_rejects_cross_task_output_artifact():
    context = ContextPackage(
        task_id="task-a",
        stage_id="plan",
        role="planner",
        runner="mock",
    )
    result = StageResult(
        task_id="task-a",
        stage_id="plan",
        status=StageResultStatus.SUCCESS,
        artifacts=[
            Artifact(
                task_id="task-b",
                artifact_id="plan",
                stage_id="plan",
                name="plan",
                kind="json",
                content={},
            )
        ],
    )

    with pytest.raises(BoundaryValidationError, match="output artifact"):
        BoundaryValidator().validate_stage_result(context, result)


def test_boundary_validator_rejects_undeclared_output_artifact():
    context = ContextPackage(
        task_id="task-a",
        stage_id="plan",
        role="planner",
        runner="mock",
        expected_outputs=["plan"],
    )
    result = StageResult(
        task_id="task-a",
        stage_id="plan",
        status=StageResultStatus.SUCCESS,
        artifacts=[
            Artifact(
                task_id="task-a",
                artifact_id="extra",
                stage_id="plan",
                name="extra",
                kind="json",
                content={},
            )
        ],
    )

    with pytest.raises(BoundaryValidationError, match="not declared"):
        BoundaryValidator().validate_stage_result(context, result)


def test_boundary_validator_accepts_declared_output_schema():
    context = ContextPackage(
        task_id="task-a",
        stage_id="review",
        role="reviewer",
        runner="mock",
        allowed_artifact_schemas=["acceptance_review"],
    )
    result = StageResult(
        task_id="task-a",
        stage_id="review",
        status=StageResultStatus.SUCCESS,
        artifacts=[
            Artifact(
                task_id="task-a",
                artifact_id="review",
                stage_id="review",
                name="review-output",
                kind="json",
                schema="acceptance_review",
                content={"status": "ok", "findings": []},
            )
        ],
    )

    BoundaryValidator().validate_stage_result(context, result)
