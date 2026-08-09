from agent_workflow_sdk import Artifact, ContextPackage, StageResultStatus
from agent_workflow_sdk.runners.full_closure_runner import FullClosureRunner


def _artifact(schema, content, stage_id="input"):
    return Artifact(
        task_id="task-a",
        artifact_id=f"{stage_id}-{schema}",
        stage_id=stage_id,
        name=schema,
        kind=schema,
        schema=schema,
        content=content,
    )


def _change_plan():
    return _artifact(
        "change_plan",
        {
            "summary": "Harden closure stages.",
            "scope": {"workspace_write_performed": False},
            "target_files": ["src/agent_workflow_sdk/runners/full_closure_runner.py"],
            "changes": [{"id": "change_1"}],
            "validation_plan": ["run tests"],
            "rollback_plan": ["fixture rollback"],
            "risks": [],
            "approval_required": True,
            "next_stage": "human_approval",
        },
        "change_plan",
    )


def _change_plan_for_target(path):
    artifact = _change_plan()
    artifact.content["target_files"] = [path]
    return artifact


def _approval(approved=True):
    return _artifact(
        "human_approval_record",
        {
            "approved": approved,
            "approved_scope": "sdk_fixture",
            "approved_operations": ["workspace_write"] if approved else [],
            "denied_operations": [] if approved else ["workspace_write"],
            "safety_boundaries": ["sdk_fixture_only"],
        },
        "human_approval",
    )


def test_workspace_write_rejects_without_human_approval():
    context = ContextPackage(
        task_id="task-a",
        stage_id="workspace_write",
        role="workspace_writer",
        runner="workspace_write",
        input_artifacts=[_change_plan()],
        expected_outputs=["workspace_write_result", "blocked_report", "resume_state"],
        allowed_artifact_schemas=["workspace_write_result", "blocked_report", "resume_state"],
    )

    result = FullClosureRunner("workspace_write").run(context)

    assert result.status is StageResultStatus.FAILED
    assert {artifact.schema for artifact in result.artifacts} == {
        "blocked_report",
        "resume_state",
    }
    assert result.runner_error.details["failure_code"] == "missing_human_approval"


def test_workspace_write_succeeds_with_approval_and_sanitized_summary():
    context = ContextPackage(
        task_id="task-a",
        stage_id="workspace_write",
        role="workspace_writer",
        runner="workspace_write",
        input_artifacts=[_change_plan(), _approval()],
        expected_outputs=[
            "safe_project_policy",
            "workspace_write_plan",
            "workspace_write_result",
            "rollback_plan",
        ],
        allowed_artifact_schemas=[
            "safe_project_policy",
            "workspace_write_plan",
            "workspace_write_result",
            "rollback_plan",
        ],
        metadata={"mode": "fake"},
    )

    result = FullClosureRunner("workspace_write").run(context)

    assert result.status is StageResultStatus.SUCCESS
    write_result = next(a for a in result.artifacts if a.schema == "workspace_write_result")
    assert write_result.content["workspace_write_performed"] is False
    assert write_result.content["files_changed"] == [
        "src/agent_workflow_sdk/runners/full_closure_runner.py"
    ]
    policy = next(a for a in result.artifacts if a.schema == "safe_project_policy")
    assert policy.content["safe_execution_enabled"] is True
    assert policy.content["policy_decision"]["allowed"] is True
    assert "diff" not in repr(write_result.content).lower()


def test_workspace_write_blocks_forbidden_path_even_after_approval():
    context = ContextPackage(
        task_id="task-a",
        stage_id="workspace_write",
        role="workspace_writer",
        runner="workspace_write",
        input_artifacts=[_change_plan_for_target("rtms-order-service/service.py"), _approval()],
        expected_outputs=[
            "safe_project_policy",
            "workspace_write_plan",
            "workspace_write_result",
            "rollback_plan",
            "blocked_report",
            "resume_state",
        ],
        allowed_artifact_schemas=[
            "safe_project_policy",
            "workspace_write_plan",
            "workspace_write_result",
            "rollback_plan",
            "blocked_report",
            "resume_state",
        ],
        metadata={"mode": "fake"},
    )

    result = FullClosureRunner("workspace_write").run(context)

    assert result.status is StageResultStatus.FAILED
    assert result.runner_error.details["failure_code"] == "FORBIDDEN_WRITE_PATH"


