import pytest
import os

from agent_workflow_sdk.memory.lock_store import (
    FileTaskLockStore,
    TaskLockAlreadyExists,
    TaskLockNotFound,
)
from tests.helpers import workspace_temp_dir


def test_file_task_lock_acquire_release_and_is_locked():
    with workspace_temp_dir() as temp_dir:
        store = FileTaskLockStore(temp_dir)

        lock = store.acquire("task-a", owner="owner-a")

        assert store.is_locked("task-a") is True
        assert store.load("task-a").owner == "owner-a"

        lock.release()
        assert store.is_locked("task-a") is False


def test_file_task_lock_second_acquire_fails():
    with workspace_temp_dir() as temp_dir:
        store = FileTaskLockStore(temp_dir)
        store.acquire("task-a", owner="owner-a")

        with pytest.raises(TaskLockAlreadyExists, match="already locked"):
            store.acquire("task-a", owner="owner-b")


def test_file_task_lock_release_missing_is_clear():
    with workspace_temp_dir() as temp_dir:
        with pytest.raises(TaskLockNotFound, match="not locked"):
            FileTaskLockStore(temp_dir).release("task-a")


def test_file_task_lock_context_manager_releases():
    with workspace_temp_dir() as temp_dir:
        store = FileTaskLockStore(temp_dir)

        with store.acquire("task-a", owner="owner-a"):
            assert store.is_locked("task-a") is True

        assert store.is_locked("task-a") is False


def test_file_task_lock_recovers_dead_owner_pid_only():
    with workspace_temp_dir() as temp_dir:
        store = FileTaskLockStore(temp_dir)
        store.acquire("task-a", owner="owner-a", metadata={"owner_pid": 99999999})

        assert store.recover_stale("task-a") is True
        assert store.is_locked("task-a") is False

        store.acquire("task-b", owner="owner-b", metadata={"owner_pid": os.getpid()})
        assert store.recover_stale("task-b") is False
        assert store.is_locked("task-b") is True
