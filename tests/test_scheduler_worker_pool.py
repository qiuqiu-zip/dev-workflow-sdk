from __future__ import annotations

import threading
import time
import json
import sys
import hashlib
import os
import subprocess
import pytest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_workflow_sdk import (
    Artifact,
    ContextPackage,
    FileArtifactStore,
    FileTaskLockStore,
    FileTaskStore,
    RunEvent,
    SchedulerConfig,
    StageResult,
    StageResultStatus,
    TaskCheckpoint,
    TaskSession,
    TaskStatus,
    WorkflowScheduler,
)
from agent_workflow_sdk.validation.artifact_schema import default_artifact_schema_registry
from agent_workflow_sdk.scheduler import (
    FilePersistentTaskQueue,
    WorkerProcessRegistry,
    WorkerSubmissionFence,
    _GuardedEventStore,
    _GuardedTaskLockStore,
    _registry_checksum,
)
from agent_workflow_sdk.cli import main
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.registry import RunnerRegistry
from agent_workflow_sdk.runners.integration_pipeline_runner import (
    IntegrationApprovalValidationRunner,
    IntegrationExecutorRunner,
    IntegrationPostValidationRunner,
    IntegrationRevalidationCheckRunner,
    _verify_scheduler_lease,
    _write_authorization_state,
    register_integration_pipeline_runners,
)
from tests.helpers import workspace_temp_dir


def _workspace_sha256(workspace) -> str:
    entries = []
    for path in sorted(workspace.rglob("*")):
        if path.is_file():
            entries.append(
                {
                    "path": path.relative_to(workspace).as_posix(),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
            )
    return hashlib.sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _changed_files_against_baseline(baseline, workspace) -> list[str]:
    changed = []
    for path in sorted(workspace.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(workspace).as_posix()
        baseline_path = baseline / relative
        if not baseline_path.exists() or hashlib.sha256(
            path.read_bytes()
        ).hexdigest() != hashlib.sha256(baseline_path.read_bytes()).hexdigest():
            changed.append(relative)
    return changed


def _patch_sha256_against_baseline(baseline, workspace, changed_files) -> str:
    entries = []
    for relative in sorted(changed_files):
        before_path = baseline / relative
        after_path = workspace / relative
        entries.append(
            {
                "path": relative,
                "before_sha256": (
                    hashlib.sha256(before_path.read_bytes()).hexdigest()
                    if before_path.exists()
                    else ""
                ),
                "after_sha256": (
                    hashlib.sha256(after_path.read_bytes()).hexdigest()
                    if after_path.exists()
                    else ""
                ),
            }
        )
    return hashlib.sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _write_reserved_authorization_store(root, task_id: str, authorization_id: str = "auth") -> None:
    auth_dir = root / "_scheduler" / "authorizations" / task_id
    auth_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "authorization_id": authorization_id,
        "task_id": task_id,
        "state": "reserved",
        "generation": 1,
        "scope_sha256": "scope",
        "baseline_sha": "baseline",
        "approved_patch_sha256": "patch-sha",
        "conflict_report_sha256": "",
        "integration_workspace": "",
    }
    record["record_sha256"] = hashlib.sha256(
        json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    (auth_dir / f"{authorization_id}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def _authorization_store_file(root: Path, task_id: str = "lease-task", authorization_id: str = "auth") -> Path:
    return root / "_scheduler" / "authorizations" / task_id / f"{authorization_id}.json"


def _integration_scope_hash(baseline_sha, overlapping_files, left_patch, right_patch) -> str:
    payload = {
        "baseline_sha": baseline_sha,
        "overlapping_files": sorted(overlapping_files),
        "left_patch_sha256": left_patch,
        "right_patch_sha256": right_patch,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


class RecordingRunner(BaseRunner):
    def __init__(
        self,
        *,
        delay: float = 0.02,
        needs_human_tasks: set[str] | None = None,
        failed_tasks: set[str] | None = None,
    ) -> None:
        self.delay = delay
        self.needs_human_tasks = needs_human_tasks or set()
        self.failed_tasks = failed_tasks or set()
        self.calls: list[str] = []
        self._active = 0
        self.peak_active = 0
        self._mutex = threading.Lock()

    def run(self, context: ContextPackage) -> StageResult:
        with self._mutex:
            self.calls.append(context.task_id)
            self._active += 1
            self.peak_active = max(self.peak_active, self._active)
        try:
            time.sleep(self.delay)
            if context.task_id in self.failed_tasks:
                raise RuntimeError(f"boom {context.task_id}")
            if context.task_id in self.needs_human_tasks:
                return StageResult(
                    task_id=context.task_id,
                    stage_id=context.stage_id,
                    status=StageResultStatus.NEEDS_HUMAN,
                    message="waiting for human",
                )
            return StageResult(
                task_id=context.task_id,
                stage_id=context.stage_id,
                status=StageResultStatus.SUCCESS,
                artifacts=[
                    Artifact(
                        task_id=context.task_id,
                        artifact_id=f"{context.stage_id}-result",
                        stage_id=context.stage_id,
                        name="result",
                        kind="mock",
                        content={"task_id": context.task_id},
                    )
                ],
                message="ok",
            )
        finally:
            with self._mutex:
                self._active -= 1


class BlockingRegistryRunner(BaseRunner):
    def __init__(self, root: Path, ready: threading.Event, release: threading.Event) -> None:
        self.root = root
        self.ready = ready
        self.release = release

    def run(self, context: ContextPackage) -> StageResult:
        claim = context.metadata["task"]["scheduler_claim"]
        WorkerProcessRegistry(self.root).register_running(
            task_id=context.task_id,
            worker_id=str(claim["worker_id"]),
            worker_instance_id=str(claim["worker_instance_id"]),
            attempt_id=str(claim["attempt_id"]),
            pid=os.getpid(),
            server_instance_id="server-test",
            lease_generation=int(claim["lease_generation"]),
            queue_generation=int(claim["queue_generation"]),
            argv=[sys.executable, "-m", "pytest"],
        )
        self.ready.set()
        self.release.wait(timeout=5)
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[
                Artifact(
                    task_id=context.task_id,
                    artifact_id="result",
                    stage_id=context.stage_id,
                    name="result",
                    kind="mock",
                    content={"worker": claim["worker_id"]},
                )
            ],
            message="late ok",
        )


def _workflow(resource: str = "model_call") -> dict:
    return {
        "workflow_id": "scheduled",
        "entry": "work",
        "stages": {
            "work": {
                "role": "worker",
                "runner": "record",
                "metadata": {"resource": resource},
                "outputs": ["result"],
                "on": {
                    "success": "done",
                    "needs_human": "human_wait",
                    "failed": "failed",
                },
            },
            "human_wait": {"terminal": True, "status": "needs_human"},
            "failed": {"terminal": True, "status": "failed"},
            "done": {"terminal": True},
        },
    }


def test_worker_pool_runs_three_tasks_but_limits_model_calls_to_two():
    with workspace_temp_dir() as temp_dir:
        runner = RecordingRunner(delay=0.15)
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": runner},
            config=SchedulerConfig(max_active_tasks=3, max_model_calls=2),
        )
        for task_id in ("task-a", "task-b", "task-c"):
            assert scheduler.enqueue_task(
                TaskSession(task_id=task_id, current_stage="work")
            )

        report = scheduler.run_until_idle()

        assert report.tasks_completed == 3
        assert report.peak_active_tasks == 3
        assert report.max_observed_model_calls == 2
        assert report.model_call_waits == 1
        assert runner.peak_active == 2
        assert {
            scheduler.task_store.load(task_id).status
            for task_id in ("task-a", "task-b", "task-c")
        } == {TaskStatus.COMPLETED}


def test_duplicate_delivery_is_idempotent_and_does_not_replay_runner():
    with workspace_temp_dir() as temp_dir:
        runner = RecordingRunner()
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": runner},
        )
        task = TaskSession(task_id="task-a", current_stage="work")

        assert scheduler.enqueue_task(task, dedupe_key="same-message")
        assert not scheduler.enqueue_task(task, dedupe_key="same-message")
        report = scheduler.run_until_idle()

        assert report.tasks_completed == 1
        assert runner.calls == ["task-a"]
        assert len(scheduler.queue.list_records()) == 1
        assert scheduler.event_store.query("task-a", event_type="enqueued")
        assert scheduler.event_store.query(
            "task-a",
            event_type="duplicate_delivery_ignored",
        )


def test_waiting_task_releases_worker_and_does_not_block_other_tasks():
    with workspace_temp_dir() as temp_dir:
        runner = RecordingRunner(needs_human_tasks={"task-a"})
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": runner},
            config=SchedulerConfig(max_active_tasks=2),
        )
        scheduler.enqueue_task(TaskSession(task_id="task-a", current_stage="work"))
        scheduler.enqueue_task(TaskSession(task_id="task-b", current_stage="work"))

        report = scheduler.run_until_idle()

        assert report.tasks_waiting == 1
        assert report.tasks_completed == 1
        assert scheduler.task_store.load("task-a").status is TaskStatus.NEEDS_HUMAN
        assert scheduler.task_store.load("task-b").status is TaskStatus.COMPLETED
        assert scheduler.event_store.query("task-a", event_type="waiting_human")
        assert scheduler.event_store.query("task-a", event_type="lease_released")


def test_waiting_task_releases_worker_for_next_batch_reassignment():
    with workspace_temp_dir() as temp_dir:
        runner = RecordingRunner(needs_human_tasks={"task-a"})
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": runner},
            config=SchedulerConfig(max_active_tasks=1),
        )
        scheduler.enqueue_task(
            TaskSession(task_id="task-a", current_stage="work"),
            priority=2,
        )
        scheduler.enqueue_task(
            TaskSession(task_id="task-b", current_stage="work"),
            priority=1,
        )

        report = scheduler.run_until_idle(owner="worker-one")

        assert report.tasks_waiting == 1
        assert report.tasks_completed == 1
        reassigned = scheduler.event_store.query(
            "task-b",
            event_type="worker_reassigned",
        )
        assert reassigned
        assert reassigned[0].metadata["worker_id"] == "worker-one"


def test_failure_isolated_to_one_task():
    with workspace_temp_dir() as temp_dir:
        runner = RecordingRunner(failed_tasks={"task-a"})
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": runner},
            config=SchedulerConfig(max_active_tasks=2),
        )
        scheduler.enqueue_task(TaskSession(task_id="task-a", current_stage="work"))
        scheduler.enqueue_task(TaskSession(task_id="task-b", current_stage="work"))

        report = scheduler.run_until_idle()

        assert report.tasks_failed == 1
        assert report.tasks_completed == 1
        assert scheduler.task_store.load("task-a").status is TaskStatus.FAILED
        assert scheduler.task_store.load("task-b").status is TaskStatus.COMPLETED
        assert scheduler.event_store.query("task-a", event_type="worker_failed")
        assert scheduler.event_store.query("task-a", event_type="lease_released")


def test_expired_lease_recovers_after_scheduler_restart():
    with workspace_temp_dir() as temp_dir:
        runner = RecordingRunner()
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": runner},
            config=SchedulerConfig(lease_seconds=1),
        )
        scheduler.enqueue_task(TaskSession(task_id="task-a", current_stage="work"))
        claimed = scheduler.queue.claim_next(owner="dead-worker", lease_seconds=-1)
        assert claimed is not None

        report = scheduler.run_until_idle(owner="new-worker")

        assert report.tasks_completed == 1
        assert report.recovered_leases == ["task-a"]
        assert scheduler.event_store.query("task-a", event_type="lease_expired")
        assert scheduler.event_store.query("task-a", event_type="restart_recovered")
        assert scheduler.task_store.load("task-a").status is TaskStatus.COMPLETED


def test_serial_integration_key_prevents_same_project_claim_in_same_batch():
    with workspace_temp_dir() as temp_dir:
        runner = RecordingRunner(delay=0.03)
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(resource="validation_process"),
            runners={"record": runner},
            config=SchedulerConfig(max_active_tasks=3),
        )
        scheduler.enqueue_task(
            TaskSession(task_id="task-a", current_stage="work"),
            project_key="common-park",
            integration_serial=True,
        )
        scheduler.enqueue_task(
            TaskSession(task_id="task-b", current_stage="work"),
            project_key="common-park",
            integration_serial=True,
        )

        report = scheduler.run_until_idle()

        assert report.tasks_completed == 2
        assert report.peak_active_tasks == 1


def test_queue_claim_is_atomic_across_queue_instances():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        scheduler.enqueue_task(TaskSession(task_id="task-a", current_stage="work"))
        queue_a = FilePersistentTaskQueue(temp_dir)
        queue_b = FilePersistentTaskQueue(temp_dir)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(
                    lambda queue: queue.claim_next(owner="worker", lease_seconds=60),
                    [queue_a, queue_b],
                )
            )

        claimed = [record for record in results if record is not None]
        assert len(claimed) == 1
        assert claimed[0].task_id == "task-a"
        assert queue_a.list_records()[0].status == "running"


def test_heartbeat_extends_only_matching_lease_generation():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        scheduler.enqueue_task(TaskSession(task_id="task-a", current_stage="work"))
        claim = scheduler.queue.claim_next(owner="worker-a", lease_seconds=1)
        assert claim is not None
        first_expiry = claim.lease_expires_at

        assert scheduler.queue.heartbeat(
            "task-a",
            owner="worker-a",
            lease_generation=claim.lease_generation,
            lease_seconds=60,
        )
        assert not scheduler.queue.heartbeat(
            "task-a",
            owner="worker-b",
            lease_generation=claim.lease_generation,
            lease_seconds=60,
        )
        assert scheduler.queue.list_records()[0].lease_expires_at > first_expiry


def test_running_task_emits_scheduler_heartbeat_events():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner(delay=1.2)},
            config=SchedulerConfig(
                max_active_tasks=1,
                lease_seconds=5,
                heartbeat_interval_seconds=1,
            ),
        )
        scheduler.enqueue_task(TaskSession(task_id="task-a", current_stage="work"))

        report = scheduler.run_until_idle()
        events = scheduler.event_store.query("task-a", event_type="scheduler_heartbeat")

        assert report.tasks_completed == 1
        assert events


def test_late_commit_with_old_lease_generation_is_rejected():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        scheduler.enqueue_task(TaskSession(task_id="task-a", current_stage="work"))
        old_claim = scheduler.queue.claim_next(owner="worker-a", lease_seconds=1)
        assert old_claim is not None
        assert scheduler.queue.recover_expired_leases(now=time.time() + 2) == ["task-a"]
        new_claim = scheduler.queue.claim_next(owner="worker-b", lease_seconds=60)
        assert new_claim is not None

        try:
            scheduler.queue.mark(
                "task-a",
                "completed",
                owner="worker-a",
                lease_generation=old_claim.lease_generation,
            )
            raised = False
        except RuntimeError:
            raised = True

        assert raised is True
        record = scheduler.queue.list_records()[0]
        assert record.status == "running"
        assert record.lease_owner == "worker-b"


def test_real_scheduler_worker_submission_fence_rejects_stale_normal_path():
    with workspace_temp_dir() as temp_dir:
        ready = threading.Event()
        release = threading.Event()
        runner = BlockingRegistryRunner(temp_dir, ready, release)
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": runner},
            config=SchedulerConfig(lease_seconds=1, heartbeat_interval_seconds=30),
        )
        scheduler.enqueue_task(TaskSession(task_id="task-a", current_stage="work"))

        result: dict[str, SchedulerRunReport] = {}
        thread = threading.Thread(
            target=lambda: result.setdefault("report", scheduler.run_until_idle(owner="worker-a")),
            daemon=True,
        )
        thread.start()
        assert ready.wait(timeout=5)
        old_claim = scheduler.queue.list_records()[0]
        assert scheduler.queue.recover_expired_leases(now=old_claim.lease_expires_at + 1) == ["task-a"]
        new_claim = scheduler.queue.claim_next(owner="worker-b", lease_seconds=60)
        assert new_claim is not None

        release.set()
        thread.join(timeout=10)
        assert not thread.is_alive()

        record = scheduler.queue.list_records()[0]
        assert record.status == "running"
        assert record.lease_owner == "worker-b"
        assert record.lease_generation == new_claim.lease_generation
        assert not (temp_dir / "task-a" / "result.json").exists()
        assert not (temp_dir / "task-a" / "checkpoint.json").exists()
        stale_events = scheduler.event_store.query("task-a", event_type="stale_worker_submission_rejected")
        assert stale_events
        assert "lease_owner_mismatch" in stale_events[0].metadata["reasons"]
        assert scheduler.event_store.query("task-a", event_type="stale_worker_fenced")


def test_scheduler_worker_commit_holds_queue_lock_through_artifact_write():
    with workspace_temp_dir() as temp_dir:
        task = TaskSession(task_id="task-a", current_stage="work")
        task_store = FileTaskStore(temp_dir)
        queue = FilePersistentTaskQueue(temp_dir)
        task_store.create(task)
        queue.enqueue(task)
        old_claim = queue.claim_next(owner="worker-a", lease_seconds=1)
        assert old_claim is not None
        server_instance_id = "server-test"
        WorkerProcessRegistry(temp_dir).register_running(
            task_id=old_claim.task_id,
            worker_id=old_claim.lease_owner,
            worker_instance_id=str(old_claim.metadata["worker_instance_id"]),
            attempt_id=str(old_claim.metadata["attempt_id"]),
            pid=os.getpid(),
            server_instance_id=server_instance_id,
            lease_generation=old_claim.lease_generation,
            queue_generation=old_claim.generation,
        )
        claim_identity = {
            "task_id": old_claim.task_id,
            "worker_id": old_claim.lease_owner,
            "worker_instance_id": str(old_claim.metadata["worker_instance_id"]),
            "attempt_id": str(old_claim.metadata["attempt_id"]),
            "lease_generation": old_claim.lease_generation,
            "queue_generation": old_claim.generation,
            "lease_seconds": 1,
            "lease_expires_at": old_claim.lease_expires_at,
            "server_instance_id": server_instance_id,
        }
        fence = WorkerSubmissionFence(temp_dir)
        artifact_write_entered = threading.Event()
        release_artifact_write = threading.Event()
        recover_returned = threading.Event()
        recover_result: dict[str, list[str]] = {}

        def commit_artifact():
            with fence.current_claim_commit(claim_identity, submission_type="artifact_commit"):
                artifact_write_entered.set()
                assert release_artifact_write.wait(timeout=5)
                fence.artifact_store.write_artifact(
                    Artifact(
                        task_id="task-a",
                        artifact_id="work-result",
                        stage_id="work",
                        name="result",
                        kind="mock",
                        content={"ok": True},
                    )
                )

        def recover_expired_lease():
            recover_result["tasks"] = queue.recover_expired_leases(
                now=old_claim.lease_expires_at + 1
            )
            recover_returned.set()

        commit_thread = threading.Thread(target=commit_artifact, daemon=True)
        commit_thread.start()
        assert artifact_write_entered.wait(timeout=5)
        recover_thread = threading.Thread(target=recover_expired_lease, daemon=True)
        recover_thread.start()
        assert not recover_returned.wait(timeout=0.2)

        release_artifact_write.set()
        commit_thread.join(timeout=10)
        recover_thread.join(timeout=10)
        assert not commit_thread.is_alive()
        assert not recover_thread.is_alive()
        assert recover_result["tasks"] == ["task-a"]

        record = queue.list_records()[0]
        assert record.status == "queued"
        assert record.lease_owner == ""
        assert (temp_dir / "task-a" / "artifacts" / "work-result.json").exists()


def test_worker_fence_holds_registry_lock_through_artifact_write():
    with workspace_temp_dir() as temp_dir:
        task = TaskSession(task_id="task-a", current_stage="work")
        task_store = FileTaskStore(temp_dir)
        queue = FilePersistentTaskQueue(temp_dir)
        task_store.create(task)
        queue.enqueue(task)
        claim = queue.claim_next(owner="worker-a", lease_seconds=1)
        assert claim is not None
        server_instance_id = "server-test"
        WorkerProcessRegistry(temp_dir).register_running(
            task_id=claim.task_id,
            worker_id=claim.lease_owner,
            worker_instance_id=str(claim.metadata["worker_instance_id"]),
            attempt_id=str(claim.metadata["attempt_id"]),
            pid=os.getpid(),
            server_instance_id=server_instance_id,
            lease_generation=claim.lease_generation,
            queue_generation=claim.generation,
        )
        claim_identity = {
            "task_id": claim.task_id,
            "worker_id": claim.lease_owner,
            "worker_instance_id": str(claim.metadata["worker_instance_id"]),
            "attempt_id": str(claim.metadata["attempt_id"]),
            "lease_generation": claim.lease_generation,
            "queue_generation": claim.generation,
            "lease_seconds": 1,
            "lease_expires_at": claim.lease_expires_at,
            "server_instance_id": server_instance_id,
        }
        fence = WorkerSubmissionFence(temp_dir)
        entered = threading.Event()
        release = threading.Event()
        terminal_returned = threading.Event()

        def commit_artifact():
            with fence.current_claim_commit(claim_identity, submission_type="artifact_commit"):
                entered.set()
                assert release.wait(timeout=5)
                fence.artifact_store.write_artifact(
                    Artifact(
                        task_id=claim.task_id,
                        artifact_id="artifact-a",
                        stage_id="work",
                        name="artifact-a",
                        kind="mock",
                        content={"ok": True},
                    )
                )

        def mark_terminal():
            WorkerProcessRegistry(temp_dir).mark_terminal(
                str(claim.metadata["attempt_id"]),
                lifecycle_state="completed",
                exit_code=0,
                exit_reason="test",
            )
            terminal_returned.set()

        commit_thread = threading.Thread(target=commit_artifact, daemon=True)
        commit_thread.start()
        assert entered.wait(timeout=5)
        terminal_thread = threading.Thread(target=mark_terminal, daemon=True)
        terminal_thread.start()
        assert not terminal_returned.wait(timeout=0.2)
        release.set()
        commit_thread.join(timeout=10)
        terminal_thread.join(timeout=10)
        assert not commit_thread.is_alive()
        assert not terminal_thread.is_alive()
        assert (temp_dir / "task-a" / "artifacts" / "artifact-a.json").exists()


