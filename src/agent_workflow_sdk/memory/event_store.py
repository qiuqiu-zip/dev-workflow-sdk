from __future__ import annotations

import json
from pathlib import Path

from agent_workflow_sdk.core.errors import EventStoreError as BaseEventStoreError
from agent_workflow_sdk.core.models import RunEvent


class EventStoreError(BaseEventStoreError):
    pass


class RunEventTaskMismatch(EventStoreError):
    pass


class FileEventStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def append(self, event: RunEvent) -> RunEvent:
        self._validate_id(event.task_id, "task_id")
        event_dir = self._event_dir(event.task_id)
        event_dir.mkdir(parents=True, exist_ok=True)
        with self._event_path(event.task_id).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event.to_dict(), sort_keys=True))
            handle.write("\n")
        return event

    def list(self, task_id: str) -> list[RunEvent]:
        self._validate_id(task_id, "task_id")
        path = self._event_path(task_id)
        if not path.exists():
            return []
        events = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            event = RunEvent.from_dict(json.loads(line))
            if event.task_id != task_id:
                raise RunEventTaskMismatch(
                    f"event {event.event_id!r} belongs to {event.task_id!r}, "
                    f"not {task_id!r}"
                )
            events.append(event)
        return events

    def list_by_stage_run(self, task_id: str, stage_run_id: str) -> list[RunEvent]:
        return self.query(task_id, stage_run_id=stage_run_id)

    def query(
        self,
        task_id: str,
        stage_run_id: str | None = None,
        event_type: str | None = None,
        stage_id: str | None = None,
        limit: int | None = None,
    ) -> list[RunEvent]:
        events = self.list(task_id)
        if stage_run_id is not None:
            events = [event for event in events if event.stage_run_id == stage_run_id]
        if event_type is not None:
            events = [event for event in events if event.event_type == event_type]
        if stage_id is not None:
            events = [event for event in events if event.stage_id == stage_id]
        if limit is not None:
            if limit < 0:
                raise ValueError("limit must be non-negative")
            events = events[:limit]
        return events

    def _event_dir(self, task_id: str) -> Path:
        return self.root / task_id / "events"

    def _event_path(self, task_id: str) -> Path:
        return self._event_dir(task_id) / "events.jsonl"

    @staticmethod
    def _validate_id(value: str, field_name: str) -> None:
        if not value or any(part in value for part in ("/", "\\", "..")):
            raise ValueError(f"{field_name} must be a simple identifier")
