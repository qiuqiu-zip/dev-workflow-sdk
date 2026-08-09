from agent_workflow_sdk import (
    Artifact,
    FailureType,
    RunEvent,
    RunReportBuilder,
    RunnerError,
    StageResultStatus,
    StageRun,
    TaskCheckpoint,
    TaskSession,
    TaskStatus,
)


def test_run_report_builder_generates_dict_and_markdown():
    task = TaskSession(
        task_id="task-a",
        current_stage="done",
        status=TaskStatus.COMPLETED,
        metadata={"title": "Demo task"},
        stage_runs=[
            StageRun(
                task_id="task-a",
                stage_id="review",
                runner="mock",
                status=StageResultStatus.FAILED,
                metadata={
                    "failure_type": FailureType.RUNNER_ERROR.value,
                    "message": "mock failure",
                    "runner_error": RunnerError(
                        failure_type=FailureType.RUNNER_ERROR,
                        message="mock failure",
                        runner_name="mock",
                        stage_id="review",
                    ).to_dict(),
                },
            )
        ],
    )
    artifact = Artifact(
        task_id="task-a",
        artifact_id="plan",
        stage_id="plan",
        name="plan",
        kind="json",
        schema="investigation_plan",
        content={},
    )
    event = RunEvent(
        task_id="task-a",
        stage_id="plan",
        stage_run_id="run-1",
        event_type="stage_completed",
        message="done",
    )
    checkpoint = TaskCheckpoint(
        task_id="task-a",
        workflow_id="workflow",
        current_stage="done",
        status=TaskStatus.COMPLETED,
        stage_run_count=1,
        last_stage_run_id="run-1",
    )

    builder = RunReportBuilder()
    report = builder.build_dict(task, [artifact], [event], checkpoint=checkpoint)
    markdown = builder.build_markdown(task, [artifact], [event], checkpoint=checkpoint)

    assert report["task_id"] == "task-a"
    assert report["checkpoint"]["current_stage"] == "done"
    assert report["event_count"] == 1
    assert report["stage_status_counts"]["failed"] == 1
    assert report["artifact_schema_counts"]["investigation_plan"] == 1
    assert report["key_events"][0]["event_type"] == "stage_completed"
    assert report["failed_stage_runs"][0]["stage_id"] == "review"
    assert report["artifact_schemas"][0]["schema"] == "investigation_plan"
    assert "# Demo task" in markdown
    assert "## Checkpoint" in markdown
    assert "## Failed Stages" in markdown
    assert "## Artifact Schemas" in markdown
    assert "Runner error: mock failure" in markdown
    assert "stage_completed" in markdown