def test_stale_worker_fence_blocks_event_and_task_lock_side_effects():
    with workspace_temp_dir() as temp_dir:
        task = TaskSession(task_id="task-a", current_stage="work")
        task_store = FileTaskStore(temp_dir)
        queue = FilePersistentTaskQueue(temp_dir)
        task_store.create(task)
        queue.enqueue(task)
        old_claim = queue.claim_next(owner="worker-a", lease_seconds=1)
        assert old_claim is not None
        server_instance_id = "server-test"
        WorkerProcessRegistry(temp_dir).register_running(
            task_id=old_claim.task_id,
            worker_id=old_claim.lease_owner,
            worker_instance_id=str(old_claim.metadata["worker_instance_id"]),
            attempt_id=str(old_claim.metadata["attempt_id"]),
            pid=os.getpid(),
            server_instance_id=server_instance_id,
            lease_generation=old_claim.lease_generation,
            queue_generation=old_claim.generation,
        )
        claim_identity = {
            "task_id": old_claim.task_id,
            "worker_id": old_claim.lease_owner,
            "worker_instance_id": str(old_claim.metadata["worker_instance_id"]),
            "attempt_id": str(old_claim.metadata["attempt_id"]),
            "lease_generation": old_claim.lease_generation,
            "queue_generation": old_claim.generation,
            "lease_seconds": 1,
            "lease_expires_at": old_claim.lease_expires_at,
            "server_instance_id": server_instance_id,
        }
        assert queue.recover_expired_leases(now=old_claim.lease_expires_at + 1) == ["task-a"]
        new_claim = queue.claim_next(owner="worker-b", lease_seconds=60)
        assert new_claim is not None
        fence = WorkerSubmissionFence(temp_dir)
        guarded_events = _GuardedEventStore(FileEventStore(temp_dir), fence, claim_identity)
        guarded_locks = _GuardedTaskLockStore(FileTaskLockStore(temp_dir), fence, claim_identity)

        with pytest.raises(RuntimeError, match="stale_worker_submission_rejected"):
            guarded_events.append(
                RunEvent(
                    task_id="task-a",
                    stage_id="work",
                    stage_run_id="late",
                    event_type="stage_started",
                    message="late event",
                )
            )
        with pytest.raises(RuntimeError, match="stale_worker_submission_rejected"):
            guarded_locks.acquire("task-a", owner="worker-a-task-a")

        events = FileEventStore(temp_dir).list("task-a")
        assert [event.event_type for event in events].count("stage_started") == 0
        assert [event.event_type for event in events].count("stale_worker_submission_rejected") == 2
        assert not (temp_dir / "task-a" / "task.lock").exists()
        record = queue.list_records()[0]
        assert record.status == "running"
        assert record.lease_owner == "worker-b"
        assert record.lease_generation == new_claim.lease_generation


def _claimed_worker_fixture(temp_dir: Path):
    task = TaskSession(task_id="task-a", current_stage="work")
    task_store = FileTaskStore(temp_dir)
    queue = FilePersistentTaskQueue(temp_dir)
    task_store.create(task)
    queue.enqueue(task)
    claim = queue.claim_next(owner="worker-a", lease_seconds=1)
    assert claim is not None
    server_instance_id = "server-test"
    WorkerProcessRegistry(temp_dir).register_running(
        task_id=claim.task_id,
        worker_id=claim.lease_owner,
        worker_instance_id=str(claim.metadata["worker_instance_id"]),
        attempt_id=str(claim.metadata["attempt_id"]),
        pid=os.getpid(),
        server_instance_id=server_instance_id,
        lease_generation=claim.lease_generation,
        queue_generation=claim.generation,
    )
    claim_identity = {
        "task_id": claim.task_id,
        "worker_id": claim.lease_owner,
        "worker_instance_id": str(claim.metadata["worker_instance_id"]),
        "attempt_id": str(claim.metadata["attempt_id"]),
        "lease_generation": claim.lease_generation,
        "queue_generation": claim.generation,
        "lease_seconds": 1,
        "lease_expires_at": claim.lease_expires_at,
        "server_instance_id": server_instance_id,
    }
    return task, queue, claim, claim_identity


def test_worker_fence_rejects_expired_claim_before_commit_for_all_boundaries():
    with workspace_temp_dir() as temp_dir:
        task, queue, claim, claim_identity = _claimed_worker_fixture(temp_dir)
        with queue._mutex:
            with queue._file_lock():
                records = queue._load_unlocked()
                records[0].lease_expires_at = time.time() - 1
                queue._save_unlocked(records)
        fence = WorkerSubmissionFence(temp_dir)
        queue_before = (temp_dir / "_scheduler" / "queue.json").read_text(encoding="utf-8")
        attempts = [
            lambda: fence.submit_stage_result(task, **claim_identity),
            lambda: fence.save_checkpoint(
                TaskCheckpoint(
                    task_id="task-a",
                    workflow_id="scheduled",
                    current_stage="work",
                    status=TaskStatus.PENDING,
                ),
                **claim_identity,
            ),
            lambda: fence.write_artifact(
                Artifact(
                    task_id="task-a",
                    artifact_id="expired-artifact",
                    stage_id="work",
                    name="expired-artifact",
                    kind="mock",
                    content={"late": True},
                ),
                **claim_identity,
            ),
            lambda: _GuardedEventStore(FileEventStore(temp_dir), fence, claim_identity).append(
                RunEvent(
                    task_id="task-a",
                    stage_id="work",
                    stage_run_id="expired",
                    event_type="stage_started",
                    message="expired event",
                )
            ),
            lambda: _GuardedTaskLockStore(FileTaskLockStore(temp_dir), fence, claim_identity).acquire(
                "task-a",
                owner="worker-a-task-a",
            ),
            lambda: fence.mark_queue(status="completed", **claim_identity),
        ]
        for attempt in attempts:
            with pytest.raises(RuntimeError, match="lease_expired"):
                attempt()

        assert (temp_dir / "_scheduler" / "queue.json").read_text(encoding="utf-8") == queue_before
        assert not (temp_dir / "task-a" / "artifacts" / "expired-artifact.json").exists()
        assert not (temp_dir / "task-a" / "task.lock").exists()
        events = FileEventStore(temp_dir).list("task-a")
        rejection_events = [
            event for event in events if event.event_type == "stale_worker_submission_rejected"
        ]
        assert len(rejection_events) == len(attempts)
        assert all("lease_expired" in event.metadata["reasons"] for event in rejection_events)
        assert [event.event_type for event in events].count("stage_started") == 0


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        ("missing", "worker_registry_missing"),
        ("invalid_json", "worker_registry_json_invalid"),
        ("payload_checksum", "worker_registry_payload_checksum_mismatch"),
        ("terminal_record", "worker_registry_not_running"),
    ],
)
def test_worker_fence_registry_fail_closed_emits_single_rejection_event(mutation, expected_reason):
    with workspace_temp_dir() as temp_dir:
        _, queue, claim, claim_identity = _claimed_worker_fixture(temp_dir)
        registry_path = temp_dir / "_scheduler" / "child-process-registry.json"
        if mutation == "missing":
            registry_path.unlink()
        elif mutation == "invalid_json":
            registry_path.write_text("{not-json", encoding="utf-8")
        elif mutation == "payload_checksum":
            payload = json.loads(registry_path.read_text(encoding="utf-8"))
            payload["checksum"] = "bad"
            registry_path.write_text(json.dumps(payload), encoding="utf-8")
        elif mutation == "terminal_record":
            WorkerProcessRegistry(temp_dir).mark_terminal(
                str(claim.metadata["attempt_id"]),
                lifecycle_state="completed",
                exit_code=0,
                exit_reason="test",
            )
        queue_before = (temp_dir / "_scheduler" / "queue.json").read_text(encoding="utf-8")
        fence = WorkerSubmissionFence(temp_dir)

        with pytest.raises(RuntimeError, match="stale_worker_submission_rejected"):
            fence.write_artifact(
                Artifact(
                    task_id="task-a",
                    artifact_id=f"registry-{mutation}",
                    stage_id="work",
                    name=f"registry-{mutation}",
                    kind="mock",
                    content={"mutation": mutation},
                ),
                **claim_identity,
            )

        assert (temp_dir / "_scheduler" / "queue.json").read_text(encoding="utf-8") == queue_before
        assert not (temp_dir / "task-a" / "artifacts" / f"registry-{mutation}.json").exists()
        rejection_events = [
            event
            for event in FileEventStore(temp_dir).list("task-a")
            if event.event_type == "stale_worker_submission_rejected"
        ]
        assert len(rejection_events) == 1
        assert expected_reason in rejection_events[0].metadata["reasons"]
        if mutation != "terminal_record":
            assert rejection_events[0].metadata["registry_error"]


def test_worker_process_registry_concurrent_heartbeat_terminal_keeps_records_and_checksums():
    with workspace_temp_dir() as temp_dir:
        registry = WorkerProcessRegistry(temp_dir)
        registry.register_running(
            task_id="task-a",
            worker_id="worker-a",
            worker_instance_id="worker-a-instance",
            attempt_id="attempt-a",
            pid=os.getpid(),
            server_instance_id="server-test",
            lease_generation=1,
            queue_generation=1,
            argv=[sys.executable, "-m", "pytest"],
        )
        registry.register_running(
            task_id="task-b",
            worker_id="worker-b",
            worker_instance_id="worker-b-instance",
            attempt_id="attempt-b",
            pid=os.getpid(),
            server_instance_id="server-test",
            lease_generation=1,
            queue_generation=1,
            argv=[sys.executable, "-m", "pytest"],
        )

        with ThreadPoolExecutor(max_workers=2) as executor:
            heartbeat_future = executor.submit(registry.heartbeat, "attempt-a")
            terminal_future = executor.submit(
                registry.mark_terminal,
                "attempt-b",
                lifecycle_state="completed",
                exit_code=0,
                exit_reason="done",
            )
            heartbeat_future.result(timeout=5)
            terminal_future.result(timeout=5)

        payload = registry.read_payload()
        by_attempt = {record["attempt_id"]: record for record in payload["records"]}
        assert sorted(by_attempt) == ["attempt-a", "attempt-b"]
        assert by_attempt["attempt-a"]["lifecycle_state"] == "running"
        assert by_attempt["attempt-b"]["lifecycle_state"] == "completed"
        assert payload["checksum"] == _registry_checksum(payload)
        assert all(record["checksum"] == _registry_checksum(record) for record in payload["records"])

        broken = dict(payload)
        broken["checksum"] = "bad"
        registry.registry_path.write_text(json.dumps(broken), encoding="utf-8")
        with pytest.raises(RuntimeError, match="checksum mismatch"):
            registry.read_payload()


def test_queue_checksum_recovers_from_backup_without_dropping_tasks():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        scheduler.enqueue_task(TaskSession(task_id="task-a", current_stage="work"))
        scheduler.enqueue_task(TaskSession(task_id="task-b", current_stage="work"))

        scheduler.queue.queue_path.write_text("{ truncated", encoding="utf-8")
        recovered = FilePersistentTaskQueue(temp_dir).list_records()
        recovery = json.loads(
            (temp_dir / "_scheduler" / "queue-recovery.json").read_text(
                encoding="utf-8"
            )
        )

        assert {record.task_id for record in recovered} == {"task-a", "task-b"}
        assert recovery["status"] == "queue_corruption_recovered"
        assert recovery["recovered"] is True


def test_queue_corruption_without_backup_requires_explicit_repair():
    with workspace_temp_dir() as temp_dir:
        queue = FilePersistentTaskQueue(temp_dir)
        queue.queue_dir.mkdir(parents=True, exist_ok=True)
        queue.queue_path.write_text("{ truncated", encoding="utf-8")

        try:
            queue.list_records()
            raised = False
        except RuntimeError as exc:
            raised = "queue_corrupted repair_required" in str(exc)

        recovery = json.loads(queue.recovery_path.read_text(encoding="utf-8"))
        assert raised is True
        assert recovery["status"] == "queue_corruption_detected"
        assert recovery["recovered"] is False


def test_scheduler_cli_submit_status_and_run_product_entry(capsys):
    with workspace_temp_dir() as temp_dir:
        workflow_path = temp_dir / "scheduled-workflow.json"
        workflow_path.write_text(json.dumps(_workflow_for_cli()), encoding="utf-8")

        assert main(
            [
                "scheduler-submit",
                "--root",
                str(temp_dir),
                "--task-id",
                "task-a",
                "--stage",
                "work",
                "--dedupe-key",
                "task-a-message",
            ]
        ) == 0
        submit_output = capsys.readouterr().out
        assert "Created: true" in submit_output

        assert main(["scheduler-status", "--root", str(temp_dir)]) == 0
        status_output = capsys.readouterr().out
        assert "task-a: queued" in status_output

        assert main(
            [
                "scheduler-run",
                "--root",
                str(temp_dir),
                "--workflow",
                str(workflow_path),
                "--max-active-tasks",
                "3",
                "--max-model-calls",
                "2",
            ]
        ) == 0
        run_output = capsys.readouterr().out
        assert "Completed: 1" in run_output


def test_scheduler_cli_run_can_register_real_codex_profile(capsys, monkeypatch):
    created = []

    class FakeExecutor:
        def __init__(self, **kwargs):
            created.append(kwargs)

        def __call__(self, prompt, context):
            return '{"files": ["src/x.py"], "findings": ["scheduler codex ok"]}'

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )
    with workspace_temp_dir() as temp_dir:
        workflow_path = temp_dir / "scheduled-codex-workflow.json"
        workflow_path.write_text(
            json.dumps(
                {
                    "workflow_id": "scheduled-codex",
                    "entry": "investigate",
                    "stages": {
                        "investigate": {
                            "role": "investigator",
                            "runner": "codex_readonly",
                            "sandbox": "read_only",
                            "requires_external_api": True,
                            "metadata": {"resource": "model_call"},
                            "outputs": ["code_investigation"],
                            "on": {"success": "done"},
                        },
                        "done": {"terminal": True},
                    },
                }
            ),
            encoding="utf-8",
        )

        assert main(
            [
                "scheduler-submit",
                "--root",
                str(temp_dir),
                "--task-id",
                "task-codex",
                "--stage",
                "investigate",
                "--requirement-summary",
                "Ask 1-2 clarification questions for a small scheduler smoke task.",
            ]
        ) == 0
        capsys.readouterr()

        assert main(
            [
                "scheduler-run",
                "--root",
                str(temp_dir),
                "--workflow",
                str(workflow_path),
                "--use-python-sdk",
                "--allow-external-api",
                "--confirm-real-codex-call",
                "--model",
                "gpt-5.3-codex-spark",
                "--reasoning-effort",
                "low",
                "--disable-web-search",
            ]
        ) == 0
        artifact_path = temp_dir / "task-codex" / "artifacts" / "requirement_snapshot.json"
        assert artifact_path.exists()

    assert "Completed: 1" in capsys.readouterr().out
    assert created[0]["model"] == "gpt-5.3-codex-spark"
    assert created[0]["reasoning_effort"] == "low"
    assert created[0]["thread_config"]["web_search"] == "disabled"
    assert created[0]["codex_config_overrides"]["web_search"] == "disabled"


