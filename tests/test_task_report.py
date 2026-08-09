from agent_workflow_sdk import Artifact
from agent_workflow_sdk.task_report import (
    format_task_summary,
    generate_task_lifecycle_report,
)


def _artifact(schema: str, content: dict | None = None) -> Artifact:
    return Artifact(
        task_id="task",
        artifact_id=f"{schema}-{schema}",
        stage_id=schema,
        name=schema,
        kind=schema,
        schema=schema,
        content=content or {"task_id": "task"},
    )


def test_task_report_success_status():
    report = generate_task_lifecycle_report(
        task_id="task",
        artifacts=[
            _artifact("requirement_snapshot"),
            _artifact("change_plan"),
            _artifact("final_conclusion", {"final_status": "FIXTURE_EXECUTION_SUCCESS"}),
        ],
    )

    assert report.content["lifecycle_status"] == "SUCCESS"
    assert report.content["current_stage"] == "Final Conclusion"


def test_task_report_waiting_approval_status():
    report = generate_task_lifecycle_report(
        task_id="task",
        artifacts=[_artifact("approval_request")],
    )

    assert report.content["lifecycle_status"] == "WAITING_APPROVAL"
    assert "approval" in report.content["current_blocker"].lower()


def test_task_report_failed_human_required_status():
    report = generate_task_lifecycle_report(
        task_id="task",
        artifacts=[
            _artifact(
                "execution_failure_report",
                {"failure_type": "validation_failed", "error_message": "exit 7"},
            ),
            _artifact(
                "recovery_plan",
                {"recommended_action": "rollback_then_human_review", "retry_allowed": False},
            ),
        ],
    )

    assert report.content["lifecycle_status"] == "FAILED_HUMAN_REQUIRED"
    assert "exit 7" in report.content["failure_summary"]


def test_task_report_recovering_status():
    report = generate_task_lifecycle_report(
        task_id="task",
        artifacts=[
            _artifact("execution_failure_report", {"failure_type": "timeout", "error_message": "timeout"}),
            _artifact("recovery_plan", {"recommended_action": "retry_fixture_validation", "retry_allowed": True}),
        ],
    )

    assert report.content["lifecycle_status"] == "RECOVERING"
    assert "retry_allowed=true" in report.content["recovery_status"]


def test_task_report_blocked_when_no_artifacts():
    report = generate_task_lifecycle_report(task_id="task", artifacts=[])

    assert report.content["lifecycle_status"] == "BLOCKED"
    assert report.content["current_blocker"] == "No artifacts available"


def test_task_summary_is_user_readable():
    report = generate_task_lifecycle_report(
        task_id="task",
        artifacts=[_artifact("approval_request")],
    )
    summary = format_task_summary(report)

    assert "Task:" in summary
    assert "Status:" in summary
    assert "WAITING_APPROVAL" in summary
