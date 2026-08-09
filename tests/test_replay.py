from agent_workflow_sdk import (
    Artifact,
    ExecutionReplayBuilder,
    RunEvent,
    TaskCheckpoint,
    TaskSession,
    TaskStatus,
)


def test_execution_replay_builder_generates_dict_and_markdown():
    task = TaskSession(
        task_id="task-a",
        current_stage="done",
        status=TaskStatus.COMPLETED,
    )
    event = RunEvent(
        task_id="task-a",
        stage_id="plan",
        stage_run_id="run-1",
        event_type="stage_completed",
        message="completed",
    )
    artifact = Artifact(
        task_id="task-a",
        artifact_id="plan",
        stage_id="plan",
        name="plan",
        kind="json",
        content={},
    )
    checkpoint = TaskCheckpoint(
        task_id="task-a",
        workflow_id="workflow",
        current_stage="done",
        status=TaskStatus.COMPLETED,
        stage_run_count=1,
        last_stage_run_id="run-1",
    )

    builder = ExecutionReplayBuilder()
    replay = builder.build_dict(task, events=[event], artifacts=[artifact], checkpoint=checkpoint)
    markdown = builder.build_markdown(
        task,
        events=[event],
        artifacts=[artifact],
        checkpoint=checkpoint,
    )

    assert replay["timeline"][0]["event_type"] == "stage_completed"
    assert replay["checkpoint"]["current_stage"] == "done"
    assert "# Replay task-a" in markdown
    assert "stage_completed" in markdown
    assert "## Checkpoint" in markdown