def test_scheduler_cli_run_can_execute_codex_clarification_runner(capsys, monkeypatch):
    created = []

    class FakeExecutor:
        def __init__(self, **kwargs):
            created.append(kwargs)

        def __call__(self, prompt, context):
            assert "1-2 clarification questions" in prompt
            return '{"open_questions": ["What is the target user?", "What is the acceptance check?"]}'

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )
    with workspace_temp_dir() as temp_dir:
        workflow_path = temp_dir / "scheduled-clarification-workflow.json"
        workflow_path.write_text(
            json.dumps(
                {
                    "workflow_id": "scheduled-clarification",
                    "entry": "clarify",
                    "stages": {
                        "clarify": {
                            "role": "investigator",
                            "runner": "codex_clarification",
                            "sandbox": "read_only",
                            "requires_external_api": True,
                            "backend": "codex_sdk",
                            "backend_role": "actor",
                            "backend_input_policy": "artifact_only",
                            "backend_capabilities_required": ["external_api"],
                            "metadata": {"resource": "model_call"},
                            "outputs": ["pm_intake"],
                            "allowed_artifact_schemas": ["pm_intake"],
                            "on": {"success": "done"},
                        },
                        "done": {"terminal": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        assert main(
            [
                "scheduler-submit",
                "--root",
                str(temp_dir),
                "--task-id",
                "task-clarify",
                "--stage",
                "clarify",
                "--requirement-summary",
                "Small PM clarification smoke.",
            ]
        ) == 0
        capsys.readouterr()

        assert main(
            [
                "scheduler-run",
                "--root",
                str(temp_dir),
                "--workflow",
                str(workflow_path),
                "--use-python-sdk",
                "--allow-external-api",
                "--confirm-real-codex-call",
                "--model",
                "gpt-5.3-codex-spark",
                "--reasoning-effort",
                "low",
                "--disable-web-search",
            ]
        ) == 0
        artifact = json.loads(
            (temp_dir / "task-clarify" / "artifacts" / "clarify-pm_intake.json").read_text(
                encoding="utf-8"
            )
        )

    assert "Completed: 1" in capsys.readouterr().out
    assert artifact["content"]["open_questions"] == [
        "What is the target user?",
        "What is the acceptance check?",
    ]
    clarification = next(item for item in created if "base_instructions" in item)
    assert clarification["base_instructions"].startswith("Answer as a product manager")
    assert clarification["thread_config"]["web_search"] == "disabled"


def test_scheduler_cli_run_can_execute_command_validation_runner(capsys):
    with workspace_temp_dir() as temp_dir:
        workflow_path = temp_dir / "scheduled-validation-workflow.json"
        workflow_path.write_text(
            json.dumps(
                {
                    "workflow_id": "scheduled-validation",
                    "entry": "validate",
                    "stages": {
                        "validate": {
                            "role": "validator",
                            "runner": "command_validation",
                            "sandbox": "local_validation",
                            "metadata": {
                                "resource": "validation_process",
                                "command": [
                                    sys.executable,
                                    "-c",
                                    "print('validation ok')",
                                ],
                                "cwd": str(temp_dir),
                                "timeout_seconds": 30,
                            },
                            "outputs": ["local_validation_result"],
                            "on": {"success": "done", "failed": "failed"},
                        },
                        "done": {"terminal": True},
                        "failed": {"terminal": True, "status": "failed"},
                    },
                }
            ),
            encoding="utf-8",
        )
        assert main(
            [
                "scheduler-submit",
                "--root",
                str(temp_dir),
                "--task-id",
                "task-validation",
                "--stage",
                "validate",
            ]
        ) == 0
        capsys.readouterr()

        assert main(
            [
                "scheduler-run",
                "--root",
                str(temp_dir),
                "--workflow",
                str(workflow_path),
                "--max-validation-processes",
                "1",
            ]
        ) == 0
        artifact = json.loads(
            (
                temp_dir
                / "task-validation"
                / "artifacts"
                / "validate-local_validation_result.json"
            ).read_text(encoding="utf-8")
        )
        acquired = FileEventStore(temp_dir).query(
            "task-validation",
            event_type="scheduler_resource_acquired",
        )

    assert "Completed: 1" in capsys.readouterr().out
    assert artifact["content"]["exit_code"] == 0
    assert artifact["content"]["pid"]
    assert artifact["content"]["result"] == "passed"
    assert acquired[0].metadata["resource"] == "validation_process"


def test_scheduler_cli_run_can_detect_integration_conflict_and_invalidate_approval(
    capsys,
):
    with workspace_temp_dir() as temp_dir:
        baseline = temp_dir / "baseline-common-park"
        left_workspace = temp_dir / "common-park-left"
        right_workspace = temp_dir / "common-park-right"
        for workspace in (baseline, left_workspace, right_workspace):
            (workspace / "src/app").mkdir(parents=True)
        (baseline / "src/app/config.ts").write_text(
            "export const mode = 'base';\n",
            encoding="utf-8",
        )
        (left_workspace / "src/app/config.ts").write_text(
            "export const mode = 'left';\n",
            encoding="utf-8",
        )
        (right_workspace / "src/app/config.ts").write_text(
            "export const mode = 'right';\n",
            encoding="utf-8",
        )
        baseline_sha = _workspace_sha256(baseline)
        approval_store_dir = temp_dir / "approval-store"
        approval_artifact = temp_dir / "approval.json"
        approval_artifact.write_text(
            json.dumps(
                {
                    "content": {
                        "approval_id": "approval-before-conflict",
                        "baseline_sha": baseline_sha,
                        "scope_sha256": "old-approval-scope",
                    }
                }
            ),
            encoding="utf-8",
        )
        authorization_artifact = temp_dir / "authorization.json"
        authorization_artifact.write_text(
            json.dumps(
                {
                    "content": {
                        "authorization_id": "authorization-before-conflict",
                        "baseline_sha": baseline_sha,
                        "scope_sha256": "old-authorization-scope",
                    }
                }
            ),
            encoding="utf-8",
        )
        workflow_path = temp_dir / "scheduled-integration-workflow.json"
        workflow_path.write_text(
            json.dumps(
                {
                    "workflow_id": "scheduled-integration",
                    "entry": "integrate",
                    "stages": {
                        "integrate": {
                            "role": "integrator",
                            "runner": "integration_conflict_check",
                            "sandbox": "read_only",
                            "metadata": {
                                "resource": "validation_process",
                                "project_key": "common-park",
                                "baseline_sha": baseline_sha,
                                "baseline_workspace": str(baseline),
                                "baseline_changed": True,
                                "target_file": "src/app/config.ts",
                                "approval_artifact": str(approval_artifact),
                                "authorization_artifact": str(authorization_artifact),
                                "approval_store_dir": str(approval_store_dir),
                                "left_task": {
                                    "task_id": "parallel-dev-a",
                                    "workspace": str(left_workspace),
                                    "baseline_sha": baseline_sha,
                                },
                                "right_task": {
                                    "task_id": "parallel-dev-b",
                                    "workspace": str(right_workspace),
                                    "baseline_sha": baseline_sha,
                                },
                            },
                            "outputs": [
                                "integration_conflict_report",
                                "revalidation_request",
                                "approval_invalidation_report",
                                "integration_execution_gate_report",
                            ],
                            "on": {"success": "done", "needs_human": "waiting_approval"},
                        },
                        "waiting_approval": {"terminal": True, "status": "needs_human"},
                        "done": {"terminal": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        assert main(
            [
                "scheduler-submit",
                "--root",
                str(temp_dir),
                "--task-id",
                "integration-task",
                "--stage",
                "integrate",
                "--project-key",
                "common-park",
                "--integration-serial",
            ]
        ) == 0
        capsys.readouterr()

        assert main(
            [
                "scheduler-run",
                "--root",
                str(temp_dir),
                "--workflow",
                str(workflow_path),
                "--max-validation-processes",
                "1",
            ]
        ) == 0
        task = json.loads(
            (temp_dir / "integration-task" / "task.json").read_text(encoding="utf-8")
        )
        queue = json.loads(
            (temp_dir / "_scheduler" / "queue.json").read_text(encoding="utf-8")
        )
        artifact = json.loads(
            (
                temp_dir
                / "integration-task"
                / "artifacts"
                / "integrate-integration_conflict_report.json"
            ).read_text(encoding="utf-8")
        )
        gate_artifact = json.loads(
            (
                temp_dir
                / "integration-task"
                / "artifacts"
                / "integrate-integration_execution_gate_report.json"
            ).read_text(encoding="utf-8")
        )
        approval_record = json.loads(
            (approval_store_dir / "approvals" / "approval-before-conflict.json").read_text(
                encoding="utf-8"
            )
        )
        authorization_record = json.loads(
            (
                approval_store_dir
                / "authorizations"
                / "authorization-before-conflict.json"
            ).read_text(encoding="utf-8")
        )
        events = FileEventStore(temp_dir)
        conflict_events = events.query(
            "integration-task",
            event_type="integration_conflict_detected",
        )
        revalidation_events = events.query(
            "integration-task",
            event_type="revalidation_required",
        )
        approval_events = events.query(
            "integration-task",
            event_type="approval_invalidated",
        )
        authorization_events = events.query(
            "integration-task",
            event_type="authorization_invalidated",
        )
        event_types = [event.event_type for event in events.list("integration-task")]

    assert "Waiting: 1" in capsys.readouterr().out
    assert task["status"] == "needs_human"
    assert task["current_stage"] == "waiting_approval"
    assert queue["records"][0]["status"] == "waiting"
    assert artifact["content"]["conflict_detected"] is True
    assert artifact["content"]["integration_performed"] is False
    assert artifact["content"]["actual_overlapping_file_count"] == 1
    assert artifact["content"]["common_baseline_verified"] is True
    assert artifact["content"]["left_task"]["changed_files"] == ["src/app/config.ts"]
    assert artifact["content"]["right_task"]["changed_files"] == ["src/app/config.ts"]
    assert artifact["content"]["revalidation_required"] is True
    assert artifact["content"]["old_approval_valid"] is False
    assert artifact["content"]["old_authorization_valid"] is False
    assert artifact["content"]["new_approval_required"] is True
    assert gate_artifact["content"]["gate_status"] == "BLOCKED_NEW_APPROVAL_REQUIRED"
    assert gate_artifact["content"]["execution_allowed"] is False
    assert gate_artifact["content"]["old_approval_probe"]["blocked"] is True
    assert gate_artifact["content"]["old_authorization_probe"]["blocked"] is True
    assert approval_record["state"] == "invalidated"
    assert authorization_record["state"] == "revoked"
    assert conflict_events
    assert not revalidation_events
    assert approval_events
    assert authorization_events
    assert "integration_conflict" not in event_types
    assert event_types.index("approval_invalidated") < event_types.index("stage_needs_human")
    assert event_types.index("authorization_invalidated") < event_types.index("stage_needs_human")
    assert event_types.index("integration_conflict_detected") < event_types.index("lease_released")
    assert "scheduler_task_completed" not in event_types


def test_scheduler_integration_resumes_same_waiting_task_after_new_approval(capsys):
    with workspace_temp_dir() as temp_dir:
        baseline = temp_dir / "baseline-common-park"
        left_workspace = temp_dir / "common-park-left"
        right_workspace = temp_dir / "common-park-right"
        for workspace in (baseline, left_workspace, right_workspace):
            (workspace / "src/app").mkdir(parents=True)
        (baseline / "src/app/config.ts").write_text("base\n", encoding="utf-8")
        (left_workspace / "src/app/config.ts").write_text("left\n", encoding="utf-8")
        (right_workspace / "src/app/config.ts").write_text("right\n", encoding="utf-8")
        baseline_sha = _workspace_sha256(baseline)
        left_changed = _changed_files_against_baseline(baseline, left_workspace)
        right_changed = _changed_files_against_baseline(baseline, right_workspace)
        left_patch = _patch_sha256_against_baseline(
            baseline, left_workspace, left_changed
        )
        right_patch = _patch_sha256_against_baseline(
            baseline, right_workspace, right_changed
        )
        current_scope_hash = _integration_scope_hash(
            baseline_sha,
            ["src/app/config.ts"],
            left_patch,
            right_patch,
        )
        old_approval = temp_dir / "old-approval.json"
        old_approval.write_text(
            json.dumps(
                {
                    "content": {
                        "approval_id": "old-approval",
                        "baseline_sha": baseline_sha,
                        "scope_sha256": "old-scope",
                    }
                }
            ),
            encoding="utf-8",
        )
        old_authorization = temp_dir / "old-authorization.json"
        old_authorization.write_text(
            json.dumps(
                {
                    "content": {
                        "authorization_id": "old-authorization",
                        "baseline_sha": baseline_sha,
                        "scope_sha256": "old-scope",
                    }
                }
            ),
            encoding="utf-8",
        )
        workflow_path = temp_dir / "integration-approved-workflow.json"
        workflow_path.write_text(
            json.dumps(
                    {
                        "workflow_id": "integration-approved",
                        "entry": "detect_conflict",
                        "stages": {
                            "detect_conflict": {
                                "role": "integrator",
                                "runner": "integration_conflict_check",
                                "sandbox": "read_only",
                            "metadata": {
                                "resource": "validation_process",
                                "project_key": "common-park",
                                "baseline_sha": baseline_sha,
                                "baseline_workspace": str(baseline),
                                "baseline_changed": False,
                                "target_file": "src/app/config.ts",
                                "approval_artifact": str(old_approval),
                                "authorization_artifact": str(old_authorization),
                                "left_task": {
                                    "task_id": "parallel-dev-a",
                                    "workspace": str(left_workspace),
                                    "baseline_sha": baseline_sha,
                                },
                                "right_task": {
                                    "task_id": "parallel-dev-b",
                                    "workspace": str(right_workspace),
                                    "baseline_sha": baseline_sha,
                                },
                            },
                                "outputs": [
                                    "integration_conflict_report",
                                    "revalidation_request",
                                    "approval_invalidation_report",
                                    "integration_execution_gate_report",
                                ],
                                "on": {"success": "done", "needs_human": "waiting_approval"},
                            },
                            "validate_approval": {
                                "role": "integrator",
                                "runner": "integration_approval_validate",
                                "sandbox": "read_only",
                            "inputs": [
                                "detect_conflict-integration_conflict_report",
                                "integration_resolution_proposal-integration_resolution_proposal",
                                "integration_approval_decision-approval_decision",
                            ],
                                "outputs": ["integration_approval_validation_result"],
                                "on": {"success": "revalidate"},
                            },
                            "revalidate": {
                                "role": "validator",
                                "runner": "integration_revalidation_check",
                                "sandbox": "read_only",
                            "inputs": [
                                "detect_conflict-integration_conflict_report",
                                "integration_approval_decision-approval_decision",
                                "integration_approved_patch-integration_approved_patch",
                                "integration_revalidation_spec-integration_revalidation_spec",
                            ],
                            "outputs": [
                                "integration_revalidation_result",
                                "integration_revalidation_check_result",
                            ],
                                "on": {"success": "authorize"},
                            },
                            "authorize": {
                                "role": "integrator",
                                "runner": "integration_authorization_issue",
                                "sandbox": "read_only",
                            "inputs": [
                                "detect_conflict-integration_conflict_report",
                                "integration_approval-approval_request",
                                "integration_approval_decision-approval_decision",
                                "integration_approved_patch-integration_approved_patch",
                                "revalidate-integration_revalidation_result",
                            ],
                                "outputs": ["integration_execution_authorization"],
                                "on": {"success": "integrate"},
                            },
                            "integrate": {
                                "role": "integrator",
                                "runner": "integration_executor",
                                "sandbox": "workspace_write",
                                "inputs": [
                                    "detect_conflict-integration_conflict_report",
                                    "authorize-integration_execution_authorization",
                                    "integration_approved_patch-integration_approved_patch",
                                ],
                                "outputs": [
                                    "integration_execution_authorization",
                                    "integration_execution_result",
                                ],
                                "on": {"success": "post_validate"},
                            },
                            "post_validate": {
                                "role": "validator",
                                "runner": "integration_post_validate",
                                "sandbox": "read_only",
                                "inputs": [
                                    "integrate-integration_execution_result",
                                    "authorize-integration_execution_authorization",
                                ],
                                "outputs": [
                                    "integration_execution_authorization",
                                    "post_integration_validation_result",
                                ],
                                "on": {"success": "done"},
                            },
                            "waiting_approval": {"terminal": True, "status": "needs_human"},
                            "done": {"terminal": True},
                        },
                }
            ),
            encoding="utf-8",
        )
        assert main(
            [
                "scheduler-submit",
                "--root",
                str(temp_dir),
                    "--task-id",
                    "integration-approved",
                    "--stage",
                    "detect_conflict",
                    "--project-key",
                    "common-park",
                    "--integration-serial",
            ]
        ) == 0
        capsys.readouterr()
        assert main(
            [
                "scheduler-run",
                "--root",
                str(temp_dir),
                "--workflow",
                str(workflow_path),
                "--max-validation-processes",
                "1",
            ]
        ) == 0
        first_output = capsys.readouterr().out
        first_task = json.loads(
            (temp_dir / "integration-approved" / "task.json").read_text(
                encoding="utf-8"
            )
        )
        first_queue = json.loads(
            (temp_dir / "_scheduler" / "queue.json").read_text(encoding="utf-8")
        )
        assert main(
            [
                "scheduler-approve-integration",
                "--root",
                str(temp_dir),
                "--task-id",
                "integration-approved",
                "--decision",
                "APPROVED",
                "--json",
            ]
        ) == 0
        approval_output = json.loads(capsys.readouterr().out)
        assert main(
            [
                    "scheduler-revalidate-integration",
                    "--root",
                    str(temp_dir),
                    "--task-id",
                    "integration-approved",
                    "--arg",
                    sys.executable,
                    "--arg=-c",
                    "--arg",
                    "from pathlib import Path\nimport sys\nactual = Path('src/app/config.ts').read_text(encoding='utf-8')\nprint('revalidation target content', actual.strip())\nsys.exit(0 if actual == 'right\\n' else 7)",
                    "--expect-stdout",
                    "revalidation target content right",
                    "--json",
                ]
            ) == 0
        revalidation_output = json.loads(capsys.readouterr().out)
        assert main(
            [
                "scheduler-resume",
                "--root",
                str(temp_dir),
                "--task-id",
                "integration-approved",
            ]
        ) == 0
        resume_output = capsys.readouterr().out
        assert main(
            [
                "scheduler-run",
                "--root",
                str(temp_dir),
                "--workflow",
                str(workflow_path),
                "--max-validation-processes",
                "1",
            ]
        ) == 0
        second_output = capsys.readouterr().out
        gate = json.loads(
            (
                temp_dir
                / "integration-approved"
                / "artifacts"
                / "detect_conflict-integration_execution_gate_report.json"
            ).read_text(encoding="utf-8")
        )
        report = json.loads(
            (
                temp_dir
                / "integration-approved"
                / "artifacts"
                / "detect_conflict-integration_conflict_report.json"
            ).read_text(encoding="utf-8")
        )
        execution = json.loads(
            (
                temp_dir
                / "integration-approved"
                / "artifacts"
                / "integrate-integration_execution_result.json"
            ).read_text(encoding="utf-8")
        )
        final_authorization = json.loads(
            (
                temp_dir
                / "integration-approved"
                / "artifacts"
                / "authorize-integration_execution_authorization.json"
            ).read_text(encoding="utf-8")
        )
        revalidation_check = json.loads(
            (
                temp_dir
                / "integration-approved"
                / "artifacts"
                / "revalidate-integration_revalidation_check_result.json"
            ).read_text(encoding="utf-8")
        )
        queue = json.loads(
            (temp_dir / "_scheduler" / "queue.json").read_text(encoding="utf-8")
        )
        task = json.loads(
            (temp_dir / "integration-approved" / "task.json").read_text(
                encoding="utf-8"
            )
        )
        integration_workspace = Path(execution["content"]["integration_workspace"])
        integration_result = (integration_workspace / "src" / "app" / "config.ts").read_text(
            encoding="utf-8"
        )
        owner_marker_exists = (
            integration_workspace / ".agent-workflow-integration-owner.json"
        ).exists()
        events = [
            event.event_type
            for event in FileEventStore(temp_dir).list("integration-approved")
        ]
        approval_binding = json.loads(
            (
                temp_dir
                / "_scheduler"
                / "bindings"
                / "approvals"
                / "old-approval.json"
            ).read_text(encoding="utf-8")
        )
        authorization_binding = json.loads(
            (
                temp_dir
                / "_scheduler"
                / "bindings"
                / "authorizations"
                / "old-authorization.json"
            ).read_text(encoding="utf-8")
        )
        authorization_store_record = json.loads(
            _authorization_store_file(
                temp_dir,
                "integration-approved",
                "integration-execution-authorization",
            ).read_text(encoding="utf-8")
        )
        side_effect_receipt = json.loads(
            (
                temp_dir
                / "_scheduler"
                / "side-effects"
                / "integration-approved"
                / "integration-execution-authorization.json"
            ).read_text(encoding="utf-8")
        )
        manifest_entries = [
            json.loads(line)
            for line in (
                temp_dir / "integration-approved" / "artifact-manifest.jsonl"
            ).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        ordered_events = FileEventStore(temp_dir).list("integration-approved")
        event_types_ordered = [event.event_type for event in ordered_events]
        integration_started_index = event_types_ordered.index("integration_started")
        integrate_stage_completed_index = next(
            index
            for index, event in enumerate(ordered_events)
            if event.stage_id == "integrate" and event.event_type == "stage_completed"
        )
        approval_received_index = event_types_ordered.index("new_approval_received")
        waiting_resumed_index = event_types_ordered.index("waiting_task_resumed")
        approval_validated_index = event_types_ordered.index("approval_validated")
        validate_approval_completed_index = next(
            index
            for index, event in enumerate(ordered_events)
            if event.stage_id == "validate_approval" and event.event_type == "stage_completed"
        )
        authorization_consumed_index = event_types_ordered.index("authorization_consumed")
        post_validate_completed_index = next(
            index
            for index, event in enumerate(ordered_events)
            if event.stage_id == "post_validate" and event.event_type == "stage_completed"
        )
        terminal_index = max(index for index, event_type in enumerate(event_types_ordered) if event_type == "terminal")
        raw_event_lines = [
            json.loads(line)
            for line in (temp_dir / "integration-approved" / "events" / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        idempotency_keys = [
            event.metadata.get("event_idempotency_key")
            for event in ordered_events
            if event.metadata.get("event_idempotency_key")
        ]

    assert "Waiting: 1" in first_output
    assert first_task["status"] == "needs_human"
    assert first_task["current_stage"] == "waiting_approval"
    assert first_queue["records"][0]["status"] == "waiting"
    assert "Status: queued" in resume_output
    assert revalidation_output["status"] == "spec_registered"
    assert revalidation_output["validation_execution_count"] == 0
    assert "Completed: 1" in second_output
    assert task["status"] == "completed"
    assert task["current_stage"] == "done"
    assert len(queue["records"]) == 1
    assert queue["records"][0]["task_id"] == "integration-approved"
    assert gate["content"]["gate_status"] == "BLOCKED_NEW_APPROVAL_REQUIRED"
    assert gate["content"]["execution_allowed"] is False
    assert gate["content"]["integration_performed"] is False
    assert gate["content"]["workspace_write_performed"] is False
    assert report["content"]["integration_performed"] is False
    assert report["content"]["workspace_write_performed"] is False
    assert report["content"]["original_workspace_modified"] is False
    assert report["content"]["revalidation_was_required"] is True
    assert report["content"]["revalidation_required"] is True
    assert revalidation_check["content"]["status"] == "passed"
    assert report["content"]["new_approval_was_required"] is True
    assert report["content"]["new_authorization_was_required"] is True
    assert report["content"]["new_approval_required"] is True
    assert report["content"]["new_authorization_required"] is True
    assert report["content"]["invalidation_store"]["written"] is True
    assert approval_binding["state"] == "invalidated"
    assert authorization_binding["state"] == "revoked"
    assert approval_binding["generation"] == 1
    assert approval_binding["receipt"]["record_sha256"] == approval_binding["record_sha256"]
    assert approval_binding["receipt"]["receipt_sha256"]
    assert authorization_binding["generation"] == 1
    assert authorization_binding["receipt"]["record_sha256"] == authorization_binding["record_sha256"]
    assert authorization_binding["receipt"]["receipt_sha256"]
    assert report["content"]["invalidation_store"]["approval_record"]["lock_path"].endswith(
        "old-approval.json.lock"
    )
    assert report["content"]["invalidation_store"]["authorization_record"]["lock_path"].endswith(
        "old-authorization.json.lock"
    )
    assert queue["records"][0]["status"] == "completed"
    assert integration_result == "right\n"
    assert "_integration" in str(integration_workspace)
    assert owner_marker_exists
    assert final_authorization["content"]["state"] == "consumed"
    assert final_authorization["content"]["consumed"] is True
    assert final_authorization["content"]["authorization_store_record"]["state"] == "consumed"
    assert final_authorization["content"]["authorization_store_record"]["lock_path"].endswith(
        "integration-execution-authorization.json.lock"
    )
    assert authorization_store_record["state"] == "consumed"
    assert authorization_store_record["generation"] >= 3
    assert execution["content"]["baseline_derived"] is True
    assert execution["content"]["side_effect_receipt_ref"].endswith(
        "integration-execution-authorization.json"
    )
    assert side_effect_receipt["target_file"] == "src/app/config.ts"
    assert side_effect_receipt["after_sha256"] == execution["content"]["after_content_sha256"]
    assert "src/app/config.ts" in execution["content"]["unified_diff"]
    assert execution["content"]["approved_patch_artifact_ref"] == "integration_approved_patch-integration_approved_patch"
    assert any(
        entry["artifact_id"] == "integrate-integration_execution_result"
        for entry in manifest_entries
    )
    assert "waiting_task_resumed" in events
    assert "new_approval_received" in events
    assert events.count("new_approval_received") == 1
    assert events.count("approval_validated") == 1
    assert events.count("approval_validation_failed") == 0
    assert events.count("scheduler_task_completed") == 1
    assert events.count("integration_conflict_detected") == 1
    assert events.count("authorization_issued") == 1
    assert events.count("authorization_reserved") == 1
    assert events.count("integration_started") == 1
    assert approval_output["status"] == "approved"
    assert approval_received_index < waiting_resumed_index
    assert approval_validated_index < validate_approval_completed_index
    assert integration_started_index < integrate_stage_completed_index
    assert authorization_consumed_index < post_validate_completed_index
    assert post_validate_completed_index < terminal_index
    domain_prefixes = (
        "approval_",
        "authorization_",
        "integration_",
        "post_integration_",
        "revalidation_",
        "new_approval_",
    )
    assert not [
        event_type
        for event_type in event_types_ordered[terminal_index + 1 :]
        if event_type.startswith(domain_prefixes)
    ]
    assert len(idempotency_keys) == len(set(idempotency_keys))
    assert any(
        line["event_type"] == "new_approval_received"
        and line["stage_run_id"] == "scheduler-approve-integration"
        and line["metadata"]["event_idempotency_key"].endswith("new_approval_received:integration_approval_decision-approval_decision")
        for line in raw_event_lines
    )


def test_scheduler_resume_rejects_artifact_path_outside_same_task(capsys):
    with workspace_temp_dir() as temp_dir:
        external = temp_dir / "external-approval.json"
        external.write_text(json.dumps({"content": {"status": "approved"}}), encoding="utf-8")

        result = main(
            [
                "scheduler-resume",
                "--root",
                str(temp_dir),
                "--task-id",
                "integration-approved",
                "--stage",
                "validate_approval",
                "--new-approval-artifact",
                str(external),
            ]
        )
        captured = capsys.readouterr()

    assert result == 2
    assert "no longer accepts stage, artifact, output, or integration workspace injection" in captured.err


def test_scheduler_resume_rejects_arbitrary_integration_workspace(capsys):
    with workspace_temp_dir() as temp_dir:
        result = main(
            [
                "scheduler-resume",
                "--root",
                str(temp_dir),
                "--task-id",
                "integration-approved",
                "--stage",
                "validate_approval",
                "--integration-workspace",
                str(temp_dir / "not-owned"),
            ]
        )
        captured = capsys.readouterr()

    assert result == 2
    assert "no longer accepts stage, artifact, output, or integration workspace injection" in captured.err


def test_scheduler_resume_prevalidates_queue_before_task_mutation():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        task = TaskSession(
            task_id="resume-mismatch",
            current_stage="waiting_approval",
            status=TaskStatus.NEEDS_HUMAN,
        )
        scheduler.enqueue_task(task)
        scheduler.checkpoint_store.save(
            TaskCheckpoint(
                task_id="resume-mismatch",
                workflow_id="demo",
                current_stage="waiting_approval",
                status=TaskStatus.NEEDS_HUMAN,
            )
        )

        try:
            scheduler.resume_waiting_task("resume-mismatch")
        except RuntimeError as exc:
            error = str(exc)
        else:
            error = ""
        saved_task = scheduler.task_store.load("resume-mismatch")

    assert "queue record 'resume-mismatch' is not waiting" in error
    assert saved_task.status is TaskStatus.NEEDS_HUMAN
    assert saved_task.current_stage == "waiting_approval"


def test_scheduler_resume_rolls_back_task_and_checkpoint_on_queue_failure(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        task = TaskSession(
            task_id="resume-rollback",
            current_stage="waiting_approval",
            status=TaskStatus.NEEDS_HUMAN,
        )
        scheduler.enqueue_task(task)
        scheduler.queue.mark("resume-rollback", "waiting")
        scheduler.checkpoint_store.save(
            TaskCheckpoint(
                task_id="resume-rollback",
                workflow_id="demo",
                current_stage="waiting_approval",
                status=TaskStatus.NEEDS_HUMAN,
                metadata={"before": "checkpoint"},
            )
        )

        def fail_resume_waiting(*args, **kwargs):
            raise RuntimeError("injected queue failure")

        monkeypatch.setattr(scheduler.queue, "resume_waiting", fail_resume_waiting)
        with pytest.raises(RuntimeError, match="injected queue failure"):
            scheduler.resume_waiting_task("resume-rollback")
        saved_task = scheduler.task_store.load("resume-rollback")
        saved_checkpoint = scheduler.checkpoint_store.load("resume-rollback")
        receipt = json.loads(
            (
                temp_dir
                / "_scheduler"
                / "resume-receipts"
                / "resume-rollback.json"
            ).read_text(encoding="utf-8")
        )

    assert saved_task.status is TaskStatus.NEEDS_HUMAN
    assert saved_task.current_stage == "waiting_approval"
    assert saved_checkpoint.status is TaskStatus.NEEDS_HUMAN
    assert saved_checkpoint.current_stage == "waiting_approval"
    assert saved_checkpoint.metadata["before"] == "checkpoint"
    assert receipt["status"] == "rolled_back"


def test_scheduler_resume_rolls_back_when_checkpoint_save_fails(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        task = TaskSession(
            task_id="resume-checkpoint-fail",
            current_stage="waiting_approval",
            status=TaskStatus.NEEDS_HUMAN,
        )
        scheduler.enqueue_task(task)
        scheduler.queue.mark("resume-checkpoint-fail", "waiting")
        scheduler.checkpoint_store.save(
            TaskCheckpoint(
                task_id="resume-checkpoint-fail",
                workflow_id="demo",
                current_stage="waiting_approval",
                status=TaskStatus.NEEDS_HUMAN,
            )
        )
        real_save = scheduler.checkpoint_store.save
        calls = {"count": 0}

        def fail_first_checkpoint_save(checkpoint):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("injected checkpoint save failure")
            return real_save(checkpoint)

        monkeypatch.setattr(scheduler.checkpoint_store, "save", fail_first_checkpoint_save)
        with pytest.raises(RuntimeError, match="injected checkpoint save failure"):
            scheduler.resume_waiting_task("resume-checkpoint-fail")
        saved_task = scheduler.task_store.load("resume-checkpoint-fail")
        saved_checkpoint = scheduler.checkpoint_store.load("resume-checkpoint-fail")
        receipt = json.loads(
            (
                temp_dir
                / "_scheduler"
                / "resume-receipts"
                / "resume-checkpoint-fail.json"
            ).read_text(encoding="utf-8")
        )

    assert saved_task.status is TaskStatus.NEEDS_HUMAN
    assert saved_task.current_stage == "waiting_approval"
    assert saved_checkpoint.status is TaskStatus.NEEDS_HUMAN
    assert saved_checkpoint.current_stage == "waiting_approval"
    assert receipt["status"] == "rolled_back"


def test_scheduler_resume_rolls_back_when_task_save_fails(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        task = TaskSession(
            task_id="resume-task-fail",
            current_stage="waiting_approval",
            status=TaskStatus.NEEDS_HUMAN,
        )
        scheduler.enqueue_task(task)
        scheduler.queue.mark("resume-task-fail", "waiting")
        scheduler.checkpoint_store.save(
            TaskCheckpoint(
                task_id="resume-task-fail",
                workflow_id="demo",
                current_stage="waiting_approval",
                status=TaskStatus.NEEDS_HUMAN,
            )
        )
        real_save = scheduler.task_store.save
        calls = {"count": 0}

        def fail_first_task_save(task_session):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("injected task save failure")
            return real_save(task_session)

        monkeypatch.setattr(scheduler.task_store, "save", fail_first_task_save)
        with pytest.raises(RuntimeError, match="injected task save failure"):
            scheduler.resume_waiting_task("resume-task-fail")
        saved_task = scheduler.task_store.load("resume-task-fail")
        saved_checkpoint = scheduler.checkpoint_store.load("resume-task-fail")
        receipt = json.loads(
            (
                temp_dir
                / "_scheduler"
                / "resume-receipts"
                / "resume-task-fail.json"
            ).read_text(encoding="utf-8")
        )

    assert saved_task.status is TaskStatus.NEEDS_HUMAN
    assert saved_task.current_stage == "waiting_approval"
    assert saved_checkpoint.status is TaskStatus.NEEDS_HUMAN
    assert saved_checkpoint.current_stage == "waiting_approval"
    assert receipt["status"] == "rolled_back"


def test_scheduler_recovers_started_resume_receipt_to_waiting_idempotently():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        pre_generation = _prepare_waiting_resume_task(scheduler, "resume-crash")
        receipt_path = _write_started_resume_receipt(
            scheduler,
            temp_dir,
            "resume-crash",
            pre_generation=pre_generation,
        )

        recovered = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": RecordingRunner()},
        )
        recovered.run_until_idle()
        first_task = recovered.task_store.load("resume-crash")
        first_checkpoint = recovered.checkpoint_store.load("resume-crash")
        first_queue = next(item for item in recovered.queue.list_records() if item.task_id == "resume-crash")
        first_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        recovered.run_until_idle()
        second_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))

    assert first_task.status is TaskStatus.NEEDS_HUMAN
    assert first_task.current_stage == "waiting_approval"
    assert first_checkpoint.status is TaskStatus.NEEDS_HUMAN
    assert first_checkpoint.current_stage == "waiting_approval"
    assert first_queue.status == "waiting"
    assert first_receipt["status"] == "rolled_back"
    assert first_receipt["checksum"]
    assert second_receipt["checksum"] == first_receipt["checksum"]


@pytest.mark.parametrize(
    "failpoint",
    [
        "after_task_save",
        "after_checkpoint_save",
        "before_queue_update",
        "after_all_stores_before_committed_receipt",
    ],
)
def test_scheduler_recovers_resume_after_os_exit_process_crash(failpoint):
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})
        scheduler.task_store.create(
            TaskSession(
                task_id="resume-os-crash",
                status=TaskStatus.NEEDS_HUMAN,
                current_stage="waiting_approval",
            )
        )
        scheduler.checkpoint_store.save(
            TaskCheckpoint(
                task_id="resume-os-crash",
                workflow_id="resume-workflow",
                current_stage="waiting_approval",
                status=TaskStatus.NEEDS_HUMAN,
            )
        )
        scheduler.queue.enqueue(TaskSession(task_id="resume-os-crash", current_stage="waiting_approval"))
        scheduler.queue.mark("resume-os-crash", "waiting")
        script = (
            "import sys\n"
            "from agent_workflow_sdk import WorkflowScheduler\n"
            "root = sys.argv[1]\n"
            "scheduler = WorkflowScheduler(root=root, workflow={'stages': {}}, runners={})\n"
            "scheduler.resume_waiting_task('resume-os-crash')\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path.cwd() / "src")
        env["AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS"] = "1"
        env["AGENT_WORKFLOW_RESUME_FAILPOINT"] = failpoint
        result = subprocess.run(
            [sys.executable, "-c", script, str(temp_dir)],
            cwd=Path.cwd(),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        recovered = WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})
        recovered._recover_started_resume_receipts()
        first_task = recovered.task_store.load("resume-os-crash")
        first_checkpoint = recovered.checkpoint_store.load("resume-os-crash")
        first_queue = next(item for item in recovered.queue.list_records() if item.task_id == "resume-os-crash")
        first_receipt = json.loads(
            (temp_dir / "_scheduler" / "resume-receipts" / "resume-os-crash.json").read_text(encoding="utf-8")
        )
        first_generation = first_queue.generation
        first_shas = {
            "task": hashlib.sha256((temp_dir / "resume-os-crash" / "task.json").read_bytes()).hexdigest(),
            "checkpoint": hashlib.sha256((temp_dir / "resume-os-crash" / "checkpoint.json").read_bytes()).hexdigest(),
            "queue": hashlib.sha256((temp_dir / "_scheduler" / "queue.json").read_bytes()).hexdigest(),
            "receipt": hashlib.sha256((temp_dir / "_scheduler" / "resume-receipts" / "resume-os-crash.json").read_bytes()).hexdigest(),
        }
        recovered._recover_started_resume_receipts()
        second_queue = next(item for item in recovered.queue.list_records() if item.task_id == "resume-os-crash")
        second_shas = {
            "task": hashlib.sha256((temp_dir / "resume-os-crash" / "task.json").read_bytes()).hexdigest(),
            "checkpoint": hashlib.sha256((temp_dir / "resume-os-crash" / "checkpoint.json").read_bytes()).hexdigest(),
            "queue": hashlib.sha256((temp_dir / "_scheduler" / "queue.json").read_bytes()).hexdigest(),
            "receipt": hashlib.sha256((temp_dir / "_scheduler" / "resume-receipts" / "resume-os-crash.json").read_bytes()).hexdigest(),
        }
        repair_path = temp_dir / "_scheduler" / "resume-repair-required" / "resume-os-crash.json"
        repair = json.loads(repair_path.read_text(encoding="utf-8")) if repair_path.exists() else None

    assert result.returncode == 87
    assert first_receipt["schema_version"] == "1.0"
    assert first_receipt["intended_after"]["queue_status"] == "queued"
    assert first_receipt["checksum"]
    assert second_queue.generation == first_generation
    assert second_shas == first_shas
    if failpoint == "after_all_stores_before_committed_receipt":
        assert first_task.status is TaskStatus.PENDING
        assert first_task.current_stage == "validate_approval"
        assert first_checkpoint.status is TaskStatus.PENDING
        assert first_checkpoint.current_stage == "validate_approval"
        assert first_queue.status == "queued"
        assert first_receipt["status"] == "committed"
        assert repair is None
    else:
        assert repair is not None
        assert repair["repair_required"] is True
        assert first_task.status is TaskStatus.NEEDS_HUMAN
        assert first_task.current_stage == "waiting_approval"
        assert first_checkpoint.status is TaskStatus.NEEDS_HUMAN
        assert first_checkpoint.current_stage == "waiting_approval"
        assert first_queue.status == "waiting"
        assert first_receipt["status"] == "started"


def test_scheduler_rejected_approval_produces_no_approved_patch(capsys):
    with workspace_temp_dir() as temp_dir:
        baseline = temp_dir / "baseline"
        right = temp_dir / "right"
        for workspace in (baseline, right):
            (workspace / "src/app").mkdir(parents=True)
        (baseline / "src/app/config.ts").write_text("base\n", encoding="utf-8")
        (right / "src/app/config.ts").write_text("right\n", encoding="utf-8")
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="rejected-integration",
                artifact_id="detect_conflict-integration_conflict_report",
                stage_id="detect_conflict",
                name="integration_conflict_report",
                kind="integration_conflict_report",
                schema="integration_conflict_report",
                content={
                    "task_id": "rejected-integration",
                    "checked_at": "2026-07-14T00:00:00+00:00",
                    "integration_mode": "serial",
                    "project_key": "common-park",
                    "baseline_sha": _workspace_sha256(baseline),
                    "baseline_workspace": str(baseline),
                    "left_task": {},
                    "right_task": {"workspace": str(right)},
                    "target_file": "src/app/config.ts",
                    "overlapping_files": ["src/app/config.ts"],
                    "actual_overlapping_file_count": 1,
                    "common_baseline_verified": True,
                    "conflict_detected": True,
                    "integration_performed": False,
                    "revalidation_required": True,
                    "old_approval_valid": False,
                    "old_authorization_valid": False,
                    "new_approval_required": True,
                    "approval_artifact": {},
                    "authorization_artifact": {},
                    "workspace_write_performed": False,
                    "original_workspace_modified": False,
                    "current_scope_hash": "scope-sha",
                },
            )
        )

        assert main(
            [
                "scheduler-approve-integration",
                "--root",
                str(temp_dir),
                "--task-id",
                "rejected-integration",
                "--decision",
                "REJECTED",
                "--json",
            ]
        ) == 0
        output = json.loads(capsys.readouterr().out)
        approved_patch_exists = (
            temp_dir
            / "rejected-integration"
            / "artifacts"
            / "integration_approved_patch-integration_approved_patch.json"
        ).exists()

    assert output["status"] == "rejected"
    assert output["approved_patch_artifact"] == ""
    assert not approved_patch_exists


def test_integration_conflict_runner_rejects_workspace_write_sandbox(capsys):
    with workspace_temp_dir() as temp_dir:
        workflow_path = temp_dir / "workflow.json"
        workflow_path.write_text(
            json.dumps(
                {
                    "workflow_id": "bad-conflict-sandbox",
                    "entry": "detect_conflict",
                    "stages": {
                        "detect_conflict": {
                            "role": "integrator",
                            "runner": "integration_conflict_check",
                            "sandbox": "workspace_write",
                            "outputs": ["integration_conflict_report"],
                            "on": {"success": "done"},
                        },
                        "done": {"terminal": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        assert main(
            [
                "scheduler-submit",
                "--root",
                str(temp_dir),
                "--task-id",
                "bad-conflict-sandbox",
                "--stage",
                "detect_conflict",
            ]
        ) == 0
        capsys.readouterr()
        assert main(
            ["scheduler-run", "--root", str(temp_dir), "--workflow", str(workflow_path)]
        ) == 0
        task = json.loads(
            (temp_dir / "bad-conflict-sandbox" / "task.json").read_text(
                encoding="utf-8"
            )
        )

    assert task["status"] == "failed"


def test_post_validation_failure_blocks_completion_and_fails_authorization():
    with workspace_temp_dir() as temp_dir:
        workspace = temp_dir / "workspace"
        (workspace / "src/app").mkdir(parents=True)
        (workspace / "src/app/config.ts").write_text("wrong\n", encoding="utf-8")
        store = FileArtifactStore(temp_dir)
        execution = store.write_artifact(
            Artifact(
                task_id="post-fail",
                artifact_id="integrate-integration_execution_result",
                stage_id="integrate",
                name="integration_execution_result",
                kind="integration_execution_result",
                schema="integration_execution_result",
                content={
                    "task_id": "post-fail",
                    "status": "completed",
                    "authorization_artifact_ref": "authorize-integration_execution_authorization",
                    "approved_patch_artifact_ref": "patch",
                    "conflict_report_ref": "conflict",
                    "baseline_workspace": str(temp_dir / "baseline"),
                    "integration_workspace": str(workspace),
                    "target_file": "src/app/config.ts",
                    "baseline_derived": True,
                    "workspace_write_performed": True,
                    "original_workspace_modified": False,
                    "unified_diff": "",
                    "approved_patch_sha256": "patch-sha",
                    "after_content_sha256": hashlib.sha256(
                        "expected\n".encode("utf-8")
                    ).hexdigest(),
                    "applied_patch_target_files": ["src/app/config.ts"],
                    "authorization_consumed": False,
                },
            )
        )
        auth = store.write_artifact(
            Artifact(
                task_id="post-fail",
                artifact_id="authorize-integration_execution_authorization",
                stage_id="authorize",
                name="integration_execution_authorization",
                kind="integration_execution_authorization",
                schema="integration_execution_authorization",
                content={
                    "task_id": "post-fail",
                    "authorization_id": "auth",
                    "authorization_status": "READY_FOR_ISOLATED_INTEGRATION",
                    "status": "authorized",
                    "state": "reserved",
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                    "revalidation_artifact_ref": "revalidation",
                    "approved_patch_sha256": "patch-sha",
                    "execution_allowed": True,
                    "workspace_write_allowed": True,
                    "isolated_workspace_write_allowed": True,
                    "real_workspace_write_allowed": False,
                    "one_shot": True,
                    "consumed": False,
                    "workspace_write_performed": False,
                },
            )
        )
        _write_reserved_authorization_store(temp_dir, "post-fail")
        runner = IntegrationPostValidationRunner()
        result = runner.run(
            ContextPackage(
                task_id="post-fail",
                stage_id="post_validate",
                role="validator",
                runner="integration_post_validate",
                input_artifacts=[execution, auth],
                metadata={"artifact_store_root": str(temp_dir)},
            )
        )

    assert result.status is StageResultStatus.FAILED
    assert result.artifacts[0].content["state"] == "failed_requires_reapproval"
    assert result.artifacts[1].content["status"] == "failed"


def test_approval_validation_rejects_same_task_forged_artifact_without_receipt():
    runner = IntegrationApprovalValidationRunner()
    result = runner.run(
        ContextPackage(
            task_id="forged",
            stage_id="validate_approval",
            role="integrator",
            runner="integration_approval_validate",
            input_artifacts=[
                Artifact(
                    task_id="forged",
                    artifact_id="detect_conflict-integration_conflict_report",
                    stage_id="detect_conflict",
                    name="integration_conflict_report",
                    kind="integration_conflict_report",
                    schema="integration_conflict_report",
                    content={
                        "task_id": "forged",
                        "current_scope_hash": "scope",
                        "baseline_sha": "baseline",
                    },
                ),
                Artifact(
                    task_id="forged",
                    artifact_id="integration_resolution_proposal-integration_resolution_proposal",
                    stage_id="integration_resolution_proposal",
                    name="integration_resolution_proposal",
                    kind="integration_resolution_proposal",
                    schema="integration_resolution_proposal",
                    content={
                        "task_id": "forged",
                        "status": "proposed",
                        "scope_sha256": "scope",
                        "baseline_sha": "baseline",
                    },
                ),
                Artifact(
                    task_id="forged",
                    artifact_id="integration_approval_decision-approval_decision",
                    stage_id="integration_approval_decision",
                    name="approval_decision",
                    kind="approval_decision",
                    schema="approval_decision",
                    content={
                        "task_id": "forged",
                        "status": "approved",
                        "resolution_proposal_ref": "integration_resolution_proposal-integration_resolution_proposal",
                        "scope_sha256": "scope",
                        "baseline_sha": "baseline",
                    },
                ),
            ],
            metadata={"artifact_store_root": str(Path.cwd() / ".tmp" / "missing-receipts")},
        )
    )

    assert result.status is StageResultStatus.FAILED
    assert "receipt validation failed" in result.message


def test_approval_validation_rejects_artifact_receipt_without_manifest():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        conflict = store.write_artifact(
            Artifact(
                task_id="manifest-forge",
                artifact_id="detect_conflict-integration_conflict_report",
                stage_id="detect_conflict",
                name="integration_conflict_report",
                kind="integration_conflict_report",
                schema="integration_conflict_report",
                content={
                    "task_id": "manifest-forge",
                    "current_scope_hash": "scope",
                    "baseline_sha": "baseline",
                },
            )
        )
        proposal = store.write_artifact(
            Artifact(
                task_id="manifest-forge",
                artifact_id="integration_resolution_proposal-integration_resolution_proposal",
                stage_id="integration_resolution_proposal",
                name="integration_resolution_proposal",
                kind="integration_resolution_proposal",
                schema="integration_resolution_proposal",
                content={
                    "task_id": "manifest-forge",
                    "status": "proposed",
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                },
            )
        )
        approval = store.write_artifact(
            Artifact(
                task_id="manifest-forge",
                artifact_id="integration_approval_decision-approval_decision",
                stage_id="integration_approval_decision",
                name="approval_decision",
                kind="approval_decision",
                schema="approval_decision",
                content={
                    "task_id": "manifest-forge",
                    "status": "approved",
                    "resolution_proposal_ref": proposal.artifact_id,
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                },
            )
        )
        (temp_dir / "manifest-forge" / "artifact-manifest.jsonl").unlink()
        result = IntegrationApprovalValidationRunner().run(
            ContextPackage(
                task_id="manifest-forge",
                stage_id="validate_approval",
                role="integrator",
                runner="integration_approval_validate",
                input_artifacts=[conflict, proposal, approval],
                metadata={"artifact_store_root": str(temp_dir)},
            )
        )

    assert result.status is StageResultStatus.FAILED
    assert "receipt validation failed" in result.message
    assert result.runner_error is not None
    assert result.runner_error.details["manifest_ok"] is False


def test_executor_rejects_approved_patch_modified_after_authorization():
    with workspace_temp_dir() as temp_dir:
        baseline = temp_dir / "baseline"
        (baseline / "src/app").mkdir(parents=True)
        (baseline / "src/app/config.ts").write_text("base\n", encoding="utf-8")
        store = FileArtifactStore(temp_dir)
        conflict = store.write_artifact(
            Artifact(
                task_id="tampered-patch",
                artifact_id="detect_conflict-integration_conflict_report",
                stage_id="detect_conflict",
                name="integration_conflict_report",
                kind="integration_conflict_report",
                schema="integration_conflict_report",
                content={
                    "task_id": "tampered-patch",
                    "baseline_workspace": str(baseline),
                    "target_file": "src/app/config.ts",
                    "current_scope_hash": "scope",
                    "baseline_sha": "baseline",
                },
            )
        )
        original_patch = store.write_artifact(
            Artifact(
                task_id="tampered-patch",
                artifact_id="integration_approved_patch-integration_approved_patch",
                stage_id="integration_approved_patch",
                name="integration_approved_patch",
                kind="integration_approved_patch",
                schema="integration_approved_patch",
                content={
                    "task_id": "tampered-patch",
                    "status": "approved",
                    "target_file": "src/app/config.ts",
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                    "before_content": "base\n",
                    "before_content_sha256": hashlib.sha256(b"base\n").hexdigest(),
                    "after_content": "right\n",
                    "after_content_sha256": hashlib.sha256(b"right\n").hexdigest(),
                    "unified_diff": "right",
                },
            )
        )
        auth = store.write_artifact(
            Artifact(
                task_id="tampered-patch",
                artifact_id="authorize-integration_execution_authorization",
                stage_id="authorize",
                name="integration_execution_authorization",
                kind="integration_execution_authorization",
                schema="integration_execution_authorization",
                content={
                    "task_id": "tampered-patch",
                    "state": "ready",
                    "status": "authorized",
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                    "approved_patch_artifact_ref": original_patch.artifact_id,
                    "approved_patch_sha256": hashlib.sha256(
                        json.dumps(
                            original_patch.content,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest(),
                    "conflict_report_ref": conflict.artifact_id,
                    "conflict_report_sha256": hashlib.sha256(
                        json.dumps(
                            conflict.content,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest(),
                    "execution_scope": {"target_files": ["src/app/config.ts"]},
                    "integration_workspace": str(temp_dir / "_integration" / "tampered-patch" / "scope" / "workspace"),
                    "consumed": False,
                },
            )
        )
        tampered_patch = store.write_artifact(
            Artifact(
                task_id=original_patch.task_id,
                artifact_id=original_patch.artifact_id,
                stage_id=original_patch.stage_id,
                name=original_patch.name,
                kind=original_patch.kind,
                schema=original_patch.schema,
                content={**original_patch.content, "after_content": "evil\n"},
            )
        )

        result = IntegrationExecutorRunner().run(
            ContextPackage(
                task_id="tampered-patch",
                stage_id="integrate",
                role="integrator",
                runner="integration_executor",
                input_artifacts=[conflict, auth, tampered_patch],
                metadata={"artifact_store_root": str(temp_dir)},
            )
        )

    assert result.status is StageResultStatus.FAILED
    assert "artifact trust validation failed" in result.message


def test_executor_rejects_stale_writer_when_authorization_store_consumed():
    with workspace_temp_dir() as temp_dir:
        baseline = temp_dir / "baseline"
        (baseline / "src/app").mkdir(parents=True)
        (baseline / "src/app/config.ts").write_text("base\n", encoding="utf-8")
        store = FileArtifactStore(temp_dir)
        conflict = store.write_artifact(
            Artifact(
                task_id="stale-writer",
                artifact_id="detect_conflict-integration_conflict_report",
                stage_id="detect_conflict",
                name="integration_conflict_report",
                kind="integration_conflict_report",
                schema="integration_conflict_report",
                content={
                    "task_id": "stale-writer",
                    "baseline_workspace": str(baseline),
                    "target_file": "src/app/config.ts",
                    "current_scope_hash": "scope",
                    "baseline_sha": "baseline",
                },
            )
        )
        patch = store.write_artifact(
            Artifact(
                task_id="stale-writer",
                artifact_id="integration_approved_patch-integration_approved_patch",
                stage_id="integration_approved_patch",
                name="integration_approved_patch",
                kind="integration_approved_patch",
                schema="integration_approved_patch",
                content={
                    "task_id": "stale-writer",
                    "status": "approved",
                    "target_file": "src/app/config.ts",
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                    "before_content": "base\n",
                    "before_content_sha256": hashlib.sha256(b"base\n").hexdigest(),
                    "after_content": "right\n",
                    "after_content_sha256": hashlib.sha256(b"right\n").hexdigest(),
                    "unified_diff": "right",
                },
            )
        )
        auth = store.write_artifact(
            Artifact(
                task_id="stale-writer",
                artifact_id="authorize-integration_execution_authorization",
                stage_id="authorize",
                name="integration_execution_authorization",
                kind="integration_execution_authorization",
                schema="integration_execution_authorization",
                content={
                    "task_id": "stale-writer",
                    "authorization_id": "auth",
                    "state": "ready",
                    "status": "authorized",
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                    "approved_patch_artifact_ref": patch.artifact_id,
                    "approved_patch_sha256": hashlib.sha256(
                        json.dumps(
                            patch.content,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest(),
                    "conflict_report_ref": conflict.artifact_id,
                    "conflict_report_sha256": hashlib.sha256(
                        json.dumps(
                            conflict.content,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest(),
                    "execution_scope": {"target_files": ["src/app/config.ts"]},
                    "integration_workspace": str(
                        temp_dir / "_integration" / "stale-writer" / "scope" / "workspace"
                    ),
                    "consumed": False,
                },
            )
        )
        auth_store = _authorization_store_file(temp_dir, "stale-writer")
        auth_store.parent.mkdir(parents=True)
        auth_store.write_text(
            json.dumps(
                {
                    "authorization_id": "auth",
                    "task_id": "stale-writer",
                    "state": "consumed",
                    "generation": 3,
                }
            ),
            encoding="utf-8",
        )
        result = IntegrationExecutorRunner().run(
            ContextPackage(
                task_id="stale-writer",
                stage_id="integrate",
                role="integrator",
                runner="integration_executor",
                input_artifacts=[conflict, auth, patch],
                metadata={"artifact_store_root": str(temp_dir)},
            )
        )

    assert result.status is StageResultStatus.FAILED
    assert "authorization store state blocks stale writer" in result.message


def test_authorization_store_cas_rejects_second_process_reservation():
    with workspace_temp_dir() as temp_dir:
        auth_dir = temp_dir / "_scheduler" / "authorizations" / "cas-task"
        auth_dir.mkdir(parents=True)
        (auth_dir / "auth.json").write_text(
            json.dumps(
                {
                    "authorization_id": "auth",
                    "task_id": "cas-task",
                    "state": "ready",
                    "generation": 1,
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                }
            ),
            encoding="utf-8",
        )
        script = """
import json, os, sys, time
from pathlib import Path
from agent_workflow_sdk import ContextPackage
from agent_workflow_sdk.runners.integration_pipeline_runner import _write_authorization_state
root = Path(sys.argv[1])
worker = sys.argv[2]
ready = root / '_cas-ready' / f'{worker}.json'
release = root / '_cas-release'
out = root / '_cas-out' / f'{worker}.json'
ready.parent.mkdir(parents=True, exist_ok=True)
out.parent.mkdir(parents=True, exist_ok=True)
ready.write_text(json.dumps({'pid': os.getpid(), 'worker': worker, 'ready_at': time.time()}), encoding='utf-8')
while not release.exists():
    time.sleep(0.01)
started_at = time.time()
ctx = ContextPackage(
    task_id='cas-task',
    stage_id=worker,
    role='integrator',
    runner='integration_executor',
    metadata={'artifact_store_root': str(root)},
)
try:
    result = _write_authorization_state(
        ctx,
        authorization_id='auth',
        state='reserved',
        expected_state='ready',
        expected_generation=1,
        payload={'worker_id': worker, 'scope_sha256': 'scope', 'baseline_sha': 'baseline'},
    )
    output = {'ok': True, 'worker': worker, 'pid': os.getpid(), 'started_at': started_at, 'ended_at': time.time(), 'generation': result['generation'], 'state': result['state']}
except Exception as exc:
    output = {'ok': False, 'worker': worker, 'pid': os.getpid(), 'started_at': started_at, 'ended_at': time.time(), 'error': str(exc)}
out.write_text(json.dumps(output, sort_keys=True), encoding='utf-8')
print(json.dumps(output, sort_keys=True))
"""
        env = {**os.environ, "PYTHONPATH": str(Path.cwd() / "src")}
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(temp_dir), worker],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            for worker in ("worker-a", "worker-b")
        ]
        ready_dir = temp_dir / "_cas-ready"
        deadline = time.time() + 10
        while time.time() < deadline:
            if ready_dir.exists() and len(list(ready_dir.glob("*.json"))) == 2:
                break
            time.sleep(0.02)
        assert len(list(ready_dir.glob("*.json"))) == 2
        (temp_dir / "_cas-release").write_text("go", encoding="utf-8")
        completed = [process.communicate(timeout=10) for process in processes]
        assert all(process.returncode == 0 for process in processes), completed
        results = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted((temp_dir / "_cas-out").glob("*.json"))
        ]
        ready_records = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(ready_dir.glob("*.json"))
        ]
        final_record = json.loads((auth_dir / "auth.json").read_text(encoding="utf-8"))

    assert {record["pid"] for record in ready_records} == {result["pid"] for result in results}
    assert sum(1 for result in results if result["ok"]) == 1
    assert sum(1 for result in results if not result["ok"]) == 1
    assert final_record["state"] == "reserved"
    assert final_record["generation"] == 2
    assert any("CAS" in result.get("error", "") for result in results if not result["ok"])
    assert not list(auth_dir.glob("*.tmp*"))


def test_scheduler_lease_fence_blocks_stale_worker_before_write():
    with workspace_temp_dir() as temp_dir:
        scheduler_dir = temp_dir / "_scheduler"
        scheduler_dir.mkdir()
        (scheduler_dir / "queue.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "records": [
                        {
                            "task_id": "lease-task",
                            "status": "running",
                            "lease_owner": "worker-2",
                            "lease_generation": 3,
                            "generation": 3,
                            "lease_expires_at": time.time() + 60,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        context = ContextPackage(
            task_id="lease-task",
            stage_id="integrate",
            role="integrator",
            runner="integration_executor",
            metadata={
                "artifact_store_root": str(temp_dir),
                "task": {
                    "scheduler_claim": {
                        "lease_owner": "worker-1",
                        "lease_generation": 2,
                        "queue_generation": 2,
                    }
                },
            },
        )

        with pytest.raises(RuntimeError, match="scheduler lease fence failed"):
            _verify_scheduler_lease(context, "integration_file_write")


def test_authorization_reserved_takeover_requires_same_binding_and_newer_lease():
    with workspace_temp_dir() as temp_dir:
        context = ContextPackage(
            task_id="lease-task",
            stage_id="integrate",
            role="integrator",
            runner="integration_executor",
            metadata={
                "artifact_store_root": str(temp_dir),
                "task": {
                    "scheduler_claim": {
                        "lease_owner": "worker-a",
                        "lease_generation": 1,
                        "queue_generation": 1,
                    }
                },
            },
        )
        _write_authorization_state(
            context,
            authorization_id="auth",
            state="ready",
            payload={
                "scope_sha256": "scope",
                "baseline_sha": "baseline",
                "approved_patch_artifact_ref": "patch",
                "approved_patch_sha256": "patch-sha",
                "conflict_report_ref": "conflict",
                "conflict_report_sha256": "conflict-sha",
                "integration_workspace": "workspace",
            },
        )
        _write_authorization_state(
            context,
            authorization_id="auth",
            state="reserved",
            expected_state="ready",
            expected_generation=1,
            payload={
                "scope_sha256": "scope",
                "baseline_sha": "baseline",
                "approved_patch_artifact_ref": "patch",
                "approved_patch_sha256": "patch-sha",
                "conflict_report_ref": "conflict",
                "conflict_report_sha256": "conflict-sha",
                "integration_workspace": "workspace",
                "lease_owner": "worker-a",
                "lease_generation": 1,
            },
        )
        with pytest.raises(RuntimeError, match="newer lease generation"):
            _write_authorization_state(
                context,
                authorization_id="auth",
                state="reserved",
                expected_state="reserved",
                expected_generation=2,
                payload={
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                    "approved_patch_artifact_ref": "patch",
                    "approved_patch_sha256": "patch-sha",
                    "conflict_report_ref": "conflict",
                    "conflict_report_sha256": "conflict-sha",
                    "integration_workspace": "workspace",
                    "lease_owner": "worker-b",
                    "lease_generation": 1,
                },
            )
        with pytest.raises(RuntimeError, match="binding mismatch"):
            _write_authorization_state(
                context,
                authorization_id="auth",
                state="reserved",
                expected_state="reserved",
                expected_generation=2,
                payload={
                    "scope_sha256": "scope",
                    "baseline_sha": "different",
                    "approved_patch_artifact_ref": "patch",
                    "approved_patch_sha256": "patch-sha",
                    "conflict_report_ref": "conflict",
                    "conflict_report_sha256": "conflict-sha",
                    "integration_workspace": "workspace",
                    "lease_owner": "worker-b",
                    "lease_generation": 3,
                },
            )


def test_authorization_store_is_task_scoped_and_rejects_task_mismatch():
    with workspace_temp_dir() as temp_dir:
        context_a = ContextPackage(
            task_id="task-a",
            stage_id="integrate",
            role="integrator",
            runner="integration_executor",
            metadata={"artifact_store_root": str(temp_dir)},
        )
        context_b = ContextPackage(
            task_id="task-b",
            stage_id="integrate",
            role="integrator",
            runner="integration_executor",
            metadata={"artifact_store_root": str(temp_dir)},
        )
        payload = {
            "scope_sha256": "scope",
            "baseline_sha": "baseline",
            "approved_patch_artifact_ref": "patch",
            "approved_patch_sha256": "patch-sha",
            "conflict_report_ref": "conflict",
            "conflict_report_sha256": "conflict-sha",
            "integration_workspace": "workspace",
        }
        _write_authorization_state(context_a, authorization_id="auth", state="ready", payload=payload)
        _write_authorization_state(context_b, authorization_id="auth", state="ready", payload=payload)
        task_a_path = _authorization_store_file(temp_dir, "task-a")
        task_b_path = _authorization_store_file(temp_dir, "task-b")
        assert task_a_path.exists()
        assert task_b_path.exists()
        assert task_a_path != task_b_path
        forged = json.loads(task_b_path.read_text(encoding="utf-8"))
        forged.update({"task_id": "task-a", "state": "reserved", "generation": 2, "lease_generation": 1})
        task_b_path.write_text(json.dumps(forged), encoding="utf-8")

        with pytest.raises(RuntimeError, match="task mismatch"):
            _write_authorization_state(
                context_b,
                authorization_id="auth",
                state="reserved",
                expected_state="reserved",
                expected_generation=2,
                payload={**payload, "lease_generation": 3},
            )


def _prepare_waiting_resume_task(scheduler: WorkflowScheduler, task_id: str) -> int:
    scheduler.task_store.create(
        TaskSession(
            task_id=task_id,
            status=TaskStatus.NEEDS_HUMAN,
            current_stage="waiting_approval",
        )
    )
    scheduler.checkpoint_store.save(
        TaskCheckpoint(
            task_id=task_id,
            workflow_id="resume-workflow",
            current_stage="waiting_approval",
            status=TaskStatus.NEEDS_HUMAN,
        )
    )
    scheduler.queue.enqueue(TaskSession(task_id=task_id, current_stage="waiting_approval"))
    scheduler.queue.mark(task_id, "waiting")
    return next(item for item in scheduler.queue.list_records() if item.task_id == task_id).generation


def _write_started_resume_receipt(
    scheduler: WorkflowScheduler,
    root: Path,
    task_id: str,
    *,
    receipt_task_id: str | None = None,
    pre_generation: int = 1,
    generation: int | None = None,
    mutate: dict | None = None,
) -> Path:
    receipt_path = root / "_scheduler" / "resume-receipts" / f"{task_id}.json"
    receipt = {
        "schema_version": "1.0",
        "transaction_id": f"{task_id}-tx",
        "generation": generation if generation is not None else pre_generation + 1,
        "task_id": receipt_task_id or task_id,
        "from_stage": "waiting_approval",
        "to_stage": "validate_approval",
        "started_at": "2026-07-14T00:00:00Z",
        "status": "started",
        "prevalidated": {
            "task_status": "needs_human",
            "task_stage": "waiting_approval",
            "checkpoint_status": "needs_human",
            "checkpoint_stage": "waiting_approval",
            "queue_status": "waiting",
            "queue_generation": pre_generation,
        },
        "intended_after": {
            "task_status": "pending",
            "task_stage": "validate_approval",
            "checkpoint_status": "pending",
            "checkpoint_stage": "validate_approval",
            "queue_status": "queued",
            "queue_generation": generation if generation is not None else pre_generation + 1,
        },
    }
    if mutate:
        receipt.update(mutate)
    scheduler._write_resume_receipt(receipt_path, receipt)
    return receipt_path


def test_authorization_full_two_task_lifecycle_and_cross_task_attack_proof():
    with workspace_temp_dir() as temp_dir:
        queue = FilePersistentTaskQueue(temp_dir)
        store = FileArtifactStore(temp_dir)
        final_records = {}
        file_shas = {}
        for task_id, owner in (("task-a", "worker-a"), ("task-b", "worker-b")):
            conflict, auth, patch = _write_executor_takeover_artifacts(temp_dir, task_id=task_id)
            queue.enqueue(TaskSession(task_id=task_id, current_stage="integrate"))
            claim = queue.claim_next(owner=owner, lease_seconds=60)
            assert claim is not None
            result = IntegrationExecutorRunner().run(
                ContextPackage(
                    task_id=task_id,
                    stage_id="integrate",
                    role="integrator",
                    runner="integration_executor",
                    input_artifacts=[conflict, auth, patch],
                    metadata={
                        "artifact_store_root": str(temp_dir),
                        "task": {
                            "scheduler_claim": {
                                "lease_owner": claim.lease_owner,
                                "lease_generation": claim.lease_generation,
                                "queue_generation": claim.generation,
                            }
                        },
                    },
                )
            )
            assert result.status is StageResultStatus.SUCCESS, result.message
            for artifact in result.artifacts:
                store.write_artifact(artifact)
            reserved_auth = store.read_artifact(task_id, "authorize-integration_execution_authorization")
            execution = store.read_artifact(task_id, "integrate-integration_execution_result")
            post = IntegrationPostValidationRunner().run(
                ContextPackage(
                    task_id=task_id,
                    stage_id="post_validate",
                    role="validator",
                    runner="integration_post_validate",
                    input_artifacts=[execution, reserved_auth],
                    metadata={
                        "artifact_store_root": str(temp_dir),
                        "task": {
                            "scheduler_claim": {
                                "lease_owner": claim.lease_owner,
                                "lease_generation": claim.lease_generation,
                                "queue_generation": claim.generation,
                            }
                        },
                    },
                )
            )
            assert post.status is StageResultStatus.SUCCESS, post.message
            auth_path = _authorization_store_file(temp_dir, task_id, "auth")
            final_records[task_id] = json.loads(auth_path.read_text(encoding="utf-8"))
            file_shas[task_id] = hashlib.sha256(auth_path.read_bytes()).hexdigest()

        attack_context = ContextPackage(
            task_id="task-b",
            stage_id="integrate",
            role="integrator",
            runner="integration_executor",
            metadata={"artifact_store_root": str(temp_dir)},
        )
        with pytest.raises(RuntimeError, match="state transition is not allowed"):
            _write_authorization_state(
                attack_context,
                authorization_id="auth",
                state="reserved",
                expected_state="consumed",
                expected_generation=final_records["task-b"]["generation"],
                payload={
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                    "approved_patch_artifact_ref": "patch",
                    "approved_patch_sha256": "patch-sha",
                    "conflict_report_ref": "conflict",
                    "conflict_report_sha256": "conflict-sha",
                    "integration_workspace": "workspace",
                    "lease_owner": "attacker",
                    "lease_generation": 999,
                },
            )
        events_a = [event.event_type for event in FileEventStore(temp_dir).list("task-a")]
        events_b = [event.event_type for event in FileEventStore(temp_dir).list("task-b")]
        assert _authorization_store_file(temp_dir, "task-a", "auth") != _authorization_store_file(temp_dir, "task-b", "auth")
        assert final_records["task-a"]["state"] == "consumed"
        assert final_records["task-b"]["state"] == "consumed"
        assert final_records["task-a"]["lease_owner"] == "worker-a"
        assert final_records["task-b"]["lease_owner"] == "worker-b"
        assert final_records["task-a"]["generation"] == final_records["task-b"]["generation"]
        assert (
            hashlib.sha256(_authorization_store_file(temp_dir, "task-a", "auth").read_bytes()).hexdigest()
            == file_shas["task-a"]
        )
        assert (
            hashlib.sha256(_authorization_store_file(temp_dir, "task-b", "auth").read_bytes()).hexdigest()
            == file_shas["task-b"]
        )
        assert events_a.count("authorization_consumed") == 1
        assert events_b.count("authorization_consumed") == 1


@pytest.mark.parametrize(
    ("initial_state", "target_state", "expected_state"),
    [
        ("ready", "reserved", "ready"),
        ("reserved", "reserved", "reserved"),
        ("reserved", "consumed", "reserved"),
        ("reserved", "failed_requires_reapproval", "reserved"),
    ],
)
def test_authorization_existing_record_identity_is_verified_for_all_transitions(
    initial_state,
    target_state,
    expected_state,
):
    with workspace_temp_dir() as temp_dir:
        context = ContextPackage(
            task_id="task-b",
            stage_id="integrate",
            role="integrator",
            runner="integration_executor",
            metadata={"artifact_store_root": str(temp_dir)},
        )
        payload = {
            "scope_sha256": "scope",
            "baseline_sha": "baseline",
            "approval_decision_ref": "approval",
            "approval_decision_sha256": "approval-sha",
            "revalidation_artifact_ref": "revalidation",
            "revalidation_artifact_sha256": "revalidation-sha",
            "approved_patch_artifact_ref": "patch",
            "approved_patch_sha256": "patch-sha",
            "conflict_report_ref": "conflict",
            "conflict_report_sha256": "conflict-sha",
            "integration_workspace": "workspace",
            "one_shot": True,
        }
        _write_authorization_state(context, authorization_id="auth", state="ready", payload=payload)
        if initial_state == "reserved":
            _write_authorization_state(
                context,
                authorization_id="auth",
                state="reserved",
                expected_state="ready",
                expected_generation=1,
                payload={**payload, "lease_owner": "worker-a", "lease_generation": 1},
            )
        path = _authorization_store_file(temp_dir, "task-b", "auth")
        forged = json.loads(path.read_text(encoding="utf-8"))
        forged["task_id"] = "task-a"
        forged["authorization_id"] = "other-auth"
        path.write_text(json.dumps(forged, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        before = json.loads(path.read_text(encoding="utf-8"))
        before_sha = hashlib.sha256(path.read_bytes()).hexdigest()

        with pytest.raises(RuntimeError, match="persistent record .* mismatch"):
            _write_authorization_state(
                context,
                authorization_id="auth",
                state=target_state,
                expected_state=expected_state,
                expected_generation=int(forged["generation"]),
                payload={**payload, "lease_owner": "worker-b", "lease_generation": 10},
            )
        after = json.loads(path.read_text(encoding="utf-8"))
        after_sha = hashlib.sha256(path.read_bytes()).hexdigest()

    assert after == before
    assert after_sha == before_sha


def test_authorization_reserved_takeover_checks_approval_revalidation_and_mode_bindings():
    with workspace_temp_dir() as temp_dir:
        context = ContextPackage(
            task_id="task-bindings",
            stage_id="integrate",
            role="integrator",
            runner="integration_executor",
            metadata={"artifact_store_root": str(temp_dir)},
        )
        payload = {
            "scope_sha256": "scope",
            "baseline_sha": "baseline",
            "approval_decision_ref": "approval",
            "approval_decision_sha256": "approval-sha",
            "revalidation_artifact_ref": "revalidation",
            "revalidation_artifact_sha256": "revalidation-sha",
            "approved_patch_artifact_ref": "patch",
            "approved_patch_sha256": "patch-sha",
            "conflict_report_ref": "conflict",
            "conflict_report_sha256": "conflict-sha",
            "integration_workspace": "workspace",
            "one_shot": True,
        }
        _write_authorization_state(context, authorization_id="auth", state="ready", payload=payload)
        _write_authorization_state(
            context,
            authorization_id="auth",
            state="reserved",
            expected_state="ready",
            expected_generation=1,
            payload={**payload, "lease_owner": "worker-a", "lease_generation": 1},
        )
        path = _authorization_store_file(temp_dir, "task-bindings", "auth")
        before = json.loads(path.read_text(encoding="utf-8"))
        before_sha = hashlib.sha256(path.read_bytes()).hexdigest()

        with pytest.raises(RuntimeError, match="binding mismatch"):
            _write_authorization_state(
                context,
                authorization_id="auth",
                state="reserved",
                expected_state="reserved",
                expected_generation=2,
                payload={
                    **payload,
                    "approval_decision_ref": "different-approval",
                    "revalidation_artifact_sha256": "different-revalidation-sha",
                    "one_shot": False,
                    "lease_owner": "worker-b",
                    "lease_generation": 3,
                },
            )
        after = json.loads(path.read_text(encoding="utf-8"))
        after_sha = hashlib.sha256(path.read_bytes()).hexdigest()

    assert after == before
    assert after_sha == before_sha


def test_scheduler_rejects_corrupt_started_resume_receipt():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})
        _prepare_waiting_resume_task(scheduler, "resume-corrupt")
        receipt_path = temp_dir / "_scheduler" / "resume-receipts" / "resume-corrupt.json"
        receipt_path.parent.mkdir(parents=True)
        receipt_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "transaction_id": "tx",
                    "generation": 2,
                    "task_id": "resume-corrupt",
                    "status": "started",
                    "checksum": "bad",
                    "prevalidated": {
                        "task_status": "needs_human",
                        "task_stage": "waiting_approval",
                        "checkpoint_status": "needs_human",
                        "checkpoint_stage": "waiting_approval",
                        "queue_status": "waiting",
                        "queue_generation": 1,
                    },
                }
            ),
            encoding="utf-8",
        )

        WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})._recover_started_resume_receipts()
        repair = json.loads((temp_dir / "_scheduler" / "resume-repair-required" / "resume-corrupt.json").read_text(encoding="utf-8"))
        queue_record = next(item for item in scheduler.queue.list_records() if item.task_id == "resume-corrupt")

    assert repair["repair_required"] is True
    assert queue_record.status == "waiting"


def test_scheduler_resume_repair_marker_blocks_queued_task_claim_after_invalid_receipt():
    with workspace_temp_dir() as temp_dir:
        runner = RecordingRunner()
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": runner},
        )
        pre_generation = _prepare_waiting_resume_task(scheduler, "resume-queued-invalid")
        _write_started_resume_receipt(
            scheduler,
            temp_dir,
            "resume-queued-invalid",
            pre_generation=pre_generation,
            mutate={"to_stage": "evil_stage"},
        )
        task = scheduler.task_store.load("resume-queued-invalid")
        task.status = TaskStatus.PENDING
        task.current_stage = "validate_approval"
        scheduler.task_store.save(task)
        checkpoint = scheduler.checkpoint_store.load("resume-queued-invalid")
        checkpoint.status = TaskStatus.PENDING
        checkpoint.current_stage = "validate_approval"
        scheduler.checkpoint_store.save(checkpoint)
        scheduler.queue.resume_waiting("resume-queued-invalid", stage="validate_approval")

        report = WorkflowScheduler(
            root=temp_dir,
            workflow=_workflow(),
            runners={"record": runner},
        ).run_until_idle()
        repair = json.loads(
            (temp_dir / "_scheduler" / "resume-repair-required" / "resume-queued-invalid.json").read_text(
                encoding="utf-8"
            )
        )
        queue_record = next(item for item in scheduler.queue.list_records() if item.task_id == "resume-queued-invalid")
        task_after = scheduler.task_store.load("resume-queued-invalid")

    assert repair["repair_required"] is True
    assert runner.calls == []
    assert report.tasks_started == 0
    assert queue_record.status == "queued"
    assert queue_record.lease_owner == ""
    assert task_after.status is TaskStatus.PENDING
    assert task_after.current_stage == "validate_approval"


def test_scheduler_resume_repair_marker_blocks_resume_waiting_task_requeue():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})
        _prepare_waiting_resume_task(scheduler, "resume-repair-blocked")
        receipt_path = temp_dir / "_scheduler" / "resume-receipts" / "resume-repair-blocked.json"
        scheduler._write_resume_repair_required(
            task_id="resume-repair-blocked",
            receipt_path=receipt_path,
            reason="test_repair_required",
        )

        with pytest.raises(RuntimeError, match="requires resume repair"):
            scheduler.resume_waiting_task("resume-repair-blocked")
        queue_record = next(item for item in scheduler.queue.list_records() if item.task_id == "resume-repair-blocked")
        receipt_exists = receipt_path.exists()

    assert queue_record.status == "waiting"
    assert receipt_exists is False


@pytest.mark.parametrize(
    ("case_name", "mutate", "receipt_task_id"),
    [
        ("forged_valid_checksum", {"to_stage": "evil_stage"}, None),
        ("filename_task_mismatch", {}, "other-task"),
        ("low_generation", {"generation": 1, "intended_after": {
            "task_status": "pending",
            "task_stage": "validate_approval",
            "checkpoint_status": "pending",
            "checkpoint_stage": "validate_approval",
            "queue_status": "queued",
            "queue_generation": 1,
        }}, None),
    ],
)
def test_scheduler_resume_receipt_semantic_invalidity_fails_closed(case_name, mutate, receipt_task_id):
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})
        pre_generation = _prepare_waiting_resume_task(scheduler, "resume-invalid")
        _write_started_resume_receipt(
            scheduler,
            temp_dir,
            "resume-invalid",
            receipt_task_id=receipt_task_id,
            pre_generation=pre_generation,
            mutate=mutate,
        )

        WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})._recover_started_resume_receipts()
        repair_summary = json.loads((temp_dir / "_scheduler" / "resume-repair-required.json").read_text(encoding="utf-8"))
        record = next(item for item in scheduler.queue.list_records() if item.task_id == "resume-invalid")

    assert repair_summary["repair_required"] is True
    assert repair_summary["reason"] == "receipt_recovery_failed_closed"
    assert record.status == "waiting"


@pytest.mark.parametrize(
    "mutate",
    [
        {
            "prevalidated": {
                "task_status": "needs_human",
                "task_stage": "waiting_approval",
                "checkpoint_status": "completed",
                "checkpoint_stage": "done",
                "queue_status": "waiting",
                "queue_generation": 1,
            },
        },
        {
            "intended_after": {
                "task_status": "pending",
                "task_stage": "validate_approval",
                "checkpoint_status": "pending",
                "checkpoint_stage": "wrong_stage",
                "queue_status": "queued",
                "queue_generation": 2,
            },
        },
        {
            "prevalidated": {
                "task_status": "needs_human",
                "task_stage": "waiting_approval",
                "checkpoint_status": "",
                "checkpoint_stage": "",
                "queue_status": "waiting",
                "queue_generation": 1,
            },
            "intended_after": {
                "task_status": "pending",
                "task_stage": "validate_approval",
                "checkpoint_status": "pending",
                "checkpoint_stage": "validate_approval",
                "queue_status": "queued",
                "queue_generation": 2,
            },
        },
    ],
)
def test_scheduler_resume_receipt_checkpoint_semantic_forgery_fails_closed(mutate):
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})
        pre_generation = _prepare_waiting_resume_task(scheduler, "resume-checkpoint-forged")
        _write_started_resume_receipt(
            scheduler,
            temp_dir,
            "resume-checkpoint-forged",
            pre_generation=pre_generation,
            mutate=mutate,
        )

        WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})._recover_started_resume_receipts()
        repair = json.loads(
            (temp_dir / "_scheduler" / "resume-repair-required" / "resume-checkpoint-forged.json").read_text(
                encoding="utf-8"
            )
        )
        task = scheduler.task_store.load("resume-checkpoint-forged")
        checkpoint = scheduler.checkpoint_store.load("resume-checkpoint-forged")
        queue_record = next(item for item in scheduler.queue.list_records() if item.task_id == "resume-checkpoint-forged")

    assert repair["repair_required"] is True
    assert task.status is TaskStatus.NEEDS_HUMAN
    assert task.current_stage == "waiting_approval"
    assert checkpoint.status is TaskStatus.NEEDS_HUMAN
    assert checkpoint.current_stage == "waiting_approval"
    assert queue_record.status == "waiting"


def test_scheduler_resume_old_receipt_after_completed_task_does_not_replay():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})
        pre_generation = _prepare_waiting_resume_task(scheduler, "resume-completed")
        receipt_path = _write_started_resume_receipt(
            scheduler,
            temp_dir,
            "resume-completed",
            pre_generation=pre_generation,
        )
        task = scheduler.task_store.load("resume-completed")
        task.status = TaskStatus.COMPLETED
        task.current_stage = "done"
        scheduler.task_store.save(task)
        checkpoint = scheduler.checkpoint_store.load("resume-completed")
        checkpoint.status = TaskStatus.COMPLETED
        checkpoint.current_stage = "done"
        scheduler.checkpoint_store.save(checkpoint)
        scheduler.queue.mark("resume-completed", "completed")
        before_sha = hashlib.sha256((temp_dir / "resume-completed" / "task.json").read_bytes()).hexdigest()

        WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})._recover_started_resume_receipts()
        after_task = scheduler.task_store.load("resume-completed")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        repair = json.loads((temp_dir / "_scheduler" / "resume-repair-required" / "resume-completed.json").read_text(encoding="utf-8"))
        after_sha = hashlib.sha256((temp_dir / "resume-completed" / "task.json").read_bytes()).hexdigest()

    assert after_task.status is TaskStatus.COMPLETED
    assert after_task.current_stage == "done"
    assert after_sha == before_sha
    assert receipt["status"] == "started"
    assert repair["repair_required"] is True


