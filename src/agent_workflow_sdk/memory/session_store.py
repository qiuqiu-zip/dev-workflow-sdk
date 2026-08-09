from __future__ import annotations

import json
from pathlib import Path

from agent_workflow_sdk.core.errors import SessionStoreError as BaseSessionStoreError
from agent_workflow_sdk.core.models import RoleSession


class SessionStoreError(BaseSessionStoreError):
    pass


class RoleSessionMismatch(SessionStoreError):
    pass


class FileSessionStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def save(self, session: RoleSession) -> RoleSession:
        self._validate_id(session.task_id, "task_id")
        self._validate_id(session.role_id, "role_id")
        session_dir = self._session_dir(session.task_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        self._session_path(session.task_id, session.role_id).write_text(
            json.dumps(session.to_dict(), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return session

    def load(self, task_id: str, role_id: str) -> RoleSession:
        self._validate_id(task_id, "task_id")
        self._validate_id(role_id, "role_id")
        data = json.loads(
            self._session_path(task_id, role_id).read_text(encoding="utf-8")
        )
        session = RoleSession.from_dict(data)
        if session.task_id != task_id:
            raise RoleSessionMismatch(
                f"role session belongs to {session.task_id!r}, not {task_id!r}"
            )
        if session.role_id != role_id:
            raise RoleSessionMismatch(
                f"role session id is {session.role_id!r}, not {role_id!r}"
            )
        return session

    def exists(self, task_id: str, role_id: str) -> bool:
        self._validate_id(task_id, "task_id")
        self._validate_id(role_id, "role_id")
        return self._session_path(task_id, role_id).exists()

    def list(self, task_id: str) -> list[RoleSession]:
        self._validate_id(task_id, "task_id")
        session_dir = self._session_dir(task_id)
        if not session_dir.exists():
            return []
        return [self.load(task_id, path.stem) for path in sorted(session_dir.glob("*.json"))]

    def find_by_role(self, task_id: str, role: str) -> list[RoleSession]:
        return [session for session in self.list(task_id) if session.role == role]

    def _session_dir(self, task_id: str) -> Path:
        return self.root / task_id / "sessions"

    def _session_path(self, task_id: str, role_id: str) -> Path:
        return self._session_dir(task_id) / f"{role_id}.json"

    @staticmethod
    def _validate_id(value: str, field_name: str) -> None:
        if not value or any(part in value for part in ("/", "\\", "..")):
            raise ValueError(f"{field_name} must be a simple identifier")
