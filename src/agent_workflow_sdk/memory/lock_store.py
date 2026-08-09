from __future__ import annotations

import json
import os
import ctypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_workflow_sdk.core.errors import TaskLockError as BaseTaskLockError


class TaskLockError(BaseTaskLockError):
    pass


class TaskLockAlreadyExists(TaskLockError):
    pass


class TaskLockNotFound(TaskLockError):
    pass


class TaskLockOwnerMismatch(TaskLockError):
    pass


@dataclass(slots=True)
class FileTaskLock:
    store: "FileTaskLockStore"
    task_id: str
    owner: str

    def release(self) -> None:
        self.store.release(self.task_id, owner=self.owner)

    def __enter__(self) -> "FileTaskLock":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


@dataclass(slots=True)
class TaskLockInfo:
    task_id: str
    owner: str
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "owner": self.owner,
            "created_at": self.created_at,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskLockInfo":
        return cls(
            task_id=data["task_id"],
            owner=data["owner"],
            created_at=data.get("created_at")
            or datetime.now(timezone.utc).isoformat(),
            metadata=dict(data.get("metadata", {})),
        )


class FileTaskLockStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def acquire(
        self,
        task_id: str,
        owner: str = "workflow-engine",
        metadata: dict[str, Any] | None = None,
    ) -> FileTaskLock:
        self._validate_id(task_id, "task_id")
        self._validate_id(owner, "owner")
        task_dir = self._task_dir(task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        lock_info = TaskLockInfo(
            task_id=task_id,
            owner=owner,
            metadata=metadata or {},
        )
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(self._lock_path(task_id), flags)
        except FileExistsError as exc:
            raise TaskLockAlreadyExists(f"task {task_id!r} is already locked") from exc
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(lock_info.to_dict(), handle, indent=2, sort_keys=True)
        return FileTaskLock(store=self, task_id=task_id, owner=owner)

    def release(self, task_id: str, owner: str | None = None) -> None:
        info = self.load(task_id)
        if owner is not None and info.owner != owner:
            raise TaskLockOwnerMismatch(
                f"task {task_id!r} lock belongs to {info.owner!r}, not {owner!r}"
            )
        self._lock_path(task_id).unlink()

    def is_locked(self, task_id: str) -> bool:
        self._validate_id(task_id, "task_id")
        return self._lock_path(task_id).exists()

    def recover_stale(self, task_id: str) -> bool:
        info = self.load(task_id)
        owner_pid = info.metadata.get("owner_pid")
        if not isinstance(owner_pid, int) or self._pid_alive(owner_pid):
            return False
        self._lock_path(task_id).unlink()
        return True

    def load(self, task_id: str) -> TaskLockInfo:
        self._validate_id(task_id, "task_id")
        path = self._lock_path(task_id)
        if not path.exists():
            raise TaskLockNotFound(f"task {task_id!r} is not locked")
        info = TaskLockInfo.from_dict(json.loads(path.read_text(encoding="utf-8")))
        if info.task_id != task_id:
            raise TaskLockError(
                f"lock belongs to task {info.task_id!r}, not {task_id!r}"
            )
        return info

    def _task_dir(self, task_id: str) -> Path:
        return self.root / task_id

    def _lock_path(self, task_id: str) -> Path:
        return self._task_dir(task_id) / "task.lock"

    @staticmethod
    def _validate_id(value: str, field_name: str) -> None:
        if not value or any(part in value for part in ("/", "\\", "..")):
            raise ValueError(f"{field_name} must be a simple identifier")

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            return FileTaskLockStore._windows_pid_alive(pid)
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    @staticmethod
    def _windows_pid_alive(pid: int) -> bool:
        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(
            process_query_limited_information,
            False,
            pid,
        )
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