def test_scheduler_resume_mixed_task_checkpoint_queue_state_fails_closed():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})
        pre_generation = _prepare_waiting_resume_task(scheduler, "resume-mixed")
        receipt_path = _write_started_resume_receipt(
            scheduler,
            temp_dir,
            "resume-mixed",
            pre_generation=pre_generation,
        )
        task = scheduler.task_store.load("resume-mixed")
        task.status = TaskStatus.PENDING
        task.current_stage = "validate_approval"
        scheduler.task_store.save(task)

        WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})._recover_started_resume_receipts()
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        repair = json.loads((temp_dir / "_scheduler" / "resume-repair-required" / "resume-mixed.json").read_text(encoding="utf-8"))
        queue_record = next(item for item in scheduler.queue.list_records() if item.task_id == "resume-mixed")
        task_after = scheduler.task_store.load("resume-mixed")
        checkpoint_after = scheduler.checkpoint_store.load("resume-mixed")
        first_shas = {
            "task": hashlib.sha256((temp_dir / "resume-mixed" / "task.json").read_bytes()).hexdigest(),
            "checkpoint": hashlib.sha256((temp_dir / "resume-mixed" / "checkpoint.json").read_bytes()).hexdigest(),
            "queue": hashlib.sha256((temp_dir / "_scheduler" / "queue.json").read_bytes()).hexdigest(),
            "receipt": hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
            "repair": hashlib.sha256((temp_dir / "_scheduler" / "resume-repair-required" / "resume-mixed.json").read_bytes()).hexdigest(),
        }
        assert scheduler.queue.claim_next(owner="repair-attempt", lease_seconds=60) is None
        WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})._recover_started_resume_receipts()
        second_shas = {
            "task": hashlib.sha256((temp_dir / "resume-mixed" / "task.json").read_bytes()).hexdigest(),
            "checkpoint": hashlib.sha256((temp_dir / "resume-mixed" / "checkpoint.json").read_bytes()).hexdigest(),
            "queue": hashlib.sha256((temp_dir / "_scheduler" / "queue.json").read_bytes()).hexdigest(),
            "receipt": hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
            "repair": hashlib.sha256((temp_dir / "_scheduler" / "resume-repair-required" / "resume-mixed.json").read_bytes()).hexdigest(),
        }

    assert receipt["status"] == "started"
    assert repair["repair_required"] is True
    assert task_after.status is TaskStatus.NEEDS_HUMAN
    assert task_after.current_stage == "waiting_approval"
    assert checkpoint_after.status is TaskStatus.NEEDS_HUMAN
    assert checkpoint_after.current_stage == "waiting_approval"
    assert queue_record.status == "waiting"
    assert second_shas == first_shas


