import json

import pytest

from agent_workflow_sdk import FileCheckpointStore, TaskCheckpoint, TaskStatus
from agent_workflow_sdk.memory.checkpoint_store import CheckpointTaskMismatch
from tests.helpers import workspace_temp_dir


def test_task_checkpoint_serializes_round_trip():
    checkpoint = TaskCheckpoint(
        task_id="task-a",
        workflow_id="workflow",
        current_stage="execute",
        status=TaskStatus.RUNNING,
        stage_run_count=2,
        last_stage_run_id="run-2",
        metadata={"note": "resume"},
    )

    assert TaskCheckpoint.from_dict(checkpoint.to_dict()).to_dict() == checkpoint.to_dict()


def test_file_checkpoint_store_saves_loads_exists_and_deletes():
    with workspace_temp_dir() as temp_dir:
        store = FileCheckpointStore(temp_dir)
        checkpoint = TaskCheckpoint(
            task_id="task-a",
            workflow_id="workflow",
            current_stage="plan",
            status=TaskStatus.RUNNING,
        )

        assert store.exists("task-a") is False
        store.save(checkpoint)

        assert store.exists("task-a") is True
        assert store.load("task-a").to_dict() == checkpoint.to_dict()

        store.delete("task-a")
        assert store.exists("task-a") is False


def test_file_checkpoint_store_rejects_cross_task_checkpoint():
    with workspace_temp_dir() as temp_dir:
        wrong = TaskCheckpoint(
            task_id="task-b",
            workflow_id="workflow",
            current_stage="plan",
            status=TaskStatus.RUNNING,
        )
        task_dir = temp_dir / "task-a"
        task_dir.mkdir(parents=True)
        (task_dir / "checkpoint.json").write_text(
            json.dumps(wrong.to_dict()),
            encoding="utf-8",
        )

        with pytest.raises(CheckpointTaskMismatch):
            FileCheckpointStore(temp_dir).load("task-a")
