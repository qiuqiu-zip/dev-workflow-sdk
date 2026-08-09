import json

import pytest

from agent_workflow_sdk import FileSessionStore, RoleSession
from agent_workflow_sdk.memory.session_store import RoleSessionMismatch
from tests.helpers import workspace_temp_dir


def test_file_session_store_saves_loads_lists_and_finds_by_role():
    with workspace_temp_dir() as temp_dir:
        store = FileSessionStore(temp_dir)
        planner = RoleSession(
            task_id="task-a",
            role_id="planner-1",
            role="planner",
            runner="mock",
        )
        reviewer = RoleSession(
            task_id="task-a",
            role_id="reviewer-1",
            role="reviewer",
            runner="mock",
        )

        store.save(planner)
        store.save(reviewer)

        assert store.exists("task-a", "planner-1")
        assert store.load("task-a", "planner-1").to_dict() == planner.to_dict()
        assert [session.role_id for session in store.list("task-a")] == [
            "planner-1",
            "reviewer-1",
        ]
        assert [session.role_id for session in store.find_by_role("task-a", "planner")] == [
            "planner-1"
        ]


def test_file_session_store_rejects_cross_task_role_session():
    with workspace_temp_dir() as temp_dir:
        store = FileSessionStore(temp_dir)
        session_dir = temp_dir / "task-b" / "sessions"
        session_dir.mkdir(parents=True)
        wrong = RoleSession(
            task_id="task-a",
            role_id="planner-1",
            role="planner",
            runner="mock",
        )
        (session_dir / "planner-1.json").write_text(
            json.dumps(wrong.to_dict()),
            encoding="utf-8",
        )

        with pytest.raises(RoleSessionMismatch):
            store.load("task-b", "planner-1")
