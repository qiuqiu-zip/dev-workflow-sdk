import json

import pytest

from agent_workflow_sdk import FileEventStore, RunEvent
from agent_workflow_sdk.memory.event_store import RunEventTaskMismatch
from tests.helpers import workspace_temp_dir


def test_run_event_serialization_round_trip():
    event = RunEvent(
        task_id="task-a",
        stage_id="plan",
        stage_run_id="run-1",
        event_type="stage_started",
        message="started",
        lifecycle_event_type="CHANGE_PLAN_CREATED",
        lifecycle_version="1",
        domain_stage="planning",
        metadata={"attempt": 1},
    )

    assert RunEvent.from_dict(event.to_dict()).to_dict() == event.to_dict()


def test_file_event_store_appends_lists_and_filters_by_stage_run():
    with workspace_temp_dir() as temp_dir:
        store = FileEventStore(temp_dir)
        first = RunEvent(
            task_id="task-a",
            stage_id="plan",
            stage_run_id="run-1",
            event_type="stage_started",
            message="started",
        )
        second = RunEvent(
            task_id="task-a",
            stage_id="plan",
            stage_run_id="run-2",
            event_type="stage_completed",
            message="completed",
        )

        store.append(first)
        store.append(second)

        assert [event.event_id for event in store.list("task-a")] == [
            first.event_id,
            second.event_id,
        ]
        assert [event.event_id for event in store.list_by_stage_run("task-a", "run-1")] == [
            first.event_id
        ]


def test_file_event_store_rejects_cross_task_event():
    with workspace_temp_dir() as temp_dir:
        event_dir = temp_dir / "task-b" / "events"
        event_dir.mkdir(parents=True)
        wrong = RunEvent(
            task_id="task-a",
            stage_id="plan",
            stage_run_id="run-1",
            event_type="stage_started",
            message="started",
        )
        (event_dir / "events.jsonl").write_text(
            json.dumps(wrong.to_dict()) + "\n",
            encoding="utf-8",
        )

        with pytest.raises(RunEventTaskMismatch):
            FileEventStore(temp_dir).list("task-b")


def test_file_event_store_query_filters_and_limits():
    with workspace_temp_dir() as temp_dir:
        store = FileEventStore(temp_dir)
        events = [
            RunEvent(
                task_id="task-a",
                stage_id="plan",
                stage_run_id="run-1",
                event_type="stage_started",
                message="started",
            ),
            RunEvent(
                task_id="task-a",
                stage_id="plan",
                stage_run_id="run-1",
                event_type="stage_completed",
                message="completed",
            ),
            RunEvent(
                task_id="task-a",
                stage_id="execute",
                stage_run_id="run-2",
                event_type="stage_started",
                message="started",
            ),
        ]
        for event in events:
            store.append(event)

        assert [event.event_type for event in store.query("task-a", event_type="stage_started")] == [
            "stage_started",
            "stage_started",
        ]
        assert [event.stage_id for event in store.query("task-a", stage_id="plan")] == [
            "plan",
            "plan",
        ]
        assert [event.event_id for event in store.query("task-a", stage_run_id="run-2")] == [
            events[2].event_id
        ]
        assert len(store.query("task-a", limit=2)) == 2