def test_workspace_write_blocks_protected_real_project_profile():
    context = ContextPackage(
        task_id="task-a",
        stage_id="workspace_write",
        role="workspace_writer",
        runner="workspace_write",
        input_artifacts=[_change_plan(), _approval()],
        expected_outputs=["blocked_report", "resume_state"],
        allowed_artifact_schemas=["blocked_report", "resume_state"],
        metadata={
            "stage": {
                "metadata": {
                    "safe_project_policy": {
                        "project_id": "rtms-order-service",
                        "execution_mode": "blocked",
                        "safe_execution_enabled": False,
                        "allowed_write_paths": [],
                        "forbidden_paths": ["*"],
                        "approval_policy": "human_approval_required",
                    }
                }
            }
        },
    )

    result = FullClosureRunner("workspace_write").run(context)

    assert result.status is StageResultStatus.FAILED
    assert result.runner_error.details["failure_code"] == "SAFE_PROJECT_PROFILE_REQUIRED"


def test_local_validation_records_pass_fail_skip_states():
    runner = FullClosureRunner("local_validation")
    write_result = _artifact(
        "workspace_write_result",
        {
            "status": "pass",
            "mode": "fake",
            "files_changed": [],
            "change_categories": [],
            "workspace_write_performed": False,
            "safe_summary": "ok",
            "rollback_plan": [],
        },
        "workspace_write",
    )
    for checks, expected_status in [
        ([{"name": "unit", "status": "pass"}], "pass"),
        ([{"name": "unit", "status": "fail"}], "fail"),
        ([{"name": "unit", "status": "skip"}], "skip"),
    ]:
        context = ContextPackage(
            task_id="task-a",
            stage_id="local_validation",
            role="validator",
            runner="local_validation",
            input_artifacts=[write_result],
            expected_outputs=["local_validation_result"],
            allowed_artifact_schemas=["local_validation_result"],
            metadata={"checks": checks},
        )

        result = runner.run(context)

        assert result.artifacts[0].content["status"] == expected_status


def test_flow_validation_covers_guards_and_recovery():
    context = ContextPackage(
        task_id="task-a",
        stage_id="flow_validation",
        role="flow_validator",
        runner="browser_or_flow_validation",
        expected_outputs=["flow_validation_result"],
        allowed_artifact_schemas=["flow_validation_result"],
    )

    result = FullClosureRunner("browser_or_flow_validation").run(context)
    content = result.artifacts[0].content

    assert "lock_plan" in content["covered_flows"]
    assert "transfer_before_lock_rejected" in content["illegal_order_guards"]
    assert "rollback_after_failure" in content["error_recovery"]


def test_reviewer_blocks_when_must_fix_exists():
    context = ContextPackage(
        task_id="task-a",
        stage_id="reviewer_gate",
        role="reviewer",
        runner="reviewer_gate",
        expected_outputs=["review_findings"],
        allowed_artifact_schemas=["review_findings"],
        metadata={"must_fix_before_pass": ["fix evidence gap"]},
    )

    result = FullClosureRunner("reviewer_gate").run(context)

    assert result.artifacts[0].content["recommended_verdict"] == "CONTINUE_REQUIRED"
    assert result.artifacts[0].content["must_fix_before_pass"] == [
        "fix evidence gap",
        "Missing validation artifacts: local_validation_result, flow_validation_result",
    ]


def test_final_safe_conclusion_omits_forbidden_content():
    findings = _artifact(
        "review_findings",
        {
            "requirement_alignment": "acceptable",
            "ui_quality": "acceptable",
            "evidence_quality": "acceptable",
            "missing_or_weak_points": [],
            "must_fix_before_pass": [],
            "recommended_verdict": "PASS",
        },
        "reviewer_gate",
    )
    context = ContextPackage(
        task_id="task-a",
        stage_id="final_safe_conclusion",
        role="reporter",
        runner="final_safe_conclusion",
        input_artifacts=[findings],
        expected_outputs=["final_safe_conclusion"],
        allowed_artifact_schemas=["final_safe_conclusion"],
    )

    result = FullClosureRunner("final_safe_conclusion").run(context)
    content_text = repr(result.artifacts[0].content)

    assert result.status is StageResultStatus.SUCCESS
    assert result.artifacts[0].content["recommended_verdict"] == "PASS"
    assert "C:" not in content_text
    assert "diff --git" not in content_text
    assert "token" not in content_text.lower()
