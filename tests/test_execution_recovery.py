from agent_workflow_sdk import Artifact
from agent_workflow_sdk.execution_recovery import (
    generate_execution_failure_report,
    generate_recovery_final_conclusion,
    generate_recovery_plan,
)


def _validation(exit_code=7, stderr="") -> Artifact:
    return Artifact(
        task_id="fixture",
        artifact_id="validation_report-validation_report",
        stage_id="validation_report",
        name="validation_report",
        kind="validation_report",
        schema="validation_report",
        content={
            "task_id": "fixture",
            "execution_run_ref": "safe_execution_run-safe_execution_run",
            "checks": [],
            "compile_check": "FIXTURE_FAIL",
            "test_check": "FIXTURE_FAIL",
            "safety_check": "PASS",
            "result": "FAILED",
            "commands": ["cmd /c exit 7"],
            "stderr": stderr,
            "stdout": "",
            "exit_code": exit_code,
            "changed_files": ["src/UserService.java"],
            "workspace_write_performed": False,
            "created_at": "2026-07-11T00:00:00+00:00",
        },
    )


def _blocked(reason: str, blocked_at: str = "rollback_verification") -> Artifact:
    return Artifact(
        task_id="fixture",
        artifact_id="rollback_verification-blocked_report",
        stage_id=blocked_at,
        name="blocked_report",
        kind="blocked_report",
        schema="blocked_report",
        content={
            "blocked_at": blocked_at,
            "reason": reason,
            "missing_artifacts": [],
            "next_action": "human review",
            "retryable": False,
        },
    )


def test_validation_failure_generates_human_recovery_plan():
    failure = generate_execution_failure_report(
        task_id="failure",
        stage_id="execution_failure_report",
        validation_report=_validation(),
    ).artifact
    plan = generate_recovery_plan(
        task_id="failure",
        stage_id="recovery_plan",
        failure_report=failure,
    ).artifact

    assert failure is not None
    assert failure.content["failure_type"] == "validation_failed"
    assert plan is not None
    assert plan.content["recommended_action"] == "rollback_then_human_review"
    assert plan.content["retry_allowed"] is False
    assert plan.content["human_escalation_required"] is True


def test_rollback_failure_requires_human_escalation():
    failure = generate_execution_failure_report(
        task_id="failure",
        stage_id="execution_failure_report",
        blocked_report=_blocked("rollback verification found remaining diff."),
    ).artifact
    plan = generate_recovery_plan(
        task_id="failure",
        stage_id="recovery_plan",
        failure_report=failure,
    ).artifact

    assert failure.content["failure_type"] == "rollback_failed"
    assert plan.content["recommended_action"] == "human_escalation"
    assert plan.content["human_escalation_required"] is True


def test_timeout_failure_is_retryable():
    failure = generate_execution_failure_report(
        task_id="failure",
        stage_id="execution_failure_report",
        validation_report=_validation(exit_code=124, stderr="timeout waiting for fixture command"),
    ).artifact
    plan = generate_recovery_plan(
        task_id="failure",
        stage_id="recovery_plan",
        failure_report=failure,
    ).artifact

    assert failure.content["failure_type"] == "timeout"
    assert plan.content["retry_allowed"] is True
    assert plan.content["retry_policy"]["max_attempts"] == 2


def test_scope_violation_is_not_retryable():
    failure = generate_execution_failure_report(
        task_id="failure",
        stage_id="execution_failure_report",
        blocked_report=_blocked("fixture execution blocks protected target path: RTMS/src/Test.java", "safe_execution_run"),
    ).artifact
    plan = generate_recovery_plan(
        task_id="failure",
        stage_id="recovery_plan",
        failure_report=failure,
    ).artifact

    assert failure.content["failure_type"] == "scope_violation"
    assert plan.content["retry_allowed"] is False
    assert plan.content["human_escalation_required"] is True


def test_recovery_final_conclusion_reports_failed_status():
    failure = generate_execution_failure_report(
        task_id="failure",
        stage_id="execution_failure_report",
        validation_report=_validation(),
    ).artifact
    plan = generate_recovery_plan(
        task_id="failure",
        stage_id="recovery_plan",
        failure_report=failure,
    ).artifact
    final = generate_recovery_final_conclusion(
        task_id="failure",
        stage_id="final_conclusion",
        recovery_plan=plan,
    ).artifact

    assert final is not None
    assert final.content["final_status"] == "FAILED_HUMAN_REQUIRED"
    assert final.content["workspace_write_performed"] is False