def test_scheduler_resume_concurrent_recovery_has_single_winner_and_idempotent_receipt():
    with workspace_temp_dir() as temp_dir:
        scheduler = WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})
        pre_generation = _prepare_waiting_resume_task(scheduler, "resume-concurrent")
        receipt_path = _write_started_resume_receipt(
            scheduler,
            temp_dir,
            "resume-concurrent",
            pre_generation=pre_generation,
        )
        script = (
            "import sys\n"
            "from agent_workflow_sdk import WorkflowScheduler\n"
            "root = sys.argv[1]\n"
            "WorkflowScheduler(root=root, workflow={'stages': {}}, runners={})._recover_started_resume_receipts()\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path.cwd() / "src")
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(temp_dir)],
                cwd=Path.cwd(),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        results = [process.communicate(timeout=20) + (process.returncode,) for process in processes]
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        first_sha = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        WorkflowScheduler(root=temp_dir, workflow={"stages": {}}, runners={})._recover_started_resume_receipts()
        second_sha = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        queue_record = next(item for item in scheduler.queue.list_records() if item.task_id == "resume-concurrent")

    assert all(result[2] == 0 for result in results), results
    assert receipt["status"] == "rolled_back"
    assert queue_record.generation == pre_generation
    assert first_sha == second_sha


