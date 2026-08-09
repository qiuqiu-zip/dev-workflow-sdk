from __future__ import annotations

import json
from pathlib import Path

from agent_workflow_sdk.core.errors import CheckpointStoreError as BaseCheckpointStoreError
from agent_workflow_sdk.core.models import TaskCheckpoint


class CheckpointStoreError(BaseCheckpointStoreError):
    pass


class CheckpointNotFound(CheckpointStoreError):
    pass


class CheckpointTaskMismatch(CheckpointStoreError):
    pass


class FileCheckpointStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def save(self, checkpoint: TaskCheckpoint) -> TaskCheckpoint:
        self._validate_id(checkpoint.task_id, "task_id")
        task_dir = self._task_dir(checkpoint.task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        self._checkpoint_path(checkpoint.task_id).write_text(
            json.dumps(checkpoint.to_dict(), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return checkpoint

    def load(self, task_id: str) -> TaskCheckpoint:
        self._validate_id(task_id, "task_id")
        path = self._checkpoint_path(task_id)
        if not path.exists():
            raise CheckpointNotFound(f"checkpoint for task {task_id!r} was not found")
        data = json.loads(path.read_text(encoding="utf-8"))
        checkpoint = TaskCheckpoint.from_dict(data)
        if checkpoint.task_id != task_id:
            raise CheckpointTaskMismatch(
                f"checkpoint belongs to {checkpoint.task_id!r}, not {task_id!r}"
            )
        return checkpoint

    def exists(self, task_id: str) -> bool:
        self._validate_id(task_id, "task_id")
        return self._checkpoint_path(task_id).exists()

    def delete(self, task_id: str) -> None:
        self._validate_id(task_id, "task_id")
        path = self._checkpoint_path(task_id)
        if not path.exists():
            raise CheckpointNotFound(f"checkpoint for task {task_id!r} was not found")
        path.unlink()

    def _task_dir(self, task_id: str) -> Path:
        return self.root / task_id

    def _checkpoint_path(self, task_id: str) -> Path:
        return self._task_dir(task_id) / "checkpoint.json"

    @staticmethod
    def _validate_id(value: str, field_name: str) -> None:
        if not value or any(part in value for part in ("/", "\\", "..")):
            raise ValueError(f"{field_name} must be a simple identifier")
