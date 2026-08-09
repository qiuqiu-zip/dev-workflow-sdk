import pytest

from agent_workflow_sdk import (
    FileArtifactStore,
    FileCheckpointStore,
    StageResult,
    StageResultStatus,
    StageRun,
    TaskCheckpoint,
    TaskSession,
    TaskStatus,
    WorkflowEngine,
)
from agent_workflow_sdk.memory.lock_store import FileTaskLockStore, TaskLockAlreadyExists
from agent_workflow_sdk.runners.base import BaseRunner
from tests.helpers import workspace_temp_dir


class RecordingRunner(BaseRunner):
    def __init__(self):
        self.calls = []

    def run(self, context):
        self.calls.append(context.stage_id)
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            message="ok",
        )


def two_stage_workflow():
    return {
        "entry": "plan",
        "stages": {
            "plan": {
                "role": "planner",
                "runner": "recording",
                "on": {"success": "execute"},
            },
            "execute": {
                "role": "executor",
                "runner": "recording",
                "on": {"success": "done"},
            },
            "done": {},
        },
    }


def test_workflow_engine_writes_checkpoint_on_normal_run():
    with workspace_temp_dir() as temp_dir:
        checkpoint_store = FileCheckpointStore(temp_dir)
        task = WorkflowEngine(
            two_stage_workflow(),
            FileArtifactStore(temp_dir),
            {"recording": RecordingRunner()},
            checkpoint_store=checkpoint_store,
        ).run(TaskSession(task_id="task-a", current_stage="plan"))

        checkpoint = checkpoint_store.load("task-a")
        assert task.status == TaskStatus.COMPLETED
        assert checkpoint.current_stage == "done"
        assert checkpoint.status == TaskStatus.COMPLETED
        assert checkpoint.stage_run_count == 2
        assert checkpoint.last_stage_run_id == task.stage_runs[-1].run_id


def test_workflow_engine_dry_run_does_not_write_checkpoint():
    with workspace_temp_dir() as temp_dir:
        checkpoint_store = FileCheckpointStore(temp_dir)
        engine = WorkflowEngine(
            two_stage_workflow(),
            FileArtifactStore(temp_dir),
            {"recording": RecordingRunner()},
            checkpoint_store=checkpoint_store,
        )

        assert engine.dry_run(TaskSession(task_id="task-a", current_stage="plan"))
        assert checkpoint_store.exists("task-a") is False


def test_workflow_engine_resume_starts_from_checkpoint_stage():
    with workspace_temp_dir() as temp_dir:
        checkpoint_store = FileCheckpointStore(temp_dir)
        checkpoint_store.save(
            TaskCheckpoint(
                task_id="task-a",
                workflow_id="default",
                current_stage="execute",
                status=TaskStatus.RUNNING,
                stage_run_count=1,
                last_stage_run_id="run-plan",
            )
        )
        runner = RecordingRunner()
        task = TaskSession(
            task_id="task-a",
            current_stage="plan",
            stage_runs=[
                StageRun(
                    task_id="task-a",
                    stage_id="plan",
                    runner="recording",
                    status=StageResultStatus.SUCCESS,
                    run_id="run-plan",
                )
            ],
        )

        WorkflowEngine(
            two_stage_workflow(),
            FileArtifactStore(temp_dir),
            {"recording": runner},
            checkpoint_store=checkpoint_store,
        ).run(task)

        assert runner.calls == ["execute"]


def test_workflow_engine_lock_acquires_and_releases():
    with workspace_temp_dir() as temp_dir:
        lock_store = FileTaskLockStore(temp_dir)
        WorkflowEngine(
            two_stage_workflow(),
            FileArtifactStore(temp_dir),
            {"recording": RecordingRunner()},
            lock_store=lock_store,
        ).run(TaskSession(task_id="task-a", current_stage="plan"))

        assert lock_store.is_locked("task-a") is False


def test_workflow_engine_existing_lock_prevents_run():
    with workspace_temp_dir() as temp_dir:
        lock_store = FileTaskLockStore(temp_dir)
        lock_store.acquire("task-a", owner="other")
        engine = WorkflowEngine(
            two_stage_workflow(),
            FileArtifactStore(temp_dir),
            {"recording": RecordingRunner()},
            lock_store=lock_store,
        )

        with pytest.raises(TaskLockAlreadyExists, match="already locked"):
            engine.run(TaskSession(task_id="task-a", current_stage="plan"))