@pytest.mark.parametrize(
    "action",
    [
        "authorization_reservation",
        "authorization_artifact_write",
        "workspace_prepare",
        "integration_file_write",
        "side_effect_receipt_write",
    ],
)
def test_stale_worker_takeover_fences_late_attempts_at_all_integration_boundaries(action):
    with workspace_temp_dir() as temp_dir:
        queue = FilePersistentTaskQueue(temp_dir)
        queue.enqueue(TaskSession(task_id="lease-task", current_stage="integrate"))
        old_claim = queue.claim_next(owner="worker-a", lease_seconds=1)
        assert old_claim is not None
        assert queue.recover_expired_leases(now=time.time() + 2) == ["lease-task"]
        new_claim = queue.claim_next(owner="worker-b", lease_seconds=60)
        assert new_claim is not None

        context = ContextPackage(
            task_id="lease-task",
            stage_id="integrate",
            role="integrator",
            runner="integration_executor",
            metadata={
                "artifact_store_root": str(temp_dir),
                "task": {
                    "scheduler_claim": {
                        "lease_owner": old_claim.lease_owner,
                        "lease_generation": old_claim.lease_generation,
                        "queue_generation": old_claim.generation,
                    }
                },
            },
        )

        with pytest.raises(RuntimeError, match="scheduler lease fence failed"):
            _verify_scheduler_lease(context, action)

        record = queue.list_records()[0]
        assert record.status == "running"
        assert record.lease_owner == new_claim.lease_owner == "worker-b"
        assert record.lease_generation == new_claim.lease_generation


