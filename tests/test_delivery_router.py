import json
from pathlib import Path

from agent_workflow_sdk import Artifact
from agent_workflow_sdk.delivery_router import route_delivery_plan
from agent_workflow_sdk.task_classifier import TaskType, classify_task_type


FIXTURES = Path(__file__).parent / "fixtures" / "delivery_router"


def _artifact(name: str, *, task_id: str | None = None) -> Artifact:
    artifact = Artifact.from_dict(json.loads((FIXTURES / name).read_text(encoding="utf-8")))
    if task_id:
        artifact.task_id = task_id
    return artifact


def _change_plan(task_id: str = "delivery-source") -> Artifact:
    return _artifact("change_plan.json", task_id=task_id)


def test_classifier_detects_code_change():
    result = classify_task_type(_artifact("code_change_requirement.json"))

    assert result["task_type"] == TaskType.CODE_CHANGE.value
    assert result["confidence"] > 0


def test_classifier_detects_sql_data_fix():
    result = classify_task_type(_artifact("sql_fix_requirement.json"))

    assert result["task_type"] == TaskType.SQL_DATA_FIX.value
    assert result["confidence"] > 0


def test_classifier_detects_analysis_only():
    result = classify_task_type(_artifact("analysis_requirement.json"))

    assert result["task_type"] == TaskType.ANALYSIS_ONLY.value
    assert result["confidence"] > 0


def test_delivery_router_code_change_generates_execution_plan():
    result = route_delivery_plan(
        task_id="delivery-code",
        stage_id="delivery_router",
        requirement_snapshot=_artifact("code_change_requirement.json"),
        change_plan=_change_plan(task_id="delivery-code"),
    )

    assert result.router_artifact.content["task_type"] == TaskType.CODE_CHANGE.value
    assert result.router_artifact.content["selected_delivery_type"] == "execution_plan"
    assert result.delivery_plan_artifact.content["delivery_type"] == "execution_plan"
    assert result.delivery_plan_artifact.content["next_stage"] == "HumanApproval"
    assert result.target_delivery_artifact.schema == "execution_plan"
    assert result.target_delivery_artifact.content["workspace_write_allowed"] is False


def test_delivery_router_sql_fix_generates_sql_delivery_plan():
    result = route_delivery_plan(
        task_id="delivery-sql",
        stage_id="delivery_router",
        requirement_snapshot=_artifact("sql_fix_requirement.json"),
        change_plan=_change_plan(task_id="delivery-sql"),
    )

    assert result.router_artifact.content["task_type"] == TaskType.SQL_DATA_FIX.value
    assert result.router_artifact.content["selected_delivery_type"] == "sql_delivery_plan"
    assert result.delivery_plan_artifact.content["delivery_type"] == "sql_delivery_plan"
    assert result.target_delivery_artifact.schema == "sql_delivery_plan"
    assert result.target_delivery_artifact.content["workspace_write_performed"] is False


def test_delivery_router_analysis_generates_analysis_delivery_plan():
    result = route_delivery_plan(
        task_id="delivery-analysis",
        stage_id="delivery_router",
        requirement_snapshot=_artifact("analysis_requirement.json"),
        change_plan=None,
    )

    assert result.router_artifact.content["task_type"] == TaskType.ANALYSIS_ONLY.value
    assert result.router_artifact.content["selected_delivery_type"] == "analysis_delivery_plan"
    assert result.delivery_plan_artifact.content["next_stage"] == "done"
    assert result.target_delivery_artifact.schema == "analysis_delivery_plan"
    assert result.target_delivery_artifact.content["execution_required"] is False


def test_delivery_router_blocks_unknown_requirement():
    requirement = _artifact("analysis_requirement.json")
    requirement.content = {
        "source": "fixture",
        "summary": "Do something",
        "requirement_details": "Handle it.",
    }

    result = route_delivery_plan(
        task_id="delivery-unknown",
        stage_id="delivery_router",
        requirement_snapshot=requirement,
        change_plan=_change_plan(task_id="delivery-unknown"),
    )

    assert result.delivery_plan_artifact is None
    assert "No delivery task type keywords matched" in result.blocked_reason


def test_delivery_router_blocks_empty_requirement():
    requirement = _artifact("analysis_requirement.json")
    requirement.content = {}

    result = route_delivery_plan(
        task_id="delivery-empty",
        stage_id="delivery_router",
        requirement_snapshot=requirement,
        change_plan=_change_plan(task_id="delivery-empty"),
    )

    assert result.delivery_plan_artifact is None
    assert "content is empty" in result.blocked_reason


def test_delivery_router_blocks_missing_change_plan_for_code_change():
    result = route_delivery_plan(
        task_id="delivery-missing-plan",
        stage_id="delivery_router",
        requirement_snapshot=_artifact("code_change_requirement.json"),
        change_plan=None,
    )

    assert result.delivery_plan_artifact is None
    assert "change_plan is required" in result.blocked_reason
