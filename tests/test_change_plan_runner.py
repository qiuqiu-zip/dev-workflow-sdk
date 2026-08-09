from agent_workflow_sdk import Artifact, ContextPackage, StageResultStatus
from agent_workflow_sdk.runners.change_plan_runner import ChangePlanRunner


def test_change_plan_runner_uses_requirement_investigation_and_context_memory():
    requirement = Artifact(
        task_id="task-a",
        artifact_id="requirement_snapshot",
        stage_id="input",
        name="requirement_snapshot",
        kind="requirement_snapshot",
        schema="requirement_snapshot",
        content={
            "source": "test",
            "summary": "Plan feature work",
            "target_files": ["src/crawler_platform/flow_closure.py"],
            "must_inspect_paths": ["examples/local_html_list.json"],
            "feature_keywords": ["plan_lock", "publish_flow"],
        },
    )
    investigation = Artifact(
        task_id="task-a",
        artifact_id="investigate-code_investigation",
        stage_id="investigate",
        name="code_investigation",
        kind="code_investigation",
        schema="code_investigation",
        content={
            "files": ["examples/local_html_list.json"],
            "findings": ["Existing common-park flow entries are split across config and runner targets."],
            "risks": ["Approval needed before implementation."],
        },
    )
    context = ContextPackage(
        task_id="task-a",
        stage_id="plan_changes",
        role="change_planner",
        runner="change_planner",
        input_artifacts=[requirement, investigation],
        expected_outputs=["change_plan"],
        allowed_artifact_schemas=["change_plan"],
    )

    result = ChangePlanRunner().run(context)

    assert result.status is StageResultStatus.SUCCESS
    plan = result.artifacts[0]
    assert plan.schema == "change_plan"
    assert plan.content["summary"] == "Plan feature work"
    assert plan.content["target_files"] == [
        "src/crawler_platform/flow_closure.py",
        "examples/local_html_list.json",
    ]
    assert plan.content["approval_required"] is True
    assert plan.content["scope"]["workspace_write_performed"] is False
    capability_names = [item["name"] for item in plan.content["capability_coverage"]]
    assert "plan_lock" in capability_names
    assert "publish_flow" in capability_names
    assert plan.content["source_artifacts"] == [
        "requirement_snapshot",
        "investigate-code_investigation",
    ]


def test_change_plan_runner_blocks_without_required_inputs():
    context = ContextPackage(
        task_id="task-a",
        stage_id="plan_changes",
        role="change_planner",
        runner="change_planner",
        expected_outputs=["change_plan", "blocked_report"],
        allowed_artifact_schemas=["change_plan", "blocked_report"],
    )

    result = ChangePlanRunner().run(context)

    assert result.status is StageResultStatus.FAILED
    assert result.artifacts[0].schema == "blocked_report"
    assert result.artifacts[0].content["missing_artifacts"] == [
        "requirement_snapshot",
        "code_investigation",
    ]