def _write_executor_takeover_artifacts(temp_dir: Path, task_id: str = "lease-task"):
    baseline = temp_dir / "baseline"
    (baseline / "src/app").mkdir(parents=True, exist_ok=True)
    (baseline / "src/app/config.ts").write_text("base\n", encoding="utf-8")
    scope = "scope"
    workspace = temp_dir / "_integration" / task_id / scope / "workspace"
    store = FileArtifactStore(temp_dir)
    baseline_sha = _workspace_sha256(baseline)
    before_sha = hashlib.sha256(b"base\n").hexdigest()
    after_sha = hashlib.sha256(b"after\n").hexdigest()
    conflict = store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="detect_conflict-integration_conflict_report",
            stage_id="detect_conflict",
            name="integration_conflict_report",
            kind="integration_conflict_report",
            schema="integration_conflict_report",
            content={
                "task_id": task_id,
                "baseline_workspace": str(baseline),
                "target_file": "src/app/config.ts",
                "current_scope_hash": scope,
                "baseline_sha": baseline_sha,
            },
        )
    )
    patch = store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="integration_approved_patch-integration_approved_patch",
            stage_id="integration_approved_patch",
            name="integration_approved_patch",
            kind="integration_approved_patch",
            schema="integration_approved_patch",
            content={
                "task_id": task_id,
                "target_file": "src/app/config.ts",
                "before_content_sha256": before_sha,
                "after_content": "after\n",
                "after_content_sha256": after_sha,
                "scope_sha256": scope,
                "baseline_sha": baseline_sha,
                "unified_diff": "",
            },
        )
    )
    conflict_sha = hashlib.sha256(
        json.dumps(conflict.content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    patch_sha = hashlib.sha256(
        json.dumps(patch.content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    auth = store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="authorize-integration_execution_authorization",
            stage_id="authorize",
            name="integration_execution_authorization",
            kind="integration_execution_authorization",
            schema="integration_execution_authorization",
            content={
                "task_id": task_id,
                "authorization_id": "auth",
                "state": "ready",
                "status": "authorized",
                "scope_sha256": scope,
                "baseline_sha": baseline_sha,
                "approved_patch_artifact_ref": patch.artifact_id,
                "approved_patch_sha256": patch_sha,
                "conflict_report_ref": conflict.artifact_id,
                "conflict_report_sha256": conflict_sha,
                "integration_workspace": str(workspace.resolve()),
                "consumed": False,
            },
        )
    )
    _write_authorization_state(
        ContextPackage(
            task_id=task_id,
            stage_id="authorize",
            role="authorizer",
            runner="integration_authorizer",
            metadata={"artifact_store_root": str(temp_dir)},
        ),
        authorization_id="auth",
        state="ready",
        payload={
            "scope_sha256": scope,
            "baseline_sha": baseline_sha,
            "approved_patch_artifact_ref": patch.artifact_id,
            "approved_patch_sha256": patch_sha,
            "conflict_report_ref": conflict.artifact_id,
            "conflict_report_sha256": conflict_sha,
            "one_shot": True,
        },
    )
    return conflict, auth, patch


@pytest.mark.parametrize(
    "action",
    [
        "authorization_reservation",
        "authorization_artifact_write",
        "workspace_prepare",
        "integration_file_write",
        "side_effect_receipt_write",
        "execution_artifact_return",
    ],
)
def test_executor_stale_worker_takeover_uses_real_runner_boundary_wait(monkeypatch, action):
    monkeypatch.setenv("AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS", "1")
    with workspace_temp_dir() as temp_dir:
        conflict, auth, patch = _write_executor_takeover_artifacts(temp_dir)
        queue = FilePersistentTaskQueue(temp_dir)
        queue.enqueue(TaskSession(task_id="lease-task", current_stage="integrate"))
        old_claim = queue.claim_next(owner="worker-a", lease_seconds=30)
        assert old_claim is not None
        wait_dir = temp_dir / "wait"

        def run_executor(owner_claim, wait: bool):
            runner_auth = auth
            if not wait:
                runner_auth = FileArtifactStore(temp_dir).read_artifact(
                    "lease-task",
                    "authorize-integration_execution_authorization",
                )
            metadata = {
                "artifact_store_root": str(temp_dir),
                "task": {
                    "scheduler_claim": {
                        "lease_owner": owner_claim.lease_owner,
                        "lease_generation": owner_claim.lease_generation,
                        "queue_generation": owner_claim.generation,
                    }
                },
            }
            if wait:
                metadata["test_integration_boundary_wait"] = {
                    "action": action,
                    "dir": str(wait_dir),
                    "timeout_seconds": 20,
                }
            return IntegrationExecutorRunner().run(
                ContextPackage(
                    task_id="lease-task",
                    stage_id="integrate",
                    role="integrator",
                    runner="integration_executor",
                    input_artifacts=[conflict, runner_auth, patch],
                    metadata=metadata,
                )
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            stale_future = executor.submit(run_executor, old_claim, True)
            ready_path = wait_dir / f"{action}.ready"
            deadline = time.time() + 10
            while not ready_path.exists() and time.time() < deadline:
                time.sleep(0.02)
            assert ready_path.exists()
            ready = None
            while time.time() < deadline:
                try:
                    ready = json.loads(ready_path.read_text(encoding="utf-8"))
                    break
                except json.JSONDecodeError:
                    time.sleep(0.02)
            assert ready is not None
            assert ready["pid"] == os.getpid()
            assert queue.recover_expired_leases(now=time.time() + 31) == ["lease-task"]
            new_claim = queue.claim_next(owner="worker-b", lease_seconds=60)
            assert new_claim is not None
            winner = run_executor(new_claim, False)
            (wait_dir / f"{action}.release").write_text("release", encoding="utf-8")
            stale = stale_future.result(timeout=10)

        assert winner.status is StageResultStatus.SUCCESS, winner.message
        assert stale.status is StageResultStatus.FAILED, stale.message
        auth_store = json.loads(_authorization_store_file(temp_dir).read_text(encoding="utf-8"))
        receipt = json.loads(
            (temp_dir / "_scheduler" / "side-effects" / "lease-task" / "auth.json").read_text(encoding="utf-8")
        )
        events = FileEventStore(temp_dir).list("lease-task")
        event_types = [event.event_type for event in events]
        workspace = Path(winner.artifacts[1].content["integration_workspace"])
        workspace_target_text = (workspace / "src/app/config.ts").read_text(encoding="utf-8")

    assert "scheduler lease fence" in stale.message or "could not be persisted" in stale.message
    assert workspace_target_text == "after\n"
    assert auth_store["lease_owner"] == "worker-b"
    assert auth_store["state"] == "reserved"
    expected_without_receipt = action not in {"authorization_reservation", "execution_artifact_return"}
    assert auth_store["takeover_without_receipt"] is expected_without_receipt
    assert auth_store["recovered_from_side_effect_receipt"] is (action == "execution_artifact_return")
    assert receipt["after_sha256"] == hashlib.sha256(b"after\n").hexdigest()
    assert len([artifact for artifact in winner.artifacts if artifact.schema == "integration_execution_result"]) == 1
    assert winner.artifacts[1].content["takeover_without_receipt"] is expected_without_receipt
    assert event_types.count("integration_file_written") <= 1
    assert event_types.count("integration_completed") == 1
    assert event_types.count("authorization_reserved") >= 1


@pytest.mark.parametrize(
    "failpoint",
    [
        "after_reservation_before_workspace_create",
        "after_workspace_create_before_target_file_write",
        "after_target_file_write_before_side_effect_receipt",
        "after_side_effect_receipt_before_execution_artifact",
        "after_execution_artifact_before_post_validation",
    ],
)
def test_scheduler_worker_recovers_after_executor_os_process_crash_windows(monkeypatch, failpoint):
    monkeypatch.setenv("AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS", "1")
    with workspace_temp_dir() as temp_dir:
        conflict, auth, patch = _write_executor_takeover_artifacts(temp_dir)
        queue = FilePersistentTaskQueue(temp_dir)
        queue.enqueue(TaskSession(task_id="lease-task", current_stage="integrate"))
        old_claim = queue.claim_next(owner="worker-a", lease_seconds=30)
        assert old_claim is not None
        old_generation = old_claim.lease_generation
        crash_runner = temp_dir / "crash_executor.py"
        crash_runner.write_text(
            """
import json
import os
import sys
from pathlib import Path

from agent_workflow_sdk import ContextPackage, FileArtifactStore
from agent_workflow_sdk.runners.integration_pipeline_runner import IntegrationExecutorRunner

root = Path(os.environ["AWF_TEST_ROOT"])
claim = json.loads(os.environ["AWF_TEST_CLAIM"])
store = FileArtifactStore(root)
artifacts = [
    store.read_artifact("lease-task", "detect_conflict-integration_conflict_report"),
    store.read_artifact("lease-task", "authorize-integration_execution_authorization"),
    store.read_artifact("lease-task", "integration_approved_patch-integration_approved_patch"),
]
result = IntegrationExecutorRunner().run(
    ContextPackage(
        task_id="lease-task",
        stage_id="integrate",
        role="integrator",
        runner="integration_executor",
        input_artifacts=artifacts,
        metadata={
            "artifact_store_root": str(root),
            "task": {
                "scheduler_claim": {
                    "lease_owner": claim["lease_owner"],
                    "lease_generation": claim["lease_generation"],
                    "queue_generation": claim["generation"],
                }
            },
        },
    )
)
(root / "unexpected_executor_result.json").write_text(
    json.dumps({"status": result.status.value, "message": result.message}),
    encoding="utf-8",
)
sys.exit(0 if result.status.value == "success" else 4)
""",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update(
            {
                "AWF_TEST_ROOT": str(temp_dir),
                "AWF_TEST_CLAIM": json.dumps(
                    {
                        "lease_owner": old_claim.lease_owner,
                        "lease_generation": old_claim.lease_generation,
                        "generation": old_claim.generation,
                    }
                ),
                "AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS": "1",
                "AGENT_WORKFLOW_INTEGRATION_FAILPOINT": failpoint,
            }
        )
        crashed = subprocess.run(
            [sys.executable, str(crash_runner)],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
        )
        assert crashed.returncode == 88, crashed
        assert not (temp_dir / "unexpected_executor_result.json").exists()
        assert queue.recover_expired_leases(now=time.time() + 31) == ["lease-task"]
        new_claim = queue.claim_next(owner="worker-b", lease_seconds=60)
        assert new_claim is not None
        assert new_claim.lease_generation > old_generation
        store = FileArtifactStore(temp_dir)
        current_auth = store.read_artifact("lease-task", "authorize-integration_execution_authorization")
        winner = IntegrationExecutorRunner().run(
            ContextPackage(
                task_id="lease-task",
                stage_id="integrate",
                role="integrator",
                runner="integration_executor",
                input_artifacts=[conflict, current_auth, patch],
                metadata={
                    "artifact_store_root": str(temp_dir),
                    "task": {
                        "scheduler_claim": {
                            "lease_owner": new_claim.lease_owner,
                            "lease_generation": new_claim.lease_generation,
                            "queue_generation": new_claim.generation,
                        }
                    },
                },
            )
        )
        assert winner.status is StageResultStatus.SUCCESS, winner.message
        for artifact in winner.artifacts:
            store.write_artifact(artifact)
        post = IntegrationPostValidationRunner().run(
            ContextPackage(
                task_id="lease-task",
                stage_id="post_validate",
                role="validator",
                runner="integration_post_validate",
                input_artifacts=winner.artifacts,
                metadata={
                    "artifact_store_root": str(temp_dir),
                    "task": {
                        "scheduler_claim": {
                            "lease_owner": new_claim.lease_owner,
                            "lease_generation": new_claim.lease_generation,
                            "queue_generation": new_claim.generation,
                        }
                    },
                },
            )
        )
        events = FileEventStore(temp_dir).list("lease-task")
        event_types = [event.event_type for event in events]
        auth_store = json.loads(_authorization_store_file(temp_dir).read_text(encoding="utf-8"))
        receipt_files = list((temp_dir / "_scheduler" / "side-effects" / "lease-task").glob("auth.json"))
        workspace = Path(winner.artifacts[1].content["integration_workspace"])
        target_text = (workspace / "src/app/config.ts").read_text(encoding="utf-8")

    assert post.status is StageResultStatus.SUCCESS, post.message
    assert target_text == "after\n"
    assert len(receipt_files) == 1
    assert auth_store["state"] == "consumed"
    assert auth_store["lease_owner"] == "worker-b"
    assert auth_store["lease_generation"] == new_claim.lease_generation
    assert event_types.count("integration_file_written") <= 1
    assert event_types.count("integration_completed") + event_types.count("integration_file_recovered") >= 1
    assert event_types.count("authorization_consumed") == 1


def _minimal_integration_workflow():
    return {
        "workflow_id": "scheduler-ab-integration",
        "entry": "integrate",
        "stages": {
            "integrate": {
                "role": "integrator",
                "runner": "integration_executor",
                "sandbox": "workspace_write",
                "inputs": [
                    "detect_conflict-integration_conflict_report",
                    "authorize-integration_execution_authorization",
                    "integration_approved_patch-integration_approved_patch",
                ],
                "outputs": [
                    "integration_execution_authorization",
                    "integration_execution_result",
                ],
                "on": {"success": "post_validate"},
            },
            "post_validate": {
                "role": "validator",
                "runner": "integration_post_validate",
                "sandbox": "read_only",
                "inputs": [
                    "integrate-integration_execution_result",
                    "authorize-integration_execution_authorization",
                ],
                "outputs": [
                    "integration_execution_authorization",
                    "post_integration_validation_result",
                ],
                "on": {"success": "done"},
            },
            "done": {"terminal": True},
        },
    }


def _write_scheduler_ab_worker_script(path: Path) -> None:
    path.write_text(
        """
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from agent_workflow_sdk import SchedulerConfig, WorkflowScheduler
from agent_workflow_sdk.runners.integration_pipeline_runner import register_integration_pipeline_runners
from agent_workflow_sdk.runners.registry import RunnerRegistry

root = Path(sys.argv[1])
owner = sys.argv[2]
workflow_path = Path(sys.argv[3])
out_path = Path(sys.argv[4])
registry = RunnerRegistry()
register_integration_pipeline_runners(registry)
scheduler = WorkflowScheduler(
    root=root,
    workflow=json.loads(workflow_path.read_text(encoding="utf-8")),
    runners=registry,
    config=SchedulerConfig(max_active_tasks=1, lease_seconds=1, heartbeat_interval_seconds=1),
)
started_at = datetime.now(timezone.utc).isoformat()
report = scheduler.run_until_idle(owner=owner)
out_path.write_text(
    json.dumps(
        {
            "pid": os.getpid(),
            "command": sys.argv,
            "owner": owner,
            "started_at": started_at,
            "ended_at": datetime.now(timezone.utc).isoformat(),
            "report": report.to_dict(),
        },
        indent=2,
        sort_keys=True,
    ),
    encoding="utf-8",
)
""",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "failpoint",
    [
        "after_reservation_before_workspace_create",
        "after_workspace_create_before_target_file_write",
        "after_target_file_write_before_side_effect_receipt",
        "after_side_effect_receipt_before_execution_artifact",
        "after_execution_artifact_before_post_validation",
    ],
)
def test_scheduler_ab_e2e_recovers_executor_os_process_crash_windows(monkeypatch, failpoint):
    monkeypatch.setenv("AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS", "1")
    with workspace_temp_dir() as temp_dir:
        _write_executor_takeover_artifacts(temp_dir)
        workflow_path = temp_dir / "workflow.json"
        workflow_path.write_text(json.dumps(_minimal_integration_workflow(), indent=2), encoding="utf-8")
        registry = RunnerRegistry()
        register_integration_pipeline_runners(registry)
        scheduler = WorkflowScheduler(
            root=temp_dir,
            workflow=_minimal_integration_workflow(),
            runners=registry,
            config=SchedulerConfig(max_active_tasks=1, lease_seconds=1, heartbeat_interval_seconds=1),
        )
        scheduler.task_store.create(TaskSession(task_id="lease-task", current_stage="integrate"))
        scheduler.checkpoint_store.save(
            TaskCheckpoint(
                task_id="lease-task",
                workflow_id="scheduler-ab-integration",
                current_stage="integrate",
                status=TaskStatus.PENDING,
            )
        )
        scheduler.queue.enqueue(TaskSession(task_id="lease-task", current_stage="integrate"))
        worker_script = temp_dir / "scheduler_worker.py"
        _write_scheduler_ab_worker_script(worker_script)
        env_a = os.environ.copy()
        env_a["PYTHONPATH"] = str(Path.cwd() / "src")
        env_a["AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS"] = "1"
        env_a["AGENT_WORKFLOW_INTEGRATION_FAILPOINT"] = failpoint
        process_a_out = temp_dir / "process-a.json"
        process_a_handle = subprocess.Popen(
            [sys.executable, str(worker_script), str(temp_dir), "worker-a", str(workflow_path), str(process_a_out)],
            cwd=Path.cwd(),
            env=env_a,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        process_a_stdout, process_a_stderr = process_a_handle.communicate(timeout=30)
        process_a_returncode = process_a_handle.returncode
        expiry_deadline = time.time() + 5
        while time.time() < expiry_deadline:
            queue_record = next(item for item in scheduler.queue.list_records() if item.task_id == "lease-task")
            if queue_record.lease_expires_at <= time.time():
                break
            time.sleep(0.05)
        assert queue_record.lease_expires_at <= time.time()
        env_b = os.environ.copy()
        env_b["PYTHONPATH"] = str(Path.cwd() / "src")
        process_b_out = temp_dir / "process-b.json"
        process_b = subprocess.run(
            [sys.executable, str(worker_script), str(temp_dir), "worker-b", str(workflow_path), str(process_b_out)],
            cwd=Path.cwd(),
            env=env_b,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        task = scheduler.task_store.load("lease-task")
        checkpoint = scheduler.checkpoint_store.load("lease-task")
        queue_record = next(item for item in scheduler.queue.list_records() if item.task_id == "lease-task")
        events = FileEventStore(temp_dir).list("lease-task")
        event_types = [event.event_type for event in events]
        auth_store = json.loads(_authorization_store_file(temp_dir).read_text(encoding="utf-8"))
        process_b_record = json.loads(process_b_out.read_text(encoding="utf-8"))
        stage_runs = task.stage_runs

    assert process_a_returncode == 88, (process_a_stdout, process_a_stderr)
    assert not process_a_out.exists()
    assert process_b.returncode == 0, process_b
    assert process_b_record["pid"] != process_a_handle.pid
    assert process_b_record["report"]["tasks_completed"] == 1
    assert task.status is TaskStatus.COMPLETED
    assert task.current_stage == "done"
    assert checkpoint.status is TaskStatus.COMPLETED
    assert checkpoint.current_stage == "done"
    assert queue_record.status == "completed"
    assert auth_store["state"] == "consumed"
    assert auth_store["lease_owner"] == "worker-b"
    assert int(auth_store["lease_generation"]) > int(auth_store["previous_lease_generation"])
    assert event_types.count("scheduler_task_completed") == 1
    assert event_types.count("authorization_consumed") == 1
    assert event_types.count("integration_file_written") <= 1
    assert any(event.event_type == "lease_expired" for event in events)
    assert all(run.run_id for run in stage_runs)
    assert all(run.attempt >= 1 for run in stage_runs)
    assert [run.stage_id for run in stage_runs] == ["integrate", "post_validate"]


def test_post_validation_stale_worker_takeover_fences_authorization_terminal_transition(monkeypatch):
    monkeypatch.setenv("AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS", "1")
    with workspace_temp_dir() as temp_dir:
        conflict, auth, patch = _write_executor_takeover_artifacts(temp_dir)
        executor_result = IntegrationExecutorRunner().run(
            ContextPackage(
                task_id="lease-task",
                stage_id="integrate",
                role="integrator",
                runner="integration_executor",
                input_artifacts=[conflict, auth, patch],
                metadata={"artifact_store_root": str(temp_dir)},
            )
        )
        assert executor_result.status is StageResultStatus.SUCCESS
        store = FileArtifactStore(temp_dir)
        for artifact in executor_result.artifacts:
            store.write_artifact(artifact)
        reserved_auth = store.read_artifact("lease-task", "authorize-integration_execution_authorization")
        execution = store.read_artifact("lease-task", "integrate-integration_execution_result")
        queue = FilePersistentTaskQueue(temp_dir)
        queue.enqueue(TaskSession(task_id="lease-task", current_stage="post_validate"))
        old_claim = queue.claim_next(owner="worker-a", lease_seconds=1)
        assert old_claim is not None
        wait_dir = temp_dir / "terminal-wait"

        def run_post_validation(owner_claim, wait: bool):
            metadata = {
                "artifact_store_root": str(temp_dir),
                "task": {
                    "scheduler_claim": {
                        "lease_owner": owner_claim.lease_owner,
                        "lease_generation": owner_claim.lease_generation,
                        "queue_generation": owner_claim.generation,
                    }
                },
            }
            if wait:
                metadata["test_integration_boundary_wait"] = {
                    "action": "authorization_terminal_transition",
                    "dir": str(wait_dir),
                    "timeout_seconds": 20,
                }
            return IntegrationPostValidationRunner().run(
                ContextPackage(
                    task_id="lease-task",
                    stage_id="post_validate",
                    role="validator",
                    runner="integration_post_validate",
                    input_artifacts=[execution, reserved_auth],
                    metadata=metadata,
                )
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            stale_future = executor.submit(run_post_validation, old_claim, True)
            ready_path = wait_dir / "authorization_terminal_transition.ready"
            deadline = time.time() + 10
            while not ready_path.exists() and time.time() < deadline:
                time.sleep(0.02)
            assert ready_path.exists()
            assert queue.recover_expired_leases(now=time.time() + 2) == ["lease-task"]
            new_claim = queue.claim_next(owner="worker-b", lease_seconds=60)
            assert new_claim is not None
            winner = run_post_validation(new_claim, False)
            (wait_dir / "authorization_terminal_transition.release").write_text("release", encoding="utf-8")
            stale = stale_future.result(timeout=10)

        auth_store = json.loads(_authorization_store_file(temp_dir).read_text(encoding="utf-8"))
        event_types = [event.event_type for event in FileEventStore(temp_dir).list("lease-task")]

    assert winner.status is StageResultStatus.SUCCESS
    assert stale.status is StageResultStatus.FAILED
    assert "scheduler lease fence" in stale.message or "could not be persisted" in stale.message
    assert auth_store["state"] == "consumed"
    assert auth_store["lease_owner"] == "worker-b"
    assert auth_store["lease_generation"] == new_claim.lease_generation
    assert auth_store["terminal_fence"]["lease_owner"] == "worker-b"
    assert event_types.count("authorization_consumed") == 1


def test_executor_recovers_from_side_effect_receipt_without_rewriting_workspace():
    with workspace_temp_dir() as temp_dir:
        baseline = temp_dir / "baseline"
        (baseline / "src/app").mkdir(parents=True)
        (baseline / "src/app/config.ts").write_text("base\n", encoding="utf-8")
        scope = "scope"
        workspace = temp_dir / "_integration" / "receipt-recovery" / scope / "workspace"
        (workspace / "src/app").mkdir(parents=True)
        (workspace / "src/app/config.ts").write_text("after\n", encoding="utf-8")
        expected_owner = {
            "owner": "agent-workflow-sdk",
            "task_id": "receipt-recovery",
            "scope_sha256": scope,
            "workspace": str(workspace.resolve()),
        }
        (workspace / ".agent-workflow-integration-owner.json").write_text(
            json.dumps(expected_owner, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        owner_receipt = temp_dir / "_integration" / "ownership" / "receipt-recovery" / f"{scope}-workspace.json"
        owner_receipt.parent.mkdir(parents=True)
        owner_receipt.write_text(
            json.dumps(expected_owner, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        store = FileArtifactStore(temp_dir)
        baseline_sha = _workspace_sha256(baseline)
        after_sha = hashlib.sha256(b"after\n").hexdigest()
        conflict = store.write_artifact(
            Artifact(
                task_id="receipt-recovery",
                artifact_id="detect_conflict-integration_conflict_report",
                stage_id="detect_conflict",
                name="integration_conflict_report",
                kind="integration_conflict_report",
                schema="integration_conflict_report",
                content={
                    "task_id": "receipt-recovery",
                    "baseline_workspace": str(baseline),
                    "target_file": "src/app/config.ts",
                    "current_scope_hash": scope,
                    "baseline_sha": baseline_sha,
                },
            )
        )
        patch = store.write_artifact(
            Artifact(
                task_id="receipt-recovery",
                artifact_id="integration_approved_patch-integration_approved_patch",
                stage_id="integration_approved_patch",
                name="integration_approved_patch",
                kind="integration_approved_patch",
                schema="integration_approved_patch",
                content={
                    "task_id": "receipt-recovery",
                    "target_file": "src/app/config.ts",
                    "before_content_sha256": hashlib.sha256(b"base\n").hexdigest(),
                    "after_content": "after\n",
                    "after_content_sha256": after_sha,
                    "scope_sha256": scope,
                    "baseline_sha": baseline_sha,
                    "unified_diff": "",
                },
            )
        )
        conflict_sha = hashlib.sha256(
            json.dumps(conflict.content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        patch_sha = hashlib.sha256(
            json.dumps(patch.content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        auth = store.write_artifact(
            Artifact(
                task_id="receipt-recovery",
                artifact_id="authorize-integration_execution_authorization",
                stage_id="authorize",
                name="integration_execution_authorization",
                kind="integration_execution_authorization",
                schema="integration_execution_authorization",
                content={
                    "task_id": "receipt-recovery",
                    "authorization_id": "auth",
                    "state": "ready",
                    "status": "authorized",
                    "scope_sha256": scope,
                    "baseline_sha": baseline_sha,
                    "approved_patch_artifact_ref": patch.artifact_id,
                    "approved_patch_sha256": patch_sha,
                    "conflict_report_ref": conflict.artifact_id,
                    "conflict_report_sha256": conflict_sha,
                    "integration_workspace": str(workspace.resolve()),
                    "consumed": False,
                },
            )
        )
        auth_dir = _authorization_store_file(temp_dir, "receipt-recovery").parent
        auth_dir.mkdir(parents=True)
        (auth_dir / "auth.json").write_text(
            json.dumps(
                {
                    "authorization_id": "auth",
                    "task_id": "receipt-recovery",
                    "state": "reserved",
                    "generation": 2,
                    "scope_sha256": scope,
                    "baseline_sha": baseline_sha,
                    "approved_patch_artifact_ref": patch.artifact_id,
                    "approved_patch_sha256": patch_sha,
                    "conflict_report_ref": conflict.artifact_id,
                    "conflict_report_sha256": conflict_sha,
                    "integration_workspace": str(workspace.resolve()),
                    "lease_owner": "worker-a",
                    "lease_generation": 0,
                    "one_shot": True,
                }
            ),
            encoding="utf-8",
        )
        queue = FilePersistentTaskQueue(temp_dir)
        queue.enqueue(TaskSession(task_id="receipt-recovery", current_stage="integrate"))
        claim = queue.claim_next(owner="worker-b", lease_seconds=60)
        assert claim is not None
        receipt_dir = temp_dir / "_scheduler" / "side-effects" / "receipt-recovery"
        receipt_dir.mkdir(parents=True)
        receipt_path = receipt_dir / "auth.json"
        receipt = {
            "path": str(receipt_path),
            "authorization_id": "auth",
            "task_id": "receipt-recovery",
            "target_file": "src/app/config.ts",
            "before_sha256": hashlib.sha256(b"base\n").hexdigest(),
            "after_sha256": after_sha,
            "workspace_sha256": _workspace_sha256(workspace),
        }
        receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
        before_workspace_sha = _workspace_sha256(workspace)

        result = IntegrationExecutorRunner().run(
            ContextPackage(
                task_id="receipt-recovery",
                stage_id="integrate",
                role="integrator",
                runner="integration_executor",
                input_artifacts=[conflict, auth, patch],
                metadata={
                    "artifact_store_root": str(temp_dir),
                    "task": {
                            "scheduler_claim": {
                                "lease_owner": claim.lease_owner,
                                "lease_generation": claim.lease_generation,
                                "queue_generation": claim.generation,
                            }
                        },
                    },
            )
        )
        after_workspace_sha = _workspace_sha256(workspace)

    assert result.status is StageResultStatus.SUCCESS
    assert before_workspace_sha == after_workspace_sha
    assert result.artifacts[1].content["recovered_from_side_effect_receipt"] is True
    assert result.artifacts[1].content["side_effect_receipt"]["workspace_sha256"] == after_workspace_sha


def test_post_validation_rejects_subprocess_target_tamper():
    with workspace_temp_dir() as temp_dir:
        workspace = temp_dir / "workspace"
        (workspace / "src/app").mkdir(parents=True)
        (workspace / "src/app/config.ts").write_text("expected\n", encoding="utf-8")
        expected_sha = hashlib.sha256(b"expected\n").hexdigest()
        store = FileArtifactStore(temp_dir)
        execution = store.write_artifact(
            Artifact(
                task_id="post-tamper",
                artifact_id="integrate-integration_execution_result",
                stage_id="integrate",
                name="integration_execution_result",
                kind="integration_execution_result",
                schema="integration_execution_result",
                content={
                    "task_id": "post-tamper",
                    "status": "completed",
                    "authorization_artifact_ref": "authorize-integration_execution_authorization",
                    "approved_patch_content_sha256": "patch-sha",
                    "integration_workspace": str(workspace),
                    "target_file": "src/app/config.ts",
                    "after_content_sha256": expected_sha,
                    "workspace_write_performed": True,
                },
            )
        )
        auth = store.write_artifact(
            Artifact(
                task_id="post-tamper",
                artifact_id="authorize-integration_execution_authorization",
                stage_id="authorize",
                name="integration_execution_authorization",
                kind="integration_execution_authorization",
                schema="integration_execution_authorization",
                content={
                    "task_id": "post-tamper",
                    "state": "reserved",
                    "status": "authorized",
                    "approved_patch_sha256": "patch-sha",
                    "consumed": False,
                },
            )
        )
        _write_reserved_authorization_store(
            temp_dir,
            "post-tamper",
            "authorize-integration_execution_authorization",
        )
        result = IntegrationPostValidationRunner().run(
            ContextPackage(
                task_id="post-tamper",
                stage_id="post_validate",
                role="validator",
                runner="integration_post_validate",
                input_artifacts=[execution, auth],
                metadata={
                    "artifact_store_root": str(temp_dir),
                    "stage": {
                        "metadata": {
                            "argv": [
                                sys.executable,
                                "-c",
                                "from pathlib import Path\nPath('src/app/config.ts').write_text('tampered\\n', encoding='utf-8')\nprint('post validation target sha')",
                            ],
                            "expected_stdout": "post validation target sha",
                        }
                    },
                },
            )
        )

    assert result.status is StageResultStatus.FAILED
    assert result.artifacts[0].content["state"] == "failed_requires_reapproval"
    assert result.artifacts[1].content["actual_after_content_sha256_after_run"] != expected_sha


def test_post_validation_rejects_subprocess_workspace_tamper():
    with workspace_temp_dir() as temp_dir:
        workspace = temp_dir / "workspace"
        (workspace / "src/app").mkdir(parents=True)
        (workspace / "src/app/config.ts").write_text("expected\n", encoding="utf-8")
        expected_sha = hashlib.sha256(b"expected\n").hexdigest()
        store = FileArtifactStore(temp_dir)
        execution = store.write_artifact(
            Artifact(
                task_id="post-workspace-tamper",
                artifact_id="integrate-integration_execution_result",
                stage_id="integrate",
                name="integration_execution_result",
                kind="integration_execution_result",
                schema="integration_execution_result",
                content={
                    "task_id": "post-workspace-tamper",
                    "status": "completed",
                    "authorization_artifact_ref": "authorize-integration_execution_authorization",
                    "approved_patch_content_sha256": "patch-sha",
                    "integration_workspace": str(workspace),
                    "target_file": "src/app/config.ts",
                    "after_content_sha256": expected_sha,
                    "workspace_write_performed": True,
                },
            )
        )
        auth = store.write_artifact(
            Artifact(
                task_id="post-workspace-tamper",
                artifact_id="authorize-integration_execution_authorization",
                stage_id="authorize",
                name="integration_execution_authorization",
                kind="integration_execution_authorization",
                schema="integration_execution_authorization",
                content={
                    "task_id": "post-workspace-tamper",
                    "authorization_id": "auth",
                    "state": "reserved",
                    "status": "authorized",
                    "approved_patch_sha256": "patch-sha",
                    "consumed": False,
                },
            )
        )
        _write_reserved_authorization_store(temp_dir, "post-workspace-tamper")
        result = IntegrationPostValidationRunner().run(
            ContextPackage(
                task_id="post-workspace-tamper",
                stage_id="post_validate",
                role="validator",
                runner="integration_post_validate",
                input_artifacts=[execution, auth],
                metadata={
                    "artifact_store_root": str(temp_dir),
                    "stage": {
                        "metadata": {
                            "argv": [
                                sys.executable,
                                "-c",
                                "from pathlib import Path\nPath('src/app/extra.ts').write_text('tamper\\n', encoding='utf-8')\nprint('post validation target sha')",
                            ],
                            "expected_stdout": "post validation target sha",
                        }
                    },
                },
            )
        )

    assert result.status is StageResultStatus.FAILED
    assert result.artifacts[0].content["state"] == "failed_requires_reapproval"
    assert result.artifacts[1].content["workspace_sha256_after_run"] != result.artifacts[1].content["workspace_sha256_before_run"]


def test_revalidation_rejects_subprocess_workspace_tamper():
    with workspace_temp_dir() as temp_dir:
        baseline = temp_dir / "baseline"
        (baseline / "src/app").mkdir(parents=True)
        (baseline / "src/app/config.ts").write_text("base\n", encoding="utf-8")
        store = FileArtifactStore(temp_dir)
        conflict = store.write_artifact(
            Artifact(
                task_id="revalidation-workspace-tamper",
                artifact_id="detect_conflict-integration_conflict_report",
                stage_id="detect_conflict",
                name="integration_conflict_report",
                kind="integration_conflict_report",
                schema="integration_conflict_report",
                content={
                    "task_id": "revalidation-workspace-tamper",
                    "baseline_workspace": str(baseline),
                    "target_file": "src/app/config.ts",
                    "current_scope_hash": "scope",
                    "baseline_sha": "baseline",
                },
            )
        )
        approval = store.write_artifact(
            Artifact(
                task_id="revalidation-workspace-tamper",
                artifact_id="integration_approval_decision-approval_decision",
                stage_id="integration_approval_decision",
                name="approval_decision",
                kind="approval_decision",
                schema="approval_decision",
                content={
                    "task_id": "revalidation-workspace-tamper",
                    "status": "approved",
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                },
            )
        )
        patch = store.write_artifact(
            Artifact(
                task_id="revalidation-workspace-tamper",
                artifact_id="integration_approved_patch-integration_approved_patch",
                stage_id="integration_approved_patch",
                name="integration_approved_patch",
                kind="integration_approved_patch",
                schema="integration_approved_patch",
                content={
                    "task_id": "revalidation-workspace-tamper",
                    "status": "approved",
                    "target_file": "src/app/config.ts",
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                    "before_content": "base\n",
                    "before_content_sha256": hashlib.sha256(b"base\n").hexdigest(),
                    "after_content": "right\n",
                    "after_content_sha256": hashlib.sha256(b"right\n").hexdigest(),
                    "unified_diff": "right",
                },
            )
        )
        spec = store.write_artifact(
            Artifact(
                task_id="revalidation-workspace-tamper",
                artifact_id="integration_revalidation_spec-integration_revalidation_spec",
                stage_id="integration_revalidation_spec",
                name="integration_revalidation_spec",
                kind="integration_revalidation_spec",
                schema="integration_revalidation_spec",
                content={
                    "task_id": "revalidation-workspace-tamper",
                    "scope_sha256": "scope",
                    "baseline_sha": "baseline",
                    "argv": [
                        sys.executable,
                        "-c",
                        "from pathlib import Path\nPath('src/app/extra.ts').write_text('tamper\\n', encoding='utf-8')\nprint('ok')",
                    ],
                    "expected_stdout": "ok",
                },
            )
        )
        result = IntegrationRevalidationCheckRunner().run(
            ContextPackage(
                task_id="revalidation-workspace-tamper",
                stage_id="revalidate",
                role="validator",
                runner="integration_revalidation_check",
                input_artifacts=[conflict, approval, patch, spec],
                metadata={"artifact_store_root": str(temp_dir)},
            )
        )

    assert result.status is StageResultStatus.FAILED
    assert result.runner_error is not None
    assert result.runner_error.details.get("all_actual_assertions_passed") is False or "failed" in result.message


def test_executor_rejects_authorization_second_use():
    result = IntegrationExecutorRunner().run(
        ContextPackage(
            task_id="second-use",
            stage_id="integrate",
            role="integrator",
            runner="integration_executor",
            input_artifacts=[
                Artifact(
                    task_id="second-use",
                    artifact_id="detect_conflict-integration_conflict_report",
                    stage_id="detect_conflict",
                    name="integration_conflict_report",
                    kind="integration_conflict_report",
                    schema="integration_conflict_report",
                    content={"task_id": "second-use"},
                ),
                Artifact(
                    task_id="second-use",
                    artifact_id="authorize-integration_execution_authorization",
                    stage_id="authorize",
                    name="integration_execution_authorization",
                    kind="integration_execution_authorization",
                    schema="integration_execution_authorization",
                    content={"task_id": "second-use", "state": "consumed", "consumed": True},
                ),
                Artifact(
                    task_id="second-use",
                    artifact_id="integration_approved_patch-integration_approved_patch",
                    stage_id="integration_approved_patch",
                    name="integration_approved_patch",
                    kind="integration_approved_patch",
                    schema="integration_approved_patch",
                    content={"task_id": "second-use"},
                ),
            ],
        )
    )

    assert result.status is StageResultStatus.FAILED
    assert "not ready for one-shot execution" in result.message


def test_scheduler_revalidation_rejects_empty_expected_assertion(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="integration-revalidation-noop",
                artifact_id="detect_conflict-integration_conflict_report",
                stage_id="detect_conflict",
                name="integration_conflict_report",
                kind="integration_conflict_report",
                schema="integration_conflict_report",
                content={
                    "task_id": "integration-revalidation-noop",
                    "baseline_sha": "baseline-sha",
                    "current_scope_hash": "scope-sha",
                    "workspace_write_performed": False,
                },
            )
        )
        result = main(
            [
                "scheduler-revalidate-integration",
                "--root",
                str(temp_dir),
                "--task-id",
                "integration-revalidation-noop",
                "--arg",
                sys.executable,
                "--arg=-c",
                "--arg",
                "print('noop')",
                "--json",
            ]
        )
        captured = capsys.readouterr()

    assert result == 2
    assert "expected stdout assertion is required" in captured.err


def test_scheduler_revalidation_records_failed_real_command(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(
            temp_dir,
            schema_registry=default_artifact_schema_registry(),
        )
        store.write_artifact(
            Artifact(
                task_id="integration-revalidation-fail",
                artifact_id="detect_conflict-integration_conflict_report",
                stage_id="detect_conflict",
                name="integration_conflict_report",
                kind="integration_conflict_report",
                schema="integration_conflict_report",
                content={
                    "task_id": "integration-revalidation-fail",
                    "checked_at": "2026-07-14T00:00:00+00:00",
                    "integration_mode": "serial",
                    "project_key": "common-park",
                    "baseline_sha": "baseline-sha",
                    "baseline_workspace": "",
                    "left_task": {},
                    "right_task": {},
                    "overlapping_files": ["src/app/config.ts"],
                    "actual_overlapping_file_count": 1,
                    "common_baseline_verified": True,
                    "conflict_detected": True,
                    "integration_performed": False,
                    "revalidation_required": True,
                    "old_approval_valid": False,
                    "old_authorization_valid": False,
                    "new_approval_required": True,
                    "approval_artifact": {},
                    "authorization_artifact": {},
                    "workspace_write_performed": False,
                    "original_workspace_modified": False,
                    "current_scope_hash": "scope-sha",
                },
            )
        )

        assert main(
            [
                "scheduler-revalidate-integration",
                "--root",
                str(temp_dir),
                "--task-id",
                "integration-revalidation-fail",
                "--arg",
                sys.executable,
                "--arg=-c",
                "--arg",
                "import sys; sys.exit(7)",
                "--expect-stdout",
                "will-not-run",
                "--json",
            ]
        ) == 0
        output = json.loads(capsys.readouterr().out)
        result_exists = (
            temp_dir
            / "integration-revalidation-fail"
            / "artifacts"
            / "integration_revalidation-integration_revalidation_result.json"
        ).exists()

    assert output["status"] == "spec_registered"
    assert output["validation_execution_count"] == 0
    assert not result_exists


def test_scheduler_revalidation_argv_does_not_invoke_shell_metacharacters(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(
            temp_dir,
            schema_registry=default_artifact_schema_registry(),
        )
        store.write_artifact(
            Artifact(
                task_id="integration-revalidation-argv-safe",
                artifact_id="detect_conflict-integration_conflict_report",
                stage_id="detect_conflict",
                name="integration_conflict_report",
                kind="integration_conflict_report",
                schema="integration_conflict_report",
                content={
                    "task_id": "integration-revalidation-argv-safe",
                    "checked_at": "2026-07-14T00:00:00+00:00",
                    "integration_mode": "serial",
                    "project_key": "common-park",
                    "baseline_sha": "baseline-sha",
                    "baseline_workspace": "",
                    "left_task": {},
                    "right_task": {},
                    "overlapping_files": ["src/app/config.ts"],
                    "actual_overlapping_file_count": 1,
                    "common_baseline_verified": True,
                    "conflict_detected": True,
                    "integration_performed": False,
                    "revalidation_required": True,
                    "old_approval_valid": False,
                    "old_authorization_valid": False,
                    "new_approval_required": True,
                    "approval_artifact": {},
                    "authorization_artifact": {},
                    "workspace_write_performed": False,
                    "original_workspace_modified": False,
                    "current_scope_hash": "scope-sha",
                },
            )
        )
        injected = temp_dir / "should-not-exist.txt"

        assert main(
            [
                "scheduler-revalidate-integration",
                "--root",
                str(temp_dir),
                "--task-id",
                "integration-revalidation-argv-safe",
                "--arg",
                sys.executable,
                "--arg=-c",
                "--arg",
                "import sys; print(sys.argv[1])",
                "--arg",
                f"literal & echo hacked > {injected}",
                "--expect-stdout",
                "literal & echo hacked",
                "--json",
            ]
        ) == 0
        output = json.loads(capsys.readouterr().out)

    assert output["status"] == "spec_registered"
    assert output["validation_execution_count"] == 0
    assert not injected.exists()


def test_scheduler_integration_tamper_detection_blocks_fake_hashes(capsys):
    with workspace_temp_dir() as temp_dir:
        baseline = temp_dir / "baseline-common-park"
        left_workspace = temp_dir / "common-park-left"
        right_workspace = temp_dir / "common-park-right"
        for workspace in (baseline, left_workspace, right_workspace):
            (workspace / "src/app").mkdir(parents=True)
        (baseline / "src/app/config.ts").write_text("base\n", encoding="utf-8")
        (left_workspace / "src/app/config.ts").write_text("left\n", encoding="utf-8")
        (right_workspace / "src/app/config.ts").write_text("right\n", encoding="utf-8")
        actual_baseline_sha = _workspace_sha256(baseline)
        workflow_path = temp_dir / "integration-tamper-workflow.json"
        workflow_path.write_text(
            json.dumps(
                {
                    "workflow_id": "integration-tamper",
                    "entry": "integrate",
                    "stages": {
                        "integrate": {
                            "role": "integrator",
                            "runner": "integration_conflict_check",
                            "sandbox": "read_only",
                            "metadata": {
                                "resource": "validation_process",
                                "project_key": "common-park",
                                "baseline_sha": "forged-baseline",
                                "baseline_workspace": str(baseline),
                                "target_file": "src/app/config.ts",
                                "left_task": {
                                    "task_id": "parallel-dev-a",
                                    "workspace": str(left_workspace),
                                    "baseline_sha": actual_baseline_sha,
                                    "patch_sha256": "forged-left-patch",
                                },
                                "right_task": {
                                    "task_id": "parallel-dev-b",
                                    "workspace": str(right_workspace),
                                    "baseline_sha": actual_baseline_sha,
                                },
                            },
                            "outputs": [
                                "integration_conflict_report",
                                "revalidation_request",
                                "approval_invalidation_report",
                                "integration_execution_gate_report",
                            ],
                            "on": {"success": "done", "needs_human": "waiting_approval"},
                        },
                        "waiting_approval": {"terminal": True, "status": "needs_human"},
                        "done": {"terminal": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        assert main(
            [
                "scheduler-submit",
                "--root",
                str(temp_dir),
                "--task-id",
                "integration-tamper",
                "--stage",
                "integrate",
                "--project-key",
                "common-park",
                "--integration-serial",
            ]
        ) == 0
        capsys.readouterr()
        assert main(
            [
                "scheduler-run",
                "--root",
                str(temp_dir),
                "--workflow",
                str(workflow_path),
            ]
        ) == 0
        report = json.loads(
            (
                temp_dir
                / "integration-tamper"
                / "artifacts"
                / "integrate-integration_conflict_report.json"
            ).read_text(encoding="utf-8")
        )
        gate = json.loads(
            (
                temp_dir
                / "integration-tamper"
                / "artifacts"
                / "integrate-integration_execution_gate_report.json"
            ).read_text(encoding="utf-8")
        )

    assert "Waiting: 1" in capsys.readouterr().out
    assert report["content"]["baseline_tamper_detected"] is True
    assert report["content"]["patch_tamper_detected"] is True
    assert gate["content"]["execution_allowed"] is False


def _workflow_for_cli() -> dict:
    return {
        "workflow_id": "scheduled-cli",
        "entry": "work",
        "stages": {
            "work": {
                "role": "worker",
                "runner": "mock",
                "outputs": ["result"],
                "on": {"success": "done"},
            },
            "done": {"terminal": True},
        },
    }
