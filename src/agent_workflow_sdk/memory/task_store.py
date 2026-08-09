from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from agent_workflow_sdk.core.errors import TaskStoreError as BaseTaskStoreError
from agent_workflow_sdk.core.models import TaskSession, TaskSummary


class TaskStoreError(BaseTaskStoreError):
    pass


class TaskSessionMismatch(TaskStoreError):
    pass


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            temporary_path = Path(handle.name)
        last_error: PermissionError | None = None
        for _ in range(20):
            try:
                os.replace(temporary_path, path)
                temporary_path = None
                return
            except PermissionError as exc:
                last_error = exc
                time.sleep(0.05)
        raise TaskStoreError(f"atomic replace failed for {path}: {last_error}")
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _read_text_with_retry(path: Path) -> str:
    last_error: PermissionError | None = None
    for _ in range(20):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.01)
    raise TaskStoreError(f"task read remained locked for {path}: {last_error}")


class FileTaskStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def create(self, task: TaskSession) -> TaskSession:
        path = self._task_path(task.task_id)
        if path.exists():
            raise FileExistsError(f"task {task.task_id!r} already exists")
        return self.save(task)

    def save(self, task: TaskSession) -> TaskSession:
        self._validate_id(task.task_id, "task_id")
        task_dir = self._task_dir(task.task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            self._task_path(task.task_id),
            json.dumps(task.to_dict(), indent=2, sort_keys=True),
        )
        return task

    def load(self, task_id: str) -> TaskSession:
        self._validate_id(task_id, "task_id")
        data = json.loads(_read_text_with_retry(self._task_path(task_id)))
        task = TaskSession.from_dict(data)
        if task.task_id != task_id:
            raise TaskSessionMismatch(
                f"task data belongs to {task.task_id!r}, not {task_id!r}"
            )
        return task

    def exists(self, task_id: str) -> bool:
        self._validate_id(task_id, "task_id")
        return self._task_path(task_id).exists()

    def list(self) -> list[TaskSession]:
        if not self.root.exists():
            return []
        tasks = []
        for path in sorted(self.root.glob("*/task.json")):
            task_id = path.parent.name
            tasks.append(self.load(task_id))
        return tasks

    def summary(
        self,
        task_id: str,
        artifact_store=None,
        event_store=None,
        checkpoint_store=None,
    ) -> TaskSummary:
        task = self.load(task_id)
        checkpoint = None
        has_checkpoint = False
        if checkpoint_store is not None and checkpoint_store.exists(task_id):
            checkpoint = checkpoint_store.load(task_id)
            has_checkpoint = True
        artifacts = artifact_store.list_artifacts(task_id) if artifact_store else []
        events = event_store.list(task_id) if event_store else []
        return TaskSummary(
            task_id=task.task_id,
            title=task.metadata.get("title") or task.task_id,
            status=task.status,
            current_stage=task.current_stage,
            updated_at=checkpoint.updated_at if checkpoint else task.metadata.get("updated_at"),
            has_checkpoint=has_checkpoint,
            artifact_count=len(artifacts),
            event_count=len(events),
        )

    def list_summaries(
        self,
        artifact_store=None,
        event_store=None,
        checkpoint_store=None,
    ) -> list[TaskSummary]:
        return [
            self.summary(
                task.task_id,
                artifact_store=artifact_store,
                event_store=event_store,
                checkpoint_store=checkpoint_store,
            )
            for task in self.list()
        ]

    def _task_dir(self, task_id: str) -> Path:
        return self.root / task_id

    def _task_path(self, task_id: str) -> Path:
        return self._task_dir(task_id) / "task.json"

    @staticmethod
    def _validate_id(value: str, field_name: str) -> None:
        if not value or any(part in value for part in ("/", "\\", "..")):
            raise ValueError(f"{field_name} must be a simple identifier")
