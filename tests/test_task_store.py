import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_workflow_sdk import (
    Artifact,
    FileArtifactStore,
    FileCheckpointStore,
    FileEventStore,
    FileTaskStore,
    RunEvent,
    TaskCheckpoint,
    TaskSession,
    TaskStatus,
)
from agent_workflow_sdk.memory.task_store import TaskSessionMismatch
from tests.helpers import workspace_temp_dir


def test_file_task_store_saves_loads_exists_and_lists_tasks():
    with workspace_temp_dir() as temp_dir:
        store = FileTaskStore(temp_dir)
        task = TaskSession(
            task_id="task-a",
            current_stage="plan",
            status=TaskStatus.PENDING,
        )

        store.create(task)

        assert store.exists("task-a")
        assert store.load("task-a").to_dict() == task.to_dict()
        assert [item.task_id for item in store.list()] == ["task-a"]


def test_file_task_store_rejects_mismatched_task_data():
    with workspace_temp_dir() as temp_dir:
        store = FileTaskStore(temp_dir)
        task_dir = temp_dir / "task-b"
        task_dir.mkdir(parents=True)
        wrong = TaskSession(task_id="task-a", current_stage="plan")
        (task_dir / "task.json").write_text(
            json.dumps(wrong.to_dict()),
            encoding="utf-8",
        )

        with pytest.raises(TaskSessionMismatch):
            store.load("task-b")


def test_file_task_store_lists_task_summaries_with_counts():
    with workspace_temp_dir() as temp_dir:
        task_store = FileTaskStore(temp_dir)
        artifact_store = FileArtifactStore(temp_dir)
        event_store = FileEventStore(temp_dir)
        checkpoint_store = FileCheckpointStore(temp_dir)
        task_store.save(
            TaskSession(
                task_id="task-a",
                current_stage="done",
                status=TaskStatus.COMPLETED,
                metadata={"title": "Demo"},
            )
        )
        artifact_store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="report",
                stage_id="done",
                name="report",
                kind="json",
                content={},
            )
        )
        event_store.append(
            RunEvent(
                task_id="task-a",
                stage_id="done",
                stage_run_id="run-1",
                event_type="terminal",
                message="done",
            )
        )
        checkpoint_store.save(
            TaskCheckpoint(
                task_id="task-a",
                workflow_id="workflow",
                current_stage="done",
                status=TaskStatus.COMPLETED,
                stage_run_count=1,
            )
        )

        summary = task_store.list_summaries(
            artifact_store=artifact_store,
            event_store=event_store,
            checkpoint_store=checkpoint_store,
        )[0]

        assert summary.title == "Demo"
        assert summary.has_checkpoint is True
        assert summary.artifact_count == 1
        assert summary.event_count == 1


def test_file_task_store_concurrent_saves_never_expose_partial_json():
    with workspace_temp_dir() as temp_dir:
        store = FileTaskStore(temp_dir)
        store.save(
            TaskSession(
                task_id="shared-task",
                current_stage="running",
                status=TaskStatus.RUNNING,
                metadata={"writer": -1},
            )
        )
        start = threading.Event()

        def writer(index: int) -> None:
            start.wait()
            for revision in range(40):
                store.save(
                    TaskSession(
                        task_id="shared-task",
                        current_stage="running",
                        status=TaskStatus.RUNNING,
                        metadata={
                            "writer": index,
                            "revision": revision,
                            "payload": "x" * 4096,
                        },
                    )
                )

        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(writer, index) for index in range(4)]
            start.set()
            while any(not future.done() for future in futures):
                loaded = store.load("shared-task")
                assert loaded.task_id == "shared-task"
            for future in futures:
                future.result()

        assert store.load("shared-task").metadata["writer"] in range(4)
