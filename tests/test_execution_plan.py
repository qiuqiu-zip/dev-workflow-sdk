import json
from pathlib import Path

from agent_workflow_sdk import Artifact
from agent_workflow_sdk.execution_plan import generate_execution_plan


FIXTURE = Path(__file__).parent / "fixtures" / "execution_plan_fixture" / "change_plan.json"


def _fixture_change_plan() -> Artifact:
    return Artifact.from_dict(json.loads(FIXTURE.read_text(encoding="utf-8")))


def test_execution_plan_generated_from_change_plan_fixture():
    result = generate_execution_plan(
        task_id="execution-plan-task",
        stage_id="execution_plan",
        change_plan=_fixture_change_plan(),
    )

    assert result.artifact is not None
    content = result.artifact.content
    assert result.artifact.schema == "execution_plan"
    assert content["target_files"] == [
        "src/main/java/UserService.java",
        "src/main/java/Validator.java",
    ]
    assert content["write_scope"] == ["src/main/java/**"]
    assert content["test_plan"] == ["Run UserServiceTest"]
    assert content["rollback_plan"] == ["revert patch"]


def test_execution_plan_is_preparation_only():
    result = generate_execution_plan(
        task_id="execution-plan-task",
        stage_id="execution_plan",
        change_plan=_fixture_change_plan(),
    )

    content = result.artifact.content
    assert content["workspace_write_allowed"] is False
    assert content["approval_required"] is True
    assert content["safety_boundaries"]["workspace_write_performed"] is False


def test_execution_plan_blocks_forbidden_target_path():
    change_plan = _fixture_change_plan()
    change_plan.content["target_files"] = ["/etc/passwd"]

    result = generate_execution_plan(
        task_id="execution-plan-task",
        stage_id="execution_plan",
        change_plan=change_plan,
    )

    assert result.artifact is None
    assert "forbidden target paths" in result.blocked_reason


def test_execution_plan_blocks_empty_change_plan():
    change_plan = _fixture_change_plan()
    change_plan.content["target_files"] = []
    change_plan.content["changes"] = []

    result = generate_execution_plan(
        task_id="execution-plan-task",
        stage_id="execution_plan",
        change_plan=change_plan,
    )

    assert result.artifact is None
    assert "does not contain target files" in result.blocked_reason
