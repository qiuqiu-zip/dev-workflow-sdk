from agent_workflow_sdk import (
    Artifact,
    BoundaryValidator,
    ContextMemory,
    DeterministicPlannerRunner,
    RunnerRegistry,
    StageResultStatus,
    TaskSession,
    register_deterministic_planner_runner,
)
from agent_workflow_sdk.core.enums import FailureType
from agent_workflow_sdk.core.models import ContextPackage


def _context(**overrides):
    base = {
        "task_id": "task-a",
        "stage_id": "plan",
        "role": "planner",
        "runner": "deterministic_planner",
        "sandbox": "read_only",
        "expected_outputs": ["investigation_plan", "blocked_report"],
        "allowed_artifact_schemas": ["investigation_plan", "blocked_report"],
        "role_allowed_actions": ["inspect_context", "plan_steps"],
        "role_forbidden_actions": [
            "write_workspace",
            "use_browser",
            "call_external_api",
        ],
    }
    base.update(overrides)
    return ContextPackage(**base)


def _requirement():
    return Artifact(
        task_id="task-a",
        artifact_id="requirement_snapshot",
        stage_id="input",
        name="requirement_snapshot",
        kind="requirement_snapshot",
        schema="requirement_snapshot",
        content={"source": "test", "summary": "CMA卸货港取目的港"},
    )


def _targeted_requirement():
    artifact = _requirement()
    artifact.content.update(
        {
            "summary": "common-park release flow closure",
            "target_files": [
                "src/crawler_platform/flow_closure.py"
            ],
            "feature_keywords": ["plan_lock", "rollback"],
            "must_inspect_paths": [
                "examples/local_html_list.json"
            ],
        }
    )
    return artifact


def test_deterministic_planner_generates_investigation_plan():
    result = DeterministicPlannerRunner().run(
        _context(input_artifacts=[_requirement()])
    )

    assert result.status is StageResultStatus.SUCCESS
    artifact = result.artifacts[0]
    assert artifact.name == "investigation_plan"
    assert artifact.schema == "investigation_plan"
    assert artifact.content["steps"]
    assert artifact.content["requirement_artifact_id"] == "requirement_snapshot"


def test_deterministic_planner_includes_targeted_requirement_fields():
    result = DeterministicPlannerRunner().run(
        _context(input_artifacts=[_targeted_requirement()])
    )

    assert result.status is StageResultStatus.SUCCESS
    content = result.artifacts[0].content
    assert content["target_files"] == [
        "src/crawler_platform/flow_closure.py"
    ]
    assert content["must_inspect_paths"] == [
        "examples/local_html_list.json"
    ]
    assert content["feature_keywords"] == ["plan_lock", "rollback"]
    assert "feature-targeted" in content["steps"][0]["description"]


def test_deterministic_planner_includes_context_memory():
    memory = ContextMemory(
        requirement_summary="Investigate context propagation",
        target_files=["src/context.py"],
        must_inspect_paths=["src/context.py"],
        upstream_artifact_refs=[
            {
                "artifact_id": "requirement_snapshot",
                "stage_id": "input",
                "name": "requirement_snapshot",
                "kind": "requirement_snapshot",
                "schema": "requirement_snapshot",
            }
        ],
    )

    result = DeterministicPlannerRunner().run(
        _context(input_artifacts=[_requirement()], context_memory=memory)
    )

    content = result.artifacts[0].content
    assert content["context_memory"]["target_files"] == ["src/context.py"]
    assert content["context_memory"]["upstream_artifact_refs"][0]["artifact_id"] == (
        "requirement_snapshot"
    )


def test_deterministic_planner_missing_requirement_returns_blocked_report():
    result = DeterministicPlannerRunner().run(_context())

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.VALIDATION_ERROR
    artifact = result.artifacts[0]
    assert artifact.schema == "blocked_report"
    assert artifact.content["blocked_at"] == "plan"
    assert artifact.content["missing_artifacts"] == ["requirement_snapshot"]
    assert artifact.content["retryable"] is True


def test_boundary_validator_accepts_deterministic_planner():
    registry = register_deterministic_planner_runner(RunnerRegistry())

    BoundaryValidator().validate_context(
        TaskSession(task_id="task-a", current_stage="plan"),
        _context(input_artifacts=[_requirement()]),
        registry,
    )
