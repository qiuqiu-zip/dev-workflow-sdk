from __future__ import annotations

import json
import os
import shutil
import hashlib
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.core.models import Artifact, ContextPackage, RunEvent, TaskCheckpoint, TaskSession
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore
from agent_workflow_sdk.memory.context_builder import ContextBuilder
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.lock_store import FileTaskLockStore, TaskLockAlreadyExists
from agent_workflow_sdk.memory.task_store import FileTaskStore
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.registry import RunnerRegistry
from agent_workflow_sdk.workflow.engine import WorkflowEngine
from agent_workflow_sdk.workflow.retry_policy import RetryPolicy
from agent_workflow_sdk.workflow.validator import WorkflowValidator

QUEUE_STATUS_QUEUED = "queued"
QUEUE_STATUS_RUNNING = "running"
QUEUE_STATUS_COMPLETED = "completed"
QUEUE_STATUS_FAILED = "failed"
QUEUE_STATUS_WAITING = "waiting"


_QUEUE_MUTEX_REGISTRY_LOCK = threading.Lock()
_QUEUE_MUTEX_REGISTRY: dict[str, threading.RLock] = {}


def _queue_mutex_for_path(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _QUEUE_MUTEX_REGISTRY_LOCK:
        mutex = _QUEUE_MUTEX_REGISTRY.get(key)
        if mutex is None:
            mutex = threading.RLock()
            _QUEUE_MUTEX_REGISTRY[key] = mutex
        return mutex


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _terminate_process(pid: int, timeout_seconds: float = 5.0) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        else:
            os.kill(pid, signal.SIGTERM)
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            if not FileTaskLockStore._pid_alive(pid):
                return True
            time.sleep(0.1)
        if os.name != "nt":
            os.kill(pid, signal.SIGKILL)
        return not FileTaskLockStore._pid_alive(pid)
    except Exception:
        return not FileTaskLockStore._pid_alive(pid)


@dataclass(slots=True)
class SchedulerConfig:
    max_active_tasks: int = 3
    max_model_calls: int = 2
    max_validation_processes: int = 2
    lease_seconds: int = 300
    heartbeat_interval_seconds: int = 30


@dataclass(slots=True)
class QueueRecord:
    task_id: str
    status: str = QUEUE_STATUS_QUEUED
    priority: int = 0
    submitted_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    lease_owner: str = ""
    lease_expires_at: float = 0.0
    generation: int = 0
    lease_generation: int = 0
    attempts: int = 0
    dedupe_key: str = ""
    project_key: str = ""
    integration_serial: bool = False
    last_error: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "priority": self.priority,
            "submitted_at": self.submitted_at,
            "updated_at": self.updated_at,
            "lease_owner": self.lease_owner,
            "lease_expires_at": self.lease_expires_at,
            "generation": self.generation,
            "lease_generation": self.lease_generation,
            "attempts": self.attempts,
            "dedupe_key": self.dedupe_key,
            "project_key": self.project_key,
            "integration_serial": self.integration_serial,
            "last_error": self.last_error,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QueueRecord":
        return cls(
            task_id=str(data["task_id"]),
            status=str(data.get("status", QUEUE_STATUS_QUEUED)),
            priority=int(data.get("priority", 0)),
            submitted_at=str(data.get("submitted_at") or _utc_now()),
            updated_at=str(data.get("updated_at") or _utc_now()),
            lease_owner=str(data.get("lease_owner", "")),
            lease_expires_at=float(data.get("lease_expires_at", 0.0)),
            generation=int(data.get("generation", 0)),
            lease_generation=int(data.get("lease_generation", 0)),
            attempts=int(data.get("attempts", 0)),
            dedupe_key=str(data.get("dedupe_key", "")),
            project_key=str(data.get("project_key", "")),
            integration_serial=bool(data.get("integration_serial", False)),
            last_error=str(data.get("last_error", "")),
            metadata=dict(data.get("metadata", {})),
        )


class FilePersistentTaskQueue:
    """File-backed queue for local scheduler runs."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.queue_dir = self.root / "_scheduler"
        self.queue_path = self.queue_dir / "queue.json"
        self.backup_path = self.queue_dir / "queue.json.bak"
        self.recovery_path = self.queue_dir / "queue-recovery.json"
        self.lock_events_path = self.queue_dir / "queue-lock-events.jsonl"
        self.lock_path = self.queue_dir / "queue.lock"
        self._mutex = _queue_mutex_for_path(self.lock_path)
        self.last_recovery_status: dict[str, Any] | None = None

    def enqueue(
        self,
        task: TaskSession,
        *,
        priority: int = 0,
        dedupe_key: str = "",
        project_key: str = "",
        integration_serial: bool = False,
        metadata: dict[str, Any] | None = None,
        task_store: FileTaskStore | None = None,
    ) -> tuple[QueueRecord, bool]:
        with self._mutex:
            with self._file_lock():
                records = self._load_unlocked()
                for record in records:
                    if record.task_id == task.task_id or (
                        dedupe_key and record.dedupe_key == dedupe_key
                    ):
                        return record, False
                if task_store is not None and not task_store.exists(task.task_id):
                    task_store.create(task)
                record = QueueRecord(
                    task_id=task.task_id,
                    priority=priority,
                    dedupe_key=dedupe_key,
                    project_key=project_key,
                    integration_serial=integration_serial,
                    metadata=metadata or {},
                )
                records.append(record)
                self._save_unlocked(records)
                return record, True

    def recover_expired_leases(self, now: float | None = None) -> list[str]:
        current = time.time() if now is None else now
        recovered: list[str] = []
        with self._mutex:
            with self._file_lock():
                records = self._load_unlocked()
                for record in records:
                    if (
                        record.status == QUEUE_STATUS_RUNNING
                        and record.lease_expires_at
                        and record.lease_expires_at < current
                    ):
                        record.status = QUEUE_STATUS_QUEUED
                        record.lease_owner = ""
                        record.lease_expires_at = 0.0
                        record.generation += 1
                        record.updated_at = _utc_now()
                        recovered.append(record.task_id)
                if recovered:
                    self._save_unlocked(records)
        return recovered

    def claim_next(
        self,
        *,
        owner: str,
        lease_seconds: int,
        running_project_keys: set[str] | None = None,
        blocked_task_ids: set[str] | None = None,
    ) -> QueueRecord | None:
        running_project_keys = running_project_keys or set()
        blocked_task_ids = blocked_task_ids or set()
        with self._mutex:
            with self._file_lock():
                records = self._load_unlocked()
                running_serial_projects = {
                    record.project_key
                    for record in records
                    if record.status == QUEUE_STATUS_RUNNING
                    and record.integration_serial
                    and record.project_key
                }
                running_serial_projects.update(running_project_keys)
                candidates = sorted(
                    (
                        record
                        for record in records
                        if record.status == QUEUE_STATUS_QUEUED
                        and record.task_id not in blocked_task_ids
                        and not (
                            record.integration_serial
                            and record.project_key
                            and record.project_key in running_serial_projects
                        )
                    ),
                    key=lambda item: (-item.priority, item.submitted_at, item.task_id),
                )
                if not candidates:
                    return None
                record = candidates[0]
                record.status = QUEUE_STATUS_RUNNING
                record.lease_owner = owner
                record.lease_expires_at = time.time() + lease_seconds
                record.attempts += 1
                record.generation += 1
                record.lease_generation = record.generation
                record.metadata["worker_instance_id"] = f"{owner}-instance-{record.lease_generation}"
                record.metadata["attempt_id"] = f"{owner}-{record.task_id}-{record.attempts}-{record.lease_generation}"
                record.updated_at = _utc_now()
                self._save_unlocked(records)
                return QueueRecord.from_dict(record.to_dict())

    def heartbeat(
        self,
        task_id: str,
        *,
        owner: str,
        lease_generation: int,
        lease_seconds: int,
    ) -> bool:
        with self._mutex:
            with self._file_lock():
                records = self._load_unlocked()
                for record in records:
                    if record.task_id != task_id:
                        continue
                    if (
                        record.status != QUEUE_STATUS_RUNNING
                        or record.lease_owner != owner
                        or record.lease_generation != lease_generation
                    ):
                        return False
                    record.lease_expires_at = time.time() + lease_seconds
                    record.updated_at = _utc_now()
                    self._save_unlocked(records)
                    return True
        return False

    def mark(
        self,
        task_id: str,
        status: str,
        *,
        error: str = "",
        owner: str = "",
        lease_generation: int | None = None,
    ) -> None:
        with self._mutex:
            with self._file_lock():
                records = self._load_unlocked()
                for record in records:
                    if record.task_id == task_id:
                        if owner and record.lease_owner != owner:
                            raise RuntimeError("lease owner mismatch")
                        if (
                            lease_generation is not None
                            and record.lease_generation != lease_generation
                        ):
                            raise RuntimeError("lease generation mismatch")
                        record.status = status
                        record.lease_owner = ""
                        record.lease_expires_at = 0.0
                        record.generation += 1
                        record.last_error = error
                        record.updated_at = _utc_now()
                        self._save_unlocked(records)
                        return
            raise KeyError(f"queue record {task_id!r} was not found")

    @contextmanager
    def current_claim_commit(self, claim: dict[str, Any]):
        with self._mutex:
            with self._file_lock():
                records = self._load_unlocked()
                self._assert_current_claim_unlocked(records, claim)
                yield

    def mark_current_claim(
        self,
        status: str,
        *,
        claim: dict[str, Any],
        error: str = "",
    ) -> None:
        with self._mutex:
            with self._file_lock():
                records = self._load_unlocked()
                record = self._assert_current_claim_unlocked(records, claim)
                record.status = status
                record.lease_owner = ""
                record.lease_expires_at = 0.0
                record.generation += 1
                record.last_error = error
                record.updated_at = _utc_now()
                self._save_unlocked(records)

    @staticmethod
    def _assert_current_claim_unlocked(
        records: list[QueueRecord],
        claim: dict[str, Any],
    ) -> QueueRecord:
        task_id = str(claim["task_id"])
        for record in records:
            if record.task_id != task_id:
                continue
            reasons: list[str] = []
            if record.status != QUEUE_STATUS_RUNNING:
                reasons.append("queue_not_running")
            elif not record.lease_expires_at:
                reasons.append("lease_deadline_missing")
            elif record.lease_expires_at <= time.time():
                reasons.append("lease_expired")
            if record.lease_owner != str(claim["worker_id"]):
                reasons.append("lease_owner_mismatch")
            if str(record.metadata.get("worker_instance_id") or "") != str(claim["worker_instance_id"]):
                reasons.append("queue_worker_instance_mismatch")
            if str(record.metadata.get("attempt_id") or "") != str(claim["attempt_id"]):
                reasons.append("queue_attempt_id_mismatch")
            if int(record.lease_generation) != int(claim["lease_generation"]):
                reasons.append("lease_generation_mismatch")
            if int(record.generation) != int(claim["queue_generation"]):
                reasons.append("queue_generation_mismatch")
            if reasons:
                raise RuntimeError("stale_worker_submission_rejected: " + ",".join(reasons))
            return record
        raise RuntimeError("stale_worker_submission_rejected: queue_record_missing")

    def resume_waiting(
        self,
        task_id: str,
        *,
        stage: str,
        metadata: dict[str, Any] | None = None,
    ) -> QueueRecord:
        with self._mutex:
            with self._file_lock():
                records = self._load_unlocked()
                for record in records:
                    if record.task_id != task_id:
                        continue
                    if record.status != QUEUE_STATUS_WAITING:
                        raise RuntimeError(
                            f"queue record {task_id!r} is not waiting"
                        )
                    record.status = QUEUE_STATUS_QUEUED
                    record.lease_owner = ""
                    record.lease_expires_at = 0.0
                    record.generation += 1
                    record.updated_at = _utc_now()
                    record.metadata["resume_stage"] = stage
                    record.metadata["resume_requested_at"] = record.updated_at
                    if metadata:
                        record.metadata.setdefault("resume_metadata", {}).update(metadata)
                    self._save_unlocked(records)
                    return QueueRecord.from_dict(record.to_dict())
            raise KeyError(f"queue record {task_id!r} was not found")

    def list_records(self) -> list[QueueRecord]:
        with self._mutex:
            with self._file_lock():
                return self._load_unlocked()

    def _load_unlocked(self) -> list[QueueRecord]:
        if not self.queue_path.exists():
            return []
        try:
            data = self._read_queue_payload(self.queue_path)
        except Exception as exc:
            data = self._recover_from_backup(exc)
        return [QueueRecord.from_dict(item) for item in data.get("records", [])]

    def _save_unlocked(self, records: list[QueueRecord]) -> None:
        self.queue_dir.mkdir(parents=True, exist_ok=True)
        body = {
            "schema_version": "1.0",
            "records": [record.to_dict() for record in records],
        }
        payload = {**body, "checksum": self._checksum(body)}
        tmp_path = self.queue_path.with_suffix(".json.tmp")
        if self.queue_path.exists():
            shutil.copy2(self.queue_path, self.backup_path)
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.queue_path)
        shutil.copy2(self.queue_path, self.backup_path)

    def _read_queue_payload(self, path: Path) -> dict[str, Any]:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError("queue payload must be an object")
        if data.get("schema_version") != "1.0":
            raise RuntimeError("queue schema_version mismatch")
        records = data.get("records")
        if not isinstance(records, list):
            raise RuntimeError("queue records must be a list")
        expected = data.get("checksum")
        if expected is not None:
            body = {"schema_version": data.get("schema_version"), "records": records}
            actual = self._checksum(body)
            if expected != actual:
                raise RuntimeError("queue checksum mismatch")
        return data

    def _recover_from_backup(self, original_error: Exception) -> dict[str, Any]:
        recovery: dict[str, Any] = {
            "status": "queue_corruption_detected",
            "queue_path": str(self.queue_path),
            "backup_path": str(self.backup_path),
            "error": str(original_error),
            "recovered": False,
            "detected_at": _utc_now(),
        }
        if self.backup_path.exists():
            try:
                data = self._read_queue_payload(self.backup_path)
                shutil.copy2(self.queue_path, self.queue_path.with_suffix(".json.corrupt"))
                shutil.copy2(self.backup_path, self.queue_path)
                recovery["status"] = "queue_corruption_recovered"
                recovery["recovered"] = True
                recovery["record_count"] = len(data.get("records", []))
                self.last_recovery_status = recovery
                self.recovery_path.write_text(
                    json.dumps(recovery, ensure_ascii=False, indent=2, sort_keys=True),
                    encoding="utf-8",
                )
                return data
            except Exception as backup_error:
                recovery["backup_error"] = str(backup_error)
        self.last_recovery_status = recovery
        self.recovery_path.write_text(
            json.dumps(recovery, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        raise RuntimeError("queue_corrupted repair_required") from original_error

    @staticmethod
    def _checksum(payload: dict[str, Any]) -> str:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _file_lock(self, timeout_seconds: float = 30.0):
        return _QueueFileLock(
            self.lock_path,
            timeout_seconds=timeout_seconds,
            audit_path=self.lock_events_path,
        )


class _QueueFileLock:
    def __init__(
        self,
        path: Path,
        timeout_seconds: float,
        audit_path: Path | None = None,
    ) -> None:
        self.path = path
        self.timeout_seconds = timeout_seconds
        self.audit_path = audit_path
        self.fd: int | None = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.timeout_seconds
        waited = False
        while True:
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode("ascii", errors="ignore"))
                self._audit("queue_lock_acquired", {"waited": waited})
                return self
            except (FileExistsError, PermissionError):
                if time.time() >= deadline:
                    self._audit("queue_lock_timeout", {"waited": True})
                    raise TimeoutError(f"queue lock busy: {self.path}")
                waited = True
                time.sleep(0.02)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None
        try:
            self.path.unlink()
            self._audit("queue_lock_released", {})
        except FileNotFoundError:
            pass

    def _audit(self, event_type: str, metadata: dict[str, Any]) -> None:
        if self.audit_path is None:
            return
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        event = {
            "event_type": event_type,
            "created_at": _utc_now(),
            "pid": os.getpid(),
            "lock_path": str(self.path),
            **metadata,
        }
        with self.audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")


def _registry_checksum(payload: dict[str, Any]) -> str:
    clean = dict(payload)
    clean.pop("checksum", None)
    return hashlib.sha256(
        json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _command_hash(argv: list[Any]) -> str:
    normalized = [str(item) for item in argv]
    return hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class WorkerProcessRegistry:
    """Formal scheduler worker-process registry with locked atomic writes."""

    schema_version = "1.0"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.registry_dir = self.root / "_scheduler"
        self.registry_path = self.registry_dir / "child-process-registry.json"
        self.lock_path = self.registry_dir / "child-process-registry.lock"
        self.audit_path = self.registry_dir / "child-process-registry-lock-events.jsonl"

    def register_running(
        self,
        *,
        task_id: str,
        worker_id: str,
        worker_instance_id: str,
        attempt_id: str,
        pid: int,
        server_instance_id: str,
        lease_generation: int,
        queue_generation: int,
        argv: list[Any] | None = None,
        executable: str | None = None,
        process_role: str = "scheduler_worker",
        started_at: str | None = None,
        heartbeat_at: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        record = {
            "schema_version": self.schema_version,
            "task_id": str(task_id),
            "worker_id": str(worker_id),
            "worker_instance_id": str(worker_instance_id),
            "attempt_id": str(attempt_id),
            "pid": int(pid),
            "run_root": str(self.root),
            "server_instance_id": str(server_instance_id),
            "executable": str(executable or sys.executable),
            "argv": [str(item) for item in (argv or sys.argv)],
            "process_role": str(process_role or "scheduler_worker"),
            "lease_generation": int(lease_generation),
            "queue_generation": int(queue_generation),
            "started_at": str(started_at or now),
            "heartbeat_at": str(heartbeat_at or now),
            "lifecycle_state": "running",
            "ended_at": "",
            "exit_code": None,
            "exit_reason": "",
        }
        record["command_hash"] = _command_hash(record["argv"])
        record["checksum"] = _registry_checksum(record)
        self._upsert(record)
        return record

    def heartbeat(self, attempt_id: str, *, heartbeat_at: str | None = None) -> dict[str, Any]:
        with _QueueFileLock(self.lock_path, timeout_seconds=30, audit_path=self.audit_path):
            payload = self.read_payload()
            records = []
            found: dict[str, Any] | None = None
            for record in payload.get("records", []):
                if str(record.get("attempt_id") or "") == str(attempt_id):
                    record = dict(record)
                    record["heartbeat_at"] = str(heartbeat_at or _utc_now())
                    record["checksum"] = _registry_checksum(record)
                    found = record
                records.append(record)
            if found is None:
                raise KeyError(f"worker process attempt {attempt_id!r} was not found")
            self._save_records_unlocked(records)
            return found

    def mark_terminal(
        self,
        attempt_id: str,
        *,
        lifecycle_state: str,
        exit_code: int | None,
        exit_reason: str,
        ended_at: str | None = None,
    ) -> dict[str, Any]:
        if lifecycle_state not in {"completed", "crashed", "exited", "terminated", "termination_failed"}:
            raise ValueError("terminal lifecycle_state is not supported")
        with _QueueFileLock(self.lock_path, timeout_seconds=30, audit_path=self.audit_path):
            payload = self.read_payload()
            records = []
            found: dict[str, Any] | None = None
            for record in payload.get("records", []):
                if str(record.get("attempt_id") or "") == str(attempt_id):
                    record = dict(record)
                    now = str(ended_at or _utc_now())
                    record["lifecycle_state"] = lifecycle_state
                    record["status"] = lifecycle_state
                    record["ended_at"] = now
                    record["heartbeat_at"] = now
                    record["exit_code"] = exit_code
                    record["exit_reason"] = str(exit_reason)
                    record["checksum"] = _registry_checksum(record)
                    found = record
                records.append(record)
            if found is None:
                raise KeyError(f"worker process attempt {attempt_id!r} was not found")
            self._save_records_unlocked(records)
            return found

    def read_payload(self) -> dict[str, Any]:
        if not self.registry_path.exists():
            return self._empty_payload()
        data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError("child process registry payload must be an object")
        if data.get("schema_version") != self.schema_version:
            raise RuntimeError("child process registry schema_version must be 1.0")
        if str(Path(str(data.get("run_root") or "")).resolve()) != str(self.root):
            raise RuntimeError("child process registry run_root mismatch")
        records = data.get("records")
        if not isinstance(records, list):
            raise RuntimeError("child process registry records must be a list")
        expected = str(data.get("checksum") or "")
        if not expected:
            raise RuntimeError("child process registry checksum is required")
        if expected != _registry_checksum(data):
            raise RuntimeError("child process registry checksum mismatch")
        return data

    def _upsert(self, record: dict[str, Any]) -> None:
        with _QueueFileLock(self.lock_path, timeout_seconds=30, audit_path=self.audit_path):
            try:
                payload = self.read_payload()
            except FileNotFoundError:
                payload = self._empty_payload()
            records = [
                item
                for item in payload.get("records", [])
                if str(item.get("attempt_id") or "") != str(record.get("attempt_id") or "")
            ]
            records.append(record)
            self._save_records_unlocked(records)

    def _save_records(self, records: list[dict[str, Any]]) -> None:
        with _QueueFileLock(self.lock_path, timeout_seconds=30, audit_path=self.audit_path):
            self._save_records_unlocked(records)

    def _save_records_unlocked(self, records: list[dict[str, Any]]) -> None:
        self.registry_dir.mkdir(parents=True, exist_ok=True)
        payload = self._empty_payload()
        payload["records"] = records
        payload["checksum"] = _registry_checksum(payload)
        tmp_path = self.registry_path.with_name(
            f"{self.registry_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.registry_path)

    def _empty_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_root": str(self.root),
            "records": [],
            "checksum": "",
        }


class WorkerSubmissionFence:
    """Guard worker-owned writes against stale attempt/generation submissions."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.queue = FilePersistentTaskQueue(self.root)
        self.registry = WorkerProcessRegistry(self.root)
        self.task_store = FileTaskStore(self.root)
        self.checkpoint_store = FileCheckpointStore(self.root)
        self.artifact_store = FileArtifactStore(self.root)
        self.event_store = FileEventStore(self.root)

    @contextmanager
    def current_claim_commit(
        self,
        claim: dict[str, Any],
        *,
        submission_type: str,
    ):
        try:
            with self.queue._mutex:
                with self.queue._file_lock():
                    queue_records = self.queue._load_unlocked()
                    current = self.queue._assert_current_claim_unlocked(queue_records, claim)
                    with _QueueFileLock(
                        self.registry.lock_path,
                        timeout_seconds=30,
                        audit_path=self.registry.audit_path,
                    ):
                        try:
                            if not self.registry.registry_path.exists():
                                raise RuntimeError("worker registry is missing")
                            registry_payload = self.registry.read_payload()
                            self._assert_registry_current(
                                registry_payload,
                                claim,
                            )
                        except Exception as exc:
                            reason = self._registry_exception_reason(exc)
                            raise RuntimeError(
                                "stale_worker_submission_rejected: " + reason
                            ) from exc
                        yield
        except RuntimeError as exc:
            if "stale_worker_submission_rejected" in str(exc):
                current = next(
                    (
                        record
                        for record in self.queue.list_records()
                        if record.task_id == str(claim.get("task_id") or "")
                    ),
                    None,
                )
                registry_state = self._registry_state_for_claim(claim)
                registry_error = str(exc.__cause__) if exc.__cause__ is not None else ""
                self._append_rejection_event(
                    claim=claim,
                    submission_type=submission_type,
                    current=current,
                    registry_state=registry_state,
                    reasons=self._reasons_from_exception(exc),
                    registry_error=registry_error,
                )
            raise

    @staticmethod
    def _registry_exception_reason(exc: Exception) -> str:
        if isinstance(exc, json.JSONDecodeError):
            return "worker_registry_json_invalid"
        text = str(exc)
        if "missing" in text or isinstance(exc, FileNotFoundError):
            return "worker_registry_missing"
        if "schema_version" in text:
            return "worker_registry_schema_mismatch"
        if "run_root mismatch" in text:
            return "worker_registry_run_root_mismatch"
        if "checksum mismatch" in text:
            return "worker_registry_payload_checksum_mismatch"
        if "records must be a list" in text:
            return "worker_registry_records_invalid"
        if "worker_registry_record_checksum_mismatch" in text:
            return "worker_registry_record_checksum_mismatch"
        if text.startswith("stale_worker_submission_rejected: "):
            return text.split("stale_worker_submission_rejected: ", 1)[1]
        if isinstance(exc, OSError):
            return "worker_registry_read_error"
        return "worker_registry_read_error"

    def _assert_registry_current(
        self,
        payload: dict[str, Any],
        claim: dict[str, Any],
    ) -> dict[str, Any]:
        records = [
            record
            for record in payload.get("records", [])
            if isinstance(record, dict)
            and str(record.get("attempt_id") or "") == str(claim["attempt_id"])
        ]
        record = records[-1] if records else None
        reasons: list[str] = []
        if record is None:
            reasons.append("worker_registry_attempt_missing")
        else:
            expected_checksum = str(record.get("checksum") or "")
            if not expected_checksum or expected_checksum != _registry_checksum(record):
                reasons.append("worker_registry_record_checksum_mismatch")
            if str(record.get("task_id") or "") != str(claim["task_id"]):
                reasons.append("worker_registry_task_id_mismatch")
            if str(record.get("worker_id") or "") != str(claim["worker_id"]):
                reasons.append("worker_registry_worker_id_mismatch")
            if str(record.get("worker_instance_id") or "") != str(claim["worker_instance_id"]):
                reasons.append("worker_instance_mismatch")
            if int(record.get("lease_generation") or 0) != int(claim["lease_generation"]):
                reasons.append("registry_lease_generation_mismatch")
            if int(record.get("queue_generation") or 0) != int(claim["queue_generation"]):
                reasons.append("registry_queue_generation_mismatch")
            if str(record.get("lifecycle_state") or "") != "running":
                reasons.append("worker_registry_not_running")
            if str(record.get("server_instance_id") or "") != str(claim["server_instance_id"]):
                reasons.append("worker_registry_server_instance_mismatch")
        if reasons:
            raise RuntimeError("stale_worker_submission_rejected: " + ",".join(reasons))
        return record

    def _registry_state_for_claim(self, claim: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = self.registry.read_payload()
            payload_checksum_valid = str(payload.get("checksum") or "") == _registry_checksum(payload)
            record = next(
                (
                    item
                    for item in payload.get("records", [])
                    if isinstance(item, dict)
                    and str(item.get("attempt_id") or "") == str(claim.get("attempt_id") or "")
                ),
                None,
            )
            record_checksum_valid = (
                bool(record)
                and str(record.get("checksum") or "") == _registry_checksum(record)
            )
            return {
                "payload_checksum_valid": payload_checksum_valid,
                "record_checksum_valid": record_checksum_valid,
                "lifecycle_state": str(record.get("lifecycle_state") or "") if record else "",
                "server_instance_id": str(record.get("server_instance_id") or "") if record else "",
            }
        except Exception as exc:
            return {"error": str(exc)}

    @staticmethod
    def _reasons_from_exception(exc: RuntimeError) -> list[str]:
        text = str(exc)
        prefix = "stale_worker_submission_rejected: "
        if prefix not in text:
            return [text]
        return [reason for reason in text.split(prefix, 1)[1].split(",") if reason]

    def _append_rejection_event(
        self,
        *,
        claim: dict[str, Any],
        submission_type: str,
        current: QueueRecord | None,
        registry_state: dict[str, Any],
        reasons: list[str],
        registry_error: str = "",
    ) -> None:
        self.event_store.append(
            RunEvent(
                task_id=str(claim.get("task_id") or ""),
                stage_id="scheduler",
                stage_run_id=str(claim.get("attempt_id") or ""),
                event_type="stale_worker_submission_rejected",
                message=f"stale worker submission rejected: {submission_type}",
                metadata={
                    "submission_type": submission_type,
                    "worker_id": str(claim.get("worker_id") or ""),
                    "worker_instance_id": str(claim.get("worker_instance_id") or ""),
                    "attempt_id": str(claim.get("attempt_id") or ""),
                    "submitted_lease_generation": int(claim.get("lease_generation") or 0),
                    "submitted_queue_generation": int(claim.get("queue_generation") or 0),
                    "current_lease_owner": current.lease_owner if current is not None else "",
                    "current_lease_generation": current.lease_generation if current is not None else "",
                    "current_queue_generation": current.generation if current is not None else "",
                    "current_status": current.status if current is not None else "",
                    "registry_state": registry_state,
                    "registry_error": registry_error,
                    "reasons": reasons,
                },
            )
        )

    def assert_current(
        self,
        *,
        task_id: str,
        worker_id: str,
        worker_instance_id: str,
        attempt_id: str,
        lease_generation: int,
        queue_generation: int,
        submission_type: str,
    ) -> None:
        queue_records = {record.task_id: record for record in self.queue.list_records()}
        current = queue_records.get(task_id)
        registry_payload = self.registry.read_payload()
        registry_records = {
            str(record.get("attempt_id") or ""): record
            for record in registry_payload.get("records", [])
            if isinstance(record, dict)
        }
        registry_record = registry_records.get(str(attempt_id))
        reasons: list[str] = []
        if current is None:
            reasons.append("queue_record_missing")
        else:
            if current.lease_owner != worker_id:
                reasons.append("lease_owner_mismatch")
            if str(current.metadata.get("worker_instance_id") or "") != str(worker_instance_id):
                reasons.append("queue_worker_instance_mismatch")
            if str(current.metadata.get("attempt_id") or "") != str(attempt_id):
                reasons.append("queue_attempt_id_mismatch")
            if int(current.lease_generation) != int(lease_generation):
                reasons.append("lease_generation_mismatch")
            if int(current.generation) != int(queue_generation):
                reasons.append("queue_generation_mismatch")
            if current.status != QUEUE_STATUS_RUNNING:
                reasons.append("queue_not_running")
            elif not current.lease_expires_at:
                reasons.append("lease_deadline_missing")
            elif current.lease_expires_at <= time.time():
                reasons.append("lease_expired")
        if registry_record is None:
            reasons.append("worker_registry_attempt_missing")
        else:
            if str(registry_record.get("worker_instance_id") or "") != str(worker_instance_id):
                reasons.append("worker_instance_mismatch")
            if int(registry_record.get("lease_generation") or 0) != int(lease_generation):
                reasons.append("registry_lease_generation_mismatch")
            if int(registry_record.get("queue_generation") or 0) != int(queue_generation):
                reasons.append("registry_queue_generation_mismatch")
        if reasons:
            self.event_store.append(
                RunEvent(
                    task_id=task_id,
                    stage_id="scheduler",
                    stage_run_id=str(attempt_id),
                    event_type="stale_worker_submission_rejected",
                    message=f"stale worker submission rejected: {submission_type}",
                    metadata={
                        "submission_type": submission_type,
                        "worker_id": worker_id,
                        "worker_instance_id": worker_instance_id,
                        "attempt_id": attempt_id,
                        "submitted_lease_generation": int(lease_generation),
                        "submitted_queue_generation": int(queue_generation),
                        "current_lease_owner": current.lease_owner if current is not None else "",
                        "current_lease_generation": current.lease_generation if current is not None else "",
                        "current_queue_generation": current.generation if current is not None else "",
                        "current_status": current.status if current is not None else "",
                        "reasons": reasons,
                    },
                )
            )
            raise RuntimeError("stale_worker_submission_rejected: " + ",".join(reasons))

    def mark_queue(self, *, status: str, error: str = "", **claim: Any) -> None:
        with self.current_claim_commit(claim, submission_type=f"queue_{status}"):
            records = self.queue._load_unlocked()
            record = self.queue._assert_current_claim_unlocked(records, claim)
            record.status = status
            record.lease_owner = ""
            record.lease_expires_at = 0.0
            record.generation += 1
            record.last_error = error
            record.updated_at = _utc_now()
            self.queue._save_unlocked(records)

    def save_checkpoint(self, checkpoint: TaskCheckpoint, **claim: Any) -> None:
        with self.current_claim_commit(claim, submission_type="checkpoint_update"):
            self.checkpoint_store.save(checkpoint)

    def write_artifact(self, artifact: Artifact, **claim: Any) -> Artifact:
        with self.current_claim_commit(claim, submission_type="artifact_commit"):
            return self.artifact_store.write_artifact(artifact)

    def submit_stage_result(self, task: TaskSession, **claim: Any) -> None:
        with self.current_claim_commit(claim, submission_type="stage_result"):
            self.task_store.save(task)


class _GuardedArtifactStore:
    def __init__(self, delegate: FileArtifactStore, fence: WorkerSubmissionFence, claim: dict[str, Any]) -> None:
        self.delegate = delegate
        self.fence = fence
        self.claim = claim
        self.root = delegate.root

    def write_artifact(self, artifact: Artifact) -> Artifact:
        return self.fence.write_artifact(artifact, **self.claim)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.delegate, name)


class _GuardedCheckpointStore:
    def __init__(self, delegate: FileCheckpointStore, fence: WorkerSubmissionFence, claim: dict[str, Any]) -> None:
        self.delegate = delegate
        self.fence = fence
        self.claim = claim
        self.root = delegate.root

    def save(self, checkpoint: TaskCheckpoint) -> TaskCheckpoint:
        self.fence.save_checkpoint(checkpoint, **self.claim)
        return checkpoint

    def __getattr__(self, name: str) -> Any:
        return getattr(self.delegate, name)


class _GuardedEventStore:
    def __init__(self, delegate: FileEventStore, fence: WorkerSubmissionFence, claim: dict[str, Any]) -> None:
        self.delegate = delegate
        self.fence = fence
        self.claim = claim

    def append(self, event: RunEvent) -> RunEvent:
        with self.fence.current_claim_commit(self.claim, submission_type=f"event_{event.event_type}"):
            return self.delegate.append(event)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.delegate, name)


class _GuardedTaskLock:
    def __init__(self, delegate: Any, fence: WorkerSubmissionFence, claim: dict[str, Any]) -> None:
        self.delegate = delegate
        self.fence = fence
        self.claim = claim
        self.task_id = delegate.task_id
        self.owner = delegate.owner

    def release(self) -> None:
        with self.fence.current_claim_commit(self.claim, submission_type="task_lock_release"):
            self.delegate.release()

    def __enter__(self) -> "_GuardedTaskLock":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class _GuardedTaskLockStore:
    def __init__(self, delegate: FileTaskLockStore, fence: WorkerSubmissionFence, claim: dict[str, Any]) -> None:
        self.delegate = delegate
        self.fence = fence
        self.claim = claim

    def acquire(
        self,
        task_id: str,
        owner: str = "workflow-engine",
        metadata: dict[str, Any] | None = None,
    ) -> _GuardedTaskLock:
        with self.fence.current_claim_commit(self.claim, submission_type="task_lock_acquire"):
            return _GuardedTaskLock(
                self.delegate.acquire(task_id, owner=owner, metadata=metadata),
                self.fence,
                self.claim,
            )

    def recover_stale(self, task_id: str) -> bool:
        with self.fence.current_claim_commit(self.claim, submission_type="task_lock_recover_stale"):
            return self.delegate.recover_stale(task_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.delegate, name)


class SchedulerResourceLimiter:
    def __init__(self, config: SchedulerConfig) -> None:
        self._semaphores = {
            "model_call": threading.BoundedSemaphore(config.max_model_calls),
            "validation_process": threading.BoundedSemaphore(
                config.max_validation_processes
            ),
        }
        self._mutex = threading.Lock()
        self.active_counts = {"model_call": 0, "validation_process": 0}
        self.max_observed = {"model_call": 0, "validation_process": 0}
        self.wait_counts = {"model_call": 0, "validation_process": 0}

    def classify(self, context: ContextPackage) -> str | None:
        stage = context.metadata.get("stage", {})
        stage_metadata = stage.get("metadata", {})
        resource = (
            stage.get("resource")
            or stage.get("scheduler_resource")
            or (
                stage_metadata.get("resource")
                if isinstance(stage_metadata, dict)
                else None
            )
            or (
                stage_metadata.get("scheduler_resource")
                if isinstance(stage_metadata, dict)
                else None
            )
        )
        if resource in self._semaphores:
            return str(resource)
        if context.sandbox == "local_validation" or context.role in {"tester", "validator"}:
            return "validation_process"
        if (
            stage.get("requires_model")
            or context.requires_external_api
            or context.backend in {"codex_sdk", "openai_responses_api"}
        ):
            return "model_call"
        return None

    def acquire(
        self,
        resource: str | None,
        *,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ):
        if resource is None:
            return _NullResourceLease()
        return _ResourceLease(self, resource, on_event=on_event)


class _NullResourceLease:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class _ResourceLease:
    def __init__(
        self,
        limiter: SchedulerResourceLimiter,
        resource: str,
        *,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.limiter = limiter
        self.resource = resource
        self.on_event = on_event

    def __enter__(self):
        semaphore = self.limiter._semaphores[self.resource]
        if not semaphore.acquire(blocking=False):
            with self.limiter._mutex:
                self.limiter.wait_counts[self.resource] += 1
            self._emit("scheduler_resource_wait", {"resource": self.resource})
            semaphore.acquire()
        with self.limiter._mutex:
            self.limiter.active_counts[self.resource] += 1
            self.limiter.max_observed[self.resource] = max(
                self.limiter.max_observed[self.resource],
                self.limiter.active_counts[self.resource],
            )
            active = self.limiter.active_counts[self.resource]
        self._emit(
            "scheduler_resource_acquired",
            {"resource": self.resource, "active": active},
        )
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        with self.limiter._mutex:
            self.limiter.active_counts[self.resource] -= 1
            active = self.limiter.active_counts[self.resource]
        self.limiter._semaphores[self.resource].release()
        self._emit(
            "scheduler_resource_released",
            {"resource": self.resource, "active": active},
        )

    def _emit(self, event_type: str, metadata: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(event_type, metadata)


class ResourceLimitedRunner(BaseRunner):
    def __init__(
        self,
        runner: BaseRunner,
        limiter: SchedulerResourceLimiter,
        *,
        event_callback: Callable[[str, str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.runner = runner
        self.limiter = limiter
        self.event_callback = event_callback

    @property
    def name(self) -> str:
        return self.runner.name

    @property
    def capabilities(self):
        return self.runner.capabilities

    def run(self, context: ContextPackage):
        resource = self.limiter.classify(context)
        with self.limiter.acquire(
            resource,
            on_event=lambda event_type, metadata: self._emit_event(
                context,
                event_type,
                metadata,
            ),
        ):
            return self.runner.run(context)

    def _emit_event(
        self,
        context: ContextPackage,
        event_type: str,
        metadata: dict[str, Any],
    ) -> None:
        if self.event_callback is None:
            return
        task_metadata = context.metadata.get("task", {})
        scheduler_claim = {}
        if isinstance(task_metadata, dict):
            scheduler_claim = task_metadata.get("scheduler_claim") or {}
        event_metadata = {
            "role": context.role,
            "stage_id": context.stage_id,
            "runner": self.runner.name,
            "scheduler_claim": scheduler_claim,
            **metadata,
        }
        self.event_callback(context.task_id, event_type, event_metadata)


@dataclass(slots=True)
class SchedulerRunReport:
    tasks_started: int = 0
    tasks_completed: int = 0
    tasks_failed: int = 0
    tasks_waiting: int = 0
    recovered_leases: list[str] = field(default_factory=list)
    peak_active_tasks: int = 0
    max_observed_model_calls: int = 0
    max_observed_validation_processes: int = 0
    model_call_waits: int = 0
    validation_process_waits: int = 0
    task_statuses: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tasks_started": self.tasks_started,
            "tasks_completed": self.tasks_completed,
            "tasks_failed": self.tasks_failed,
            "tasks_waiting": self.tasks_waiting,
            "recovered_leases": list(self.recovered_leases),
            "peak_active_tasks": self.peak_active_tasks,
            "max_observed_model_calls": self.max_observed_model_calls,
            "max_observed_validation_processes": self.max_observed_validation_processes,
            "model_call_waits": self.model_call_waits,
            "validation_process_waits": self.validation_process_waits,
            "task_statuses": dict(self.task_statuses),
        }


class WorkflowScheduler:
    def __init__(
        self,
        *,
        root: str | Path,
        workflow: dict[str, Any],
        runners: dict[str, BaseRunner] | RunnerRegistry,
        config: SchedulerConfig | None = None,
    ) -> None:
        self.root = Path(root)
        self.workflow = workflow
        self.config = config or SchedulerConfig()
        self.task_store = FileTaskStore(self.root)
        self.artifact_store = FileArtifactStore(self.root)
        self.event_store = FileEventStore(self.root)
        self.checkpoint_store = FileCheckpointStore(self.root)
        self.lock_store = FileTaskLockStore(self.root)
        self.queue = FilePersistentTaskQueue(self.root)
        self.limiter = SchedulerResourceLimiter(self.config)
        self.runner_registry = self._wrap_runners(runners)
        self._active_mutex = threading.Lock()
        self._active_tasks = 0
        self._peak_active_tasks = 0

    def _resume_receipt_path(self, task_id: str) -> Path:
        return self.root / "_scheduler" / "resume-receipts" / f"{task_id}.json"

    def _resume_repair_path(self, task_id: str) -> Path:
        return self.root / "_scheduler" / "resume-repair-required" / f"{task_id}.json"

    def _resume_repair_required_task_ids(self) -> set[str]:
        repair_dir = self.root / "_scheduler" / "resume-repair-required"
        task_ids = {path.stem for path in repair_dir.glob("*.json")} if repair_dir.exists() else set()
        summary_path = self.root / "_scheduler" / "resume-repair-required.json"
        if summary_path.exists():
            try:
                payload = json.loads(summary_path.read_text(encoding="utf-8"))
                summary_task_id = str(payload.get("task_id") or "")
                if summary_task_id:
                    task_ids.add(summary_task_id)
            except Exception:
                task_ids.add("*")
        return task_ids

    def _has_resume_repair_required(self, task_id: str) -> bool:
        task_ids = self._resume_repair_required_task_ids()
        return "*" in task_ids or task_id in task_ids

    def _write_resume_repair_required(
        self,
        *,
        task_id: str,
        receipt_path: Path,
        reason: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        payload = {
            "schema_version": "1.0",
            "task_id": task_id,
            "receipt_path": str(receipt_path),
            "reason": reason,
            "details": details or {},
            "created_at": _utc_now(),
            "repair_required": True,
        }
        repair_path = self._resume_repair_path(task_id)
        if repair_path.exists():
            return
        repair_path.parent.mkdir(parents=True, exist_ok=True)
        repair_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        summary_path = self.root / "_scheduler" / "resume-repair-required.json"
        summary_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        self._append_scheduler_event(
            task_id,
            "resume_repair_required",
            "resume receipt recovery failed closed",
            {"reason": reason, "receipt_path": str(receipt_path), **(details or {})},
        )

    def _block_resume_task(self, task_id: str, reason: str) -> None:
        self._append_scheduler_event(
            task_id,
            "resume_repair_gate_blocked_claim",
            "resume repair gate blocks task claim without mutating queue state",
            {"reason": reason},
        )

    def _restore_resume_prevalidated_waiting(self, task_id: str, receipt: dict[str, Any]) -> None:
        pre = receipt.get("prevalidated") if isinstance(receipt.get("prevalidated"), dict) else {}
        if (
            pre.get("task_status") != TaskStatus.NEEDS_HUMAN.value
            or pre.get("task_stage") != "waiting_approval"
            or pre.get("queue_status") != QUEUE_STATUS_WAITING
        ):
            return
        task = self.task_store.load(task_id)
        if task.status in {TaskStatus.COMPLETED, TaskStatus.FAILED}:
            return
        task.status = TaskStatus.NEEDS_HUMAN
        task.current_stage = "waiting_approval"
        self.task_store.save(task)
        if self.checkpoint_store.exists(task_id):
            checkpoint = self.checkpoint_store.load(task_id)
            if checkpoint.status not in {TaskStatus.COMPLETED, TaskStatus.FAILED}:
                checkpoint.status = TaskStatus.NEEDS_HUMAN
                checkpoint.current_stage = "waiting_approval"
                self.checkpoint_store.save(checkpoint)
        record = next((item for item in self.queue.list_records() if item.task_id == task_id), None)
        if record is not None and record.status not in {QUEUE_STATUS_COMPLETED, QUEUE_STATUS_FAILED, QUEUE_STATUS_WAITING}:
            self.queue.mark(task_id, QUEUE_STATUS_WAITING)

    def _write_resume_receipt(self, path: Path, receipt: dict[str, Any]) -> None:
        payload = dict(receipt)
        payload.pop("checksum", None)
        payload["checksum"] = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, path)

    def _validate_resume_receipt(self, receipt_path: Path, receipt: dict[str, Any]) -> None:
        if receipt.get("schema_version") != "1.0":
            raise RuntimeError("resume receipt schema_version mismatch")
        if not str(receipt.get("transaction_id") or ""):
            raise RuntimeError("resume receipt transaction_id is required")
        task_id = str(receipt.get("task_id") or "")
        if not task_id:
            raise RuntimeError("resume receipt task_id is required")
        if receipt_path.stem != task_id:
            raise RuntimeError("resume receipt path task_id mismatch")
        generation = int(receipt.get("generation") or 0)
        if generation <= 0:
            raise RuntimeError("resume receipt generation is required")
        if receipt.get("from_stage") != "waiting_approval":
            raise RuntimeError("resume receipt from_stage mismatch")
        if receipt.get("to_stage") != "validate_approval":
            raise RuntimeError("resume receipt to_stage mismatch")
        pre = receipt.get("prevalidated")
        intended = receipt.get("intended_after")
        if not isinstance(pre, dict) or not isinstance(intended, dict):
            raise RuntimeError("resume receipt prevalidated and intended_after are required")
        if int(pre.get("queue_generation") or -1) + 1 != generation:
            raise RuntimeError("resume receipt generation must follow prevalidated queue generation")
        if int(intended.get("queue_generation") or -1) != generation:
            raise RuntimeError("resume receipt intended_after queue generation mismatch")
        if pre.get("task_status") != TaskStatus.NEEDS_HUMAN.value or pre.get("task_stage") != "waiting_approval":
            raise RuntimeError("resume receipt prevalidated task state mismatch")
        if pre.get("queue_status") != QUEUE_STATUS_WAITING:
            raise RuntimeError("resume receipt prevalidated queue state mismatch")
        if intended.get("task_status") != TaskStatus.PENDING.value or intended.get("task_stage") != "validate_approval":
            raise RuntimeError("resume receipt intended task state mismatch")
        if intended.get("queue_status") != QUEUE_STATUS_QUEUED:
            raise RuntimeError("resume receipt intended queue state mismatch")
        pre_checkpoint_status = str(pre.get("checkpoint_status") or "")
        pre_checkpoint_stage = str(pre.get("checkpoint_stage") or "")
        intended_checkpoint_status = str(intended.get("checkpoint_status") or "")
        intended_checkpoint_stage = str(intended.get("checkpoint_stage") or "")
        has_checkpoint = bool(pre_checkpoint_status or pre_checkpoint_stage or intended_checkpoint_status or intended_checkpoint_stage)
        if has_checkpoint:
            if pre_checkpoint_status != TaskStatus.NEEDS_HUMAN.value or pre_checkpoint_stage != "waiting_approval":
                raise RuntimeError("resume receipt prevalidated checkpoint state mismatch")
            if intended_checkpoint_status != TaskStatus.PENDING.value or intended_checkpoint_stage != "validate_approval":
                raise RuntimeError("resume receipt intended checkpoint state mismatch")
        expected = str(receipt.get("checksum") or "")
        if not expected:
            raise RuntimeError("resume receipt checksum is required")
        payload = dict(receipt)
        payload.pop("checksum", None)
        actual = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if actual != expected:
            raise RuntimeError("resume receipt checksum mismatch")

    def _resume_state_snapshot(self, task_id: str) -> dict[str, Any]:
        task = self.task_store.load(task_id)
        checkpoint = self.checkpoint_store.load(task_id) if self.checkpoint_store.exists(task_id) else None
        record = next((item for item in self.queue.list_records() if item.task_id == task_id), None)
        if record is None:
            raise RuntimeError("resume receipt queue record missing")
        if checkpoint is not None and checkpoint.task_id != task_id:
            raise RuntimeError("resume receipt checkpoint task_id mismatch")
        return {
            "task_status": task.status.value,
            "task_stage": task.current_stage,
            "checkpoint_status": checkpoint.status.value if checkpoint else "",
            "checkpoint_stage": checkpoint.current_stage if checkpoint else "",
            "queue_status": record.status,
            "queue_generation": record.generation,
        }

    @staticmethod
    def _resume_state_matches(snapshot: dict[str, Any], expected: dict[str, Any]) -> bool:
        keys = (
            "task_status",
            "task_stage",
            "checkpoint_status",
            "checkpoint_stage",
            "queue_status",
            "queue_generation",
        )
        return all(str(snapshot.get(key) or "") == str(expected.get(key) or "") for key in keys)

    def _maybe_crash_resume_failpoint(self, name: str) -> None:
        if os.environ.get("AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS") != "1":
            return
        if os.environ.get("AGENT_WORKFLOW_RESUME_FAILPOINT") == name:
            os._exit(87)

    def _recover_started_resume_receipts(self) -> None:
        receipt_dir = self.root / "_scheduler" / "resume-receipts"
        if not receipt_dir.exists():
            return
        for receipt_path in sorted(receipt_dir.glob("*.json")):
            task_id = receipt_path.stem
            with _QueueFileLock(receipt_path.with_suffix(receipt_path.suffix + ".lock"), timeout_seconds=30):
                if self._resume_repair_path(task_id).exists():
                    continue
                try:
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                except Exception as exc:
                    self._write_resume_repair_required(
                        task_id=task_id,
                        receipt_path=receipt_path,
                        reason="receipt_json_unreadable",
                        details={"error": str(exc)},
                    )
                    self._block_resume_task(task_id, "receipt_json_unreadable")
                    continue
                if receipt.get("status") != "started":
                    continue
                receipt_task_id = str(receipt.get("task_id") or receipt_path.stem)
                receipt_validated = False
                try:
                    self._validate_resume_receipt(receipt_path, receipt)
                    receipt_validated = True
                    task_id = receipt_task_id
                    pre = receipt["prevalidated"]
                    intended = receipt["intended_after"]
                    snapshot = self._resume_state_snapshot(task_id)
                    if snapshot["task_status"] in {TaskStatus.COMPLETED.value, TaskStatus.FAILED.value}:
                        raise RuntimeError("resume receipt cannot replay completed or failed task")
                    if int(snapshot["queue_generation"] or 0) > int(receipt["generation"]):
                        raise RuntimeError("resume receipt is stale for current queue generation")
                    if self._resume_state_matches(snapshot, pre):
                        receipt["status"] = "rolled_back"
                        receipt["rolled_back_at"] = _utc_now()
                        receipt["recovered_by"] = "scheduler_startup"
                        self._write_resume_receipt(receipt_path, receipt)
                        continue
                    if self._resume_state_matches(snapshot, intended):
                        receipt["status"] = "committed"
                        receipt["committed_at"] = _utc_now()
                        receipt["recovered_by"] = "scheduler_startup"
                        self._write_resume_receipt(receipt_path, receipt)
                        continue
                    raise RuntimeError("resume receipt current stores are mixed or unexpected")
                except Exception as exc:
                    if receipt_validated and isinstance(receipt, dict):
                        try:
                            self._restore_resume_prevalidated_waiting(receipt_path.stem, receipt)
                        except Exception:
                            pass
                    self._write_resume_repair_required(
                        task_id=receipt_path.stem,
                        receipt_path=receipt_path,
                        reason="receipt_recovery_failed_closed",
                        details={"error": str(exc)},
                    )
                    self._block_resume_task(receipt_path.stem, "receipt_recovery_failed_closed")

    def enqueue_task(
        self,
        task: TaskSession,
        *,
        priority: int = 0,
        dedupe_key: str = "",
        project_key: str = "",
        integration_serial: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        _, created = self.queue.enqueue(
            task,
            priority=priority,
            dedupe_key=dedupe_key,
            project_key=project_key,
            integration_serial=integration_serial,
            metadata=metadata,
            task_store=self.task_store,
        )
        self._append_scheduler_event(
            task.task_id,
            "enqueued" if created else "duplicate_delivery_ignored",
            (
                f"task {task.task_id} enqueued"
                if created
                else f"duplicate delivery ignored for {task.task_id}"
            ),
            {
                "priority": priority,
                "dedupe_key": dedupe_key,
                "project_key": project_key,
                "integration_serial": integration_serial,
            },
        )
        return created

    def resume_waiting_task(
        self,
        task_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> QueueRecord:
        if self._has_resume_repair_required(task_id):
            self._block_resume_task(task_id, "resume_repair_required")
            raise RuntimeError(f"task {task_id!r} requires resume repair before it can be resumed")
        task = self.task_store.load(task_id)
        if task.status is not TaskStatus.NEEDS_HUMAN:
            raise RuntimeError(f"task {task_id!r} is not waiting for human approval")
        if task.current_stage != "waiting_approval":
            raise RuntimeError(
                f"task {task_id!r} is waiting at unsupported stage {task.current_stage!r}"
            )
        checkpoint = None
        if self.checkpoint_store.exists(task_id):
            checkpoint = self.checkpoint_store.load(task_id)
            if (
                checkpoint.status is not TaskStatus.NEEDS_HUMAN
                or checkpoint.current_stage != "waiting_approval"
            ):
                raise RuntimeError(
                    "checkpoint is not aligned with waiting approval state"
                )
        queue_record = next(
            (record for record in self.queue.list_records() if record.task_id == task_id),
            None,
        )
        if queue_record is None:
            raise RuntimeError(f"queue record {task_id!r} was not found")
        if queue_record.status != QUEUE_STATUS_WAITING:
            raise RuntimeError(f"queue record {task_id!r} is not waiting")
        stage = "validate_approval"
        resume_metadata = dict(metadata or {})
        original_task = TaskSession.from_dict(task.to_dict())
        original_checkpoint = checkpoint
        receipt_path = self._resume_receipt_path(task_id)
        receipt = {
            "schema_version": "1.0",
            "transaction_id": hashlib.sha256(
                f"{task_id}:{time.time()}".encode("utf-8")
            ).hexdigest(),
            "generation": int(queue_record.generation) + 1,
            "task_id": task_id,
            "from_stage": "waiting_approval",
            "to_stage": stage,
            "started_at": _utc_now(),
            "prevalidated": {
                "task_status": task.status.value,
                "task_stage": task.current_stage,
                "checkpoint_status": checkpoint.status.value if checkpoint else "",
                "checkpoint_stage": checkpoint.current_stage if checkpoint else "",
                "queue_status": queue_record.status,
                "queue_generation": queue_record.generation,
            },
            "intended_after": {
                "task_status": TaskStatus.PENDING.value,
                "task_stage": stage,
                "checkpoint_status": TaskStatus.PENDING.value if checkpoint else "",
                "checkpoint_stage": stage if checkpoint else "",
                "queue_status": QUEUE_STATUS_QUEUED,
                "queue_generation": int(queue_record.generation) + 1,
            },
            "status": "started",
        }
        self._write_resume_receipt(receipt_path, receipt)
        task.current_stage = stage
        task.status = TaskStatus.PENDING
        task.metadata.setdefault("scheduler_resume_history", []).append(
            {
                "stage": stage,
                "requested_at": _utc_now(),
                "metadata": resume_metadata,
            }
        )
        task.metadata["scheduler_resume"] = resume_metadata
        try:
            self.task_store.save(task)
            self._maybe_crash_resume_failpoint("after_task_save")
            if checkpoint is not None:
                self.checkpoint_store.save(
                    TaskCheckpoint(
                        task_id=task_id,
                        workflow_id=checkpoint.workflow_id,
                        current_stage=stage,
                        status=TaskStatus.PENDING,
                        stage_run_count=checkpoint.stage_run_count,
                        last_stage_run_id=checkpoint.last_stage_run_id,
                        metadata={
                            **checkpoint.metadata,
                            "resume_stage": stage,
                            "resume_metadata": resume_metadata,
                        },
                    )
                )
                self._maybe_crash_resume_failpoint("after_checkpoint_save")
            self._maybe_crash_resume_failpoint("before_queue_update")
            record = self.queue.resume_waiting(
                task_id,
                stage=stage,
                metadata=resume_metadata,
            )
            self._maybe_crash_resume_failpoint("after_all_stores_before_committed_receipt")
        except Exception:
            self.task_store.save(original_task)
            if original_checkpoint is not None:
                self.checkpoint_store.save(original_checkpoint)
            receipt["status"] = "rolled_back"
            receipt["rolled_back_at"] = _utc_now()
            self._write_resume_receipt(receipt_path, receipt)
            raise
        receipt["status"] = "committed"
        receipt["committed_at"] = _utc_now()
        receipt["post_state"] = {
            "task_status": task.status.value,
            "task_stage": task.current_stage,
            "queue_status": record.status,
            "queue_generation": record.generation,
        }
        self._write_resume_receipt(receipt_path, receipt)
        self._append_scheduler_event(
            task_id,
            "waiting_task_resumed",
            "waiting task was requeued after external approval",
            {"resume_stage": stage, **resume_metadata},
        )
        return record

    def run_until_idle(self, *, owner: str = "workflow-scheduler") -> SchedulerRunReport:
        report = SchedulerRunReport()
        self._recover_started_resume_receipts()
        self._cleanup_orphan_child_processes(owner)
        report.recovered_leases = self.queue.recover_expired_leases()
        released_waiting_worker = False
        for task_id in report.recovered_leases:
            self._append_scheduler_event(
                task_id,
                "lease_expired",
                "expired lease recovered before scheduler run",
                {"worker_id": owner},
            )
            self._append_scheduler_event(
                task_id,
                "restart_recovered",
                "scheduler recovered task after restart or stale worker",
                {"worker_id": owner},
            )
        while True:
            claims: list[QueueRecord] = []
            running_project_keys: set[str] = set()
            blocked_task_ids = self._resume_repair_required_task_ids()
            for _ in range(self.config.max_active_tasks):
                claim = self.queue.claim_next(
                    owner=owner,
                    lease_seconds=self.config.lease_seconds,
                    running_project_keys=running_project_keys,
                    blocked_task_ids=blocked_task_ids,
                )
                if claim is None:
                    break
                self._append_scheduler_event(
                    claim.task_id,
                    "claimed",
                    f"task {claim.task_id} claimed by scheduler",
                    {
                        "worker_id": owner,
                        "lease_owner": claim.lease_owner,
                        "lease_generation": claim.lease_generation,
                        "queue_generation": claim.generation,
                        "attempt": claim.attempts,
                    },
                )
                if released_waiting_worker:
                    self._append_scheduler_event(
                        claim.task_id,
                        "worker_reassigned",
                        "worker picked up queued task after waiting task released",
                        {
                            "worker_id": owner,
                            "lease_owner": claim.lease_owner,
                            "lease_generation": claim.lease_generation,
                            "queue_generation": claim.generation,
                        },
                    )
                    released_waiting_worker = False
                self._append_scheduler_event(
                    claim.task_id,
                    "lease_acquired",
                    f"lease acquired for {claim.task_id}",
                    {
                        "worker_id": owner,
                        "lease_owner": claim.lease_owner,
                        "lease_generation": claim.lease_generation,
                        "queue_generation": claim.generation,
                        "lease_expires_at": claim.lease_expires_at,
                    },
                )
                claims.append(claim)
                if claim.integration_serial and claim.project_key:
                    running_project_keys.add(claim.project_key)
            if not claims:
                break
            with ThreadPoolExecutor(max_workers=self.config.max_active_tasks) as executor:
                futures = [executor.submit(self._run_claimed_task, claim, owner) for claim in claims]
                for future in as_completed(futures):
                    task_id, status = future.result()
                    report.tasks_started += 1
                    report.task_statuses[task_id] = status
                    if status == QUEUE_STATUS_COMPLETED:
                        report.tasks_completed += 1
                    elif status == QUEUE_STATUS_WAITING:
                        report.tasks_waiting += 1
                        released_waiting_worker = True
                    elif status == QUEUE_STATUS_FAILED:
                        report.tasks_failed += 1
            report.peak_active_tasks = max(report.peak_active_tasks, self._peak_active_tasks)
        report.max_observed_model_calls = self.limiter.max_observed["model_call"]
        report.max_observed_validation_processes = self.limiter.max_observed[
            "validation_process"
        ]
        report.model_call_waits = self.limiter.wait_counts["model_call"]
        report.validation_process_waits = self.limiter.wait_counts["validation_process"]
        return report

    def _run_claimed_task(self, claim: QueueRecord, owner: str) -> tuple[str, str]:
        self._mark_worker_started()
        stop_heartbeat = threading.Event()
        heartbeat_thread = self._start_heartbeat_thread(claim, stop_heartbeat)
        worker_instance_id = str(claim.metadata.get("worker_instance_id") or "")
        attempt_id = str(claim.metadata.get("attempt_id") or "")
        claim_identity = {
            "task_id": claim.task_id,
            "worker_id": owner,
            "worker_instance_id": worker_instance_id,
            "attempt_id": attempt_id,
            "lease_generation": claim.lease_generation,
            "queue_generation": claim.generation,
            "lease_seconds": self.config.lease_seconds,
            "lease_expires_at": claim.lease_expires_at,
        }
        fence = WorkerSubmissionFence(self.root)
        runtime_executable = str(
            getattr(sys, "_base_executable", sys.executable) or sys.executable
        )
        server_instance_id = str(
            os.environ.get("AGENT_WORKFLOW_SCHEDULER_SERVER_INSTANCE_ID")
            or f"scheduler-{os.getpid()}"
        )
        claim_identity["server_instance_id"] = server_instance_id
        fence.registry.register_running(
            task_id=claim.task_id,
            worker_id=owner,
            worker_instance_id=worker_instance_id,
            attempt_id=attempt_id,
            pid=os.getpid(),
            server_instance_id=server_instance_id,
            lease_generation=claim.lease_generation,
            queue_generation=claim.generation,
            argv=[runtime_executable, *sys.argv],
            executable=runtime_executable,
            process_role="scheduler_worker",
        )
        self._append_scheduler_event(
            claim.task_id,
            "scheduler_task_started",
            f"scheduler claimed task {claim.task_id}",
            {
                "lease_owner": claim.lease_owner,
                "attempt": claim.attempts,
                "worker_instance_id": worker_instance_id,
                "attempt_id": attempt_id,
                "lease_generation": claim.lease_generation,
                "queue_generation": claim.generation,
            },
        )
        try:
            if self._has_resume_repair_required(claim.task_id):
                fence.mark_queue(
                    status=QUEUE_STATUS_QUEUED,
                    error="resume_repair_required",
                    **claim_identity,
                )
                self._block_resume_task(claim.task_id, "resume_repair_required_after_claim")
                self._append_scheduler_event(
                    claim.task_id,
                    "lease_released",
                    "lease released because resume repair gate blocked execution",
                    {
                        "worker_id": owner,
                        "lease_owner": claim.lease_owner,
                        "lease_generation": claim.lease_generation,
                        "final_queue_status": QUEUE_STATUS_QUEUED,
                    },
                )
                return claim.task_id, QUEUE_STATUS_QUEUED
            task = self.task_store.load(claim.task_id)
            task.metadata["scheduler_claim"] = {
                "worker_id": owner,
                "lease_owner": claim.lease_owner,
                "worker_instance_id": worker_instance_id,
                "attempt_id": attempt_id,
                "lease_generation": claim.lease_generation,
                "queue_generation": claim.generation,
                "server_instance_id": server_instance_id,
                "attempt": claim.attempts,
                "claimed_at": _utc_now(),
            }
            task.metadata["scheduler_child_process_registry"] = str(
                self.queue.queue_dir / "child-process-registry.json"
            )
            task.metadata["scheduler_owner_pid"] = os.getpid()
            fence.submit_stage_result(task, **claim_identity)
            guarded_artifact_store = _GuardedArtifactStore(
                self.artifact_store,
                fence,
                claim_identity,
            )
            guarded_checkpoint_store = _GuardedCheckpointStore(
                self.checkpoint_store,
                fence,
                claim_identity,
            )
            guarded_event_store = _GuardedEventStore(
                self.event_store,
                fence,
                claim_identity,
            )
            guarded_lock_store = _GuardedTaskLockStore(
                self.lock_store,
                fence,
                claim_identity,
            )
            engine = WorkflowEngine(
                self.workflow,
                guarded_artifact_store,
                self.runner_registry,
                context_builder=ContextBuilder(guarded_artifact_store),
                event_store=guarded_event_store,
                retry_policy=RetryPolicy(),
                validator=WorkflowValidator(),
                checkpoint_store=guarded_checkpoint_store,
                lock_store=guarded_lock_store,
                workflow_id=self.workflow.get("workflow_id") or "scheduled-workflow",
                lock_owner=f"{owner}-{claim.task_id}",
                resume_from_checkpoint=True,
            )
            task = engine.run(task)
            fence.submit_stage_result(task, **claim_identity)
            status = self._queue_status_for_task(task)
            fence.mark_queue(status=status, **claim_identity)
            self._append_scheduler_event(
                claim.task_id,
                "lease_released",
                f"lease released after task ended as {status}",
                {
                    "worker_id": owner,
                    "lease_owner": claim.lease_owner,
                    "lease_generation": claim.lease_generation,
                    "queue_generation": claim.generation,
                    "final_queue_status": status,
                },
            )
            if status == QUEUE_STATUS_WAITING:
                self._append_scheduler_event(
                    claim.task_id,
                    "waiting_human",
                    "task entered waiting human state and released worker",
                    {
                        "worker_id": owner,
                        "lease_owner": claim.lease_owner,
                        "lease_generation": claim.lease_generation,
                    },
                )
            if status == QUEUE_STATUS_FAILED:
                self._append_scheduler_event(
                    claim.task_id,
                    "worker_failed",
                    "task completed workflow with failed queue status",
                    {
                        "worker_id": owner,
                        "lease_owner": claim.lease_owner,
                        "lease_generation": claim.lease_generation,
                        "queue_generation": claim.generation,
                        "final_queue_status": status,
                    },
                )
            self._append_scheduler_event(
                claim.task_id,
                f"scheduler_task_{status}",
                f"scheduler task {claim.task_id} ended as {status}",
                {"task_status": task.status.value, "current_stage": task.current_stage},
            )
            return claim.task_id, status
        except TaskLockAlreadyExists as exc:
            stale_recovered = False
            try:
                guarded_lock_store = _GuardedTaskLockStore(
                    self.lock_store,
                    fence,
                    claim_identity,
                )
                stale_recovered = guarded_lock_store.recover_stale(claim.task_id)
            except Exception:
                stale_recovered = False
            fence.mark_queue(
                status=QUEUE_STATUS_QUEUED,
                error="" if stale_recovered else str(exc),
                **claim_identity,
            )
            if stale_recovered:
                self._append_scheduler_event(
                    claim.task_id,
                    "stale_worker_fenced",
                    "stale task lock owner was dead and lock was recovered",
                    {
                        "worker_id": owner,
                        "lease_owner": claim.lease_owner,
                        "lease_generation": claim.lease_generation,
                    },
                )
                self._append_scheduler_event(
                    claim.task_id,
                    "restart_recovered",
                    "task lock recovered after scheduler restart",
                    {
                        "worker_id": owner,
                        "lease_owner": claim.lease_owner,
                        "lease_generation": claim.lease_generation,
                    },
                )
            self._append_scheduler_event(
                claim.task_id,
                "lease_released",
                "lease released after task lock conflict requeue",
                {
                    "worker_id": owner,
                    "lease_owner": claim.lease_owner,
                    "lease_generation": claim.lease_generation,
                    "final_queue_status": QUEUE_STATUS_QUEUED,
                },
            )
            self._append_scheduler_event(
                claim.task_id,
                "scheduler_task_requeued",
                (
                    "stale task lock recovered and task requeued"
                    if stale_recovered
                    else "task was already locked by another worker"
                ),
                {"error": "" if stale_recovered else str(exc)},
            )
            return claim.task_id, QUEUE_STATUS_QUEUED
        except Exception as exc:
            if isinstance(exc, RuntimeError) and "stale_worker_submission_rejected" in str(exc):
                current = next(
                    (
                        record
                        for record in self.queue.list_records()
                        if record.task_id == claim.task_id
                    ),
                    None,
                )
                final_status = current.status if current is not None else QUEUE_STATUS_QUEUED
                self._append_scheduler_event(
                    claim.task_id,
                    "stale_worker_fenced",
                    "late worker normal scheduler submission rejected by worker fence",
                    {
                        "worker_id": owner,
                        "lease_owner": claim.lease_owner,
                        "worker_instance_id": worker_instance_id,
                        "attempt_id": attempt_id,
                        "lease_generation": claim.lease_generation,
                        "queue_generation": claim.generation,
                        "final_queue_status": final_status,
                        "error": str(exc),
                    },
                )
                return claim.task_id, final_status
            task = self.task_store.load(claim.task_id)
            desktop_lifecycle_state = str(
                task.metadata.get("desktop_lifecycle_state") or ""
            )
            control_path = (
                self.root
                / "_desktop"
                / "controls"
                / f"{claim.task_id}.json"
            )
            control_action = ""
            if control_path.exists():
                try:
                    control_action = str(
                        json.loads(control_path.read_text(encoding="utf-8")).get(
                            "action"
                        )
                        or ""
                    )
                except (OSError, ValueError, json.JSONDecodeError):
                    control_action = ""
            if desktop_lifecycle_state in {
                "paused",
                "queued",
                "stopped",
                "cancelled",
                "repair_requested",
            } or control_action in {"pause", "stop", "cancel"}:
                current = next(
                    (
                        record
                        for record in self.queue.list_records()
                        if record.task_id == claim.task_id
                    ),
                    None,
                )
                final_status = (
                    current.status
                    if current is not None
                    else (
                        QUEUE_STATUS_WAITING
                        if control_action == "pause"
                        else QUEUE_STATUS_FAILED
                    )
                )
                self._append_scheduler_event(
                    claim.task_id,
                    "desktop_control_interrupted_worker",
                    "worker exit was caused by a desktop lifecycle control",
                    {
                        "desktop_lifecycle_state": desktop_lifecycle_state,
                        "control_action": control_action,
                        "final_queue_status": final_status,
                        "error_type": type(exc).__name__,
                    },
                )
                return claim.task_id, final_status
            task.status = TaskStatus.FAILED
            task.metadata["scheduler_error"] = str(exc)
            fence.submit_stage_result(task, **claim_identity)
            try:
                fence.mark_queue(
                    status=QUEUE_STATUS_FAILED,
                    error=str(exc),
                    **claim_identity,
                )
                self._append_scheduler_event(
                    claim.task_id,
                    "lease_released",
                    "lease released after worker failure",
                    {
                        "worker_id": owner,
                        "lease_owner": claim.lease_owner,
                        "lease_generation": claim.lease_generation,
                        "final_queue_status": QUEUE_STATUS_FAILED,
                    },
                )
            except RuntimeError:
                self._append_scheduler_event(
                    claim.task_id,
                    "stale_worker_fenced",
                    "late worker commit rejected by lease fencing",
                    {"error_type": type(exc).__name__},
                )
            self._append_scheduler_event(
                claim.task_id,
                "worker_failed",
                str(exc),
                {
                    "worker_id": owner,
                    "lease_owner": claim.lease_owner,
                    "lease_generation": claim.lease_generation,
                    "error_type": type(exc).__name__,
                },
            )
            self._append_scheduler_event(
                claim.task_id,
                "scheduler_task_failed",
                str(exc),
                {"error_type": type(exc).__name__},
            )
            return claim.task_id, QUEUE_STATUS_FAILED
        finally:
            stop_heartbeat.set()
            heartbeat_thread.join(timeout=1)
            self._mark_worker_finished()

    def _start_heartbeat_thread(
        self,
        claim: QueueRecord,
        stop_event: threading.Event,
    ) -> threading.Thread:
        interval = max(1, min(self.config.heartbeat_interval_seconds, self.config.lease_seconds // 3 or 1))

        def heartbeat_loop() -> None:
            while not stop_event.wait(interval):
                ok = self.queue.heartbeat(
                    claim.task_id,
                    owner=claim.lease_owner,
                    lease_generation=claim.lease_generation,
                    lease_seconds=self.config.lease_seconds,
                )
                if not ok:
                    self._append_scheduler_event(
                        claim.task_id,
                        "scheduler_heartbeat_stopped",
                        "scheduler heartbeat stopped because lease ownership changed",
                        {
                            "lease_owner": claim.lease_owner,
                            "lease_generation": claim.lease_generation,
                        },
                    )
                    return
                self._append_scheduler_event(
                    claim.task_id,
                    "scheduler_heartbeat",
                    "scheduler lease heartbeat renewed",
                    {
                        "lease_owner": claim.lease_owner,
                        "lease_generation": claim.lease_generation,
                    },
                )

        thread = threading.Thread(
            target=heartbeat_loop,
            name=f"workflow-scheduler-heartbeat-{claim.task_id}",
            daemon=True,
        )
        thread.start()
        return thread

    @staticmethod
    def _queue_status_for_task(task: TaskSession) -> str:
        if task.status is TaskStatus.COMPLETED:
            return QUEUE_STATUS_COMPLETED
        if task.status is TaskStatus.NEEDS_HUMAN:
            return QUEUE_STATUS_WAITING
        return QUEUE_STATUS_FAILED

    def _append_scheduler_event(
        self,
        task_id: str,
        event_type: str,
        message: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.event_store.append(
            RunEvent(
                task_id=task_id,
                stage_id="scheduler",
                stage_run_id="",
                event_type=event_type,
                message=message,
                metadata=metadata or {},
            )
        )

    def _mark_worker_started(self) -> None:
        with self._active_mutex:
            self._active_tasks += 1
            self._peak_active_tasks = max(self._peak_active_tasks, self._active_tasks)

    def _mark_worker_finished(self) -> None:
        with self._active_mutex:
            self._active_tasks -= 1

    def _wrap_runners(self, runners: dict[str, BaseRunner] | RunnerRegistry) -> RunnerRegistry:
        registry = RunnerRegistry()
        if isinstance(runners, RunnerRegistry):
            items = ((name, runners.get(name)) for name in runners._entries)
        else:
            items = runners.items()
        for name, runner in items:
            registry.register(
                name,
                ResourceLimitedRunner(
                    runner,
                    self.limiter,
                    event_callback=self._append_resource_event,
                ),
            )
        return registry

    def _append_resource_event(
        self,
        task_id: str,
        event_type: str,
        metadata: dict[str, Any],
    ) -> None:
        self._append_scheduler_event(
            task_id,
            event_type,
            f"scheduler {event_type.replace('_', ' ')}",
            metadata,
        )

    def _cleanup_orphan_child_processes(self, owner: str) -> None:
        registry_path = self.queue.queue_dir / "child-process-registry.json"
        if not registry_path.exists():
            return
        try:
            payload = json.loads(registry_path.read_text(encoding="utf-8"))
        except Exception:
            return
        records = payload.get("records") if isinstance(payload, dict) else None
        if not isinstance(records, list):
            return
        changed = False
        for record in records:
            if not isinstance(record, dict) or record.get("status") != "running":
                continue
            task_id = str(record.get("task_id") or "")
            child_pid = int(record.get("pid") or 0)
            owner_pid = int(record.get("scheduler_pid") or 0)
            owner_dead = bool(owner_pid and not FileTaskLockStore._pid_alive(owner_pid))
            child_alive = bool(child_pid and FileTaskLockStore._pid_alive(child_pid))
            if not task_id or not owner_dead or not child_alive:
                continue
            self._append_scheduler_event(
                task_id,
                "orphan_process_detected",
                "scheduler restart detected validation child from dead owner",
                {"worker_id": owner, "pid": child_pid, "owner_pid": owner_pid, "attempt_id": record.get("attempt_id", "")},
            )
            self._append_scheduler_event(
                task_id,
                "cancellation_requested",
                "scheduler requested orphan validation process termination",
                {"worker_id": owner, "pid": child_pid, "attempt_id": record.get("attempt_id", "")},
            )
            terminated = _terminate_process(child_pid)
            record["status"] = "terminated" if terminated else "termination_failed"
            record["lifecycle_state"] = "terminated" if terminated else "termination_failed"
            record["ended_at"] = _utc_now()
            record["terminated_at"] = record["ended_at"]
            record["terminated_by"] = owner
            record["exit_code"] = record.get("exit_code")
            record["exit_reason"] = record["status"]
            record["checksum"] = _registry_checksum(record)
            changed = True
            if terminated:
                self._append_scheduler_event(
                    task_id,
                    "orphan_process_terminated",
                    "orphan validation process terminated during restart recovery",
                    {"worker_id": owner, "pid": child_pid, "attempt_id": record.get("attempt_id", "")},
                )
        if changed:
            payload["checksum"] = _registry_checksum(payload)
            tmp_path = registry_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp_path, registry_path)

    def _append_artifact_audit_events(
        self,
        task: TaskSession,
        claim: QueueRecord,
        owner: str,
    ) -> None:
        for artifact in self.artifact_store.list_artifacts(task.task_id):
            if artifact.kind != "integration_conflict_report":
                continue
            content = artifact.content
            base_metadata = {
                "worker_id": owner,
                "lease_owner": claim.lease_owner,
                "lease_generation": claim.lease_generation,
                "queue_generation": claim.generation,
                "artifact_id": artifact.artifact_id,
                "report_sha256": content.get("report_sha256", ""),
                "project_key": content.get("project_key", ""),
            }
            if content.get("conflict_detected"):
                self._append_scheduler_event(
                    task.task_id,
                    "integration_conflict",
                    "serial integration conflict detected",
                    {
                        **base_metadata,
                        "overlapping_files": content.get("overlapping_files", []),
                        "integration_performed": content.get("integration_performed"),
                    },
                )
            if content.get("revalidation_required"):
                self._append_scheduler_event(
                    task.task_id,
                    "revalidation_required",
                    "baseline or conflict requires revalidation",
                    {
                        **base_metadata,
                        "baseline_changed": content.get("baseline_changed"),
                    },
                )
            if (
                content.get("old_approval_valid") is False
                or content.get("old_authorization_valid") is False
            ):
                self._append_scheduler_event(
                    task.task_id,
                    "approval_invalidated",
                    "previous approval or authorization is no longer valid",
                    {
                        **base_metadata,
                        "old_approval_valid": content.get("old_approval_valid"),
                        "old_authorization_valid": content.get(
                            "old_authorization_valid"
                        ),
                        "new_approval_required": content.get(
                            "new_approval_required"
                        ),
                    },
                )
            if content.get("old_authorization_valid") is False:
                self._append_scheduler_event(
                    task.task_id,
                    "authorization_invalidated",
                    "previous authorization is no longer valid",
                    {
                        **base_metadata,
                        "old_authorization_valid": content.get(
                            "old_authorization_valid"
                        ),
                        "new_approval_required": content.get(
                            "new_approval_required"
                        ),
                    },
                )

    def _append_runner_scheduler_events(
        self,
        task: TaskSession,
        claim: QueueRecord,
        owner: str,
    ) -> None:
        artifact_order: dict[str, int] = {}
        order_index = 0
        for stage_run in task.stage_runs:
            for artifact_id in stage_run.output_artifact_ids:
                artifact_order.setdefault(artifact_id, order_index)
                order_index += 1
        pending_events: list[tuple[int, Artifact, dict[str, Any]]] = []
        existing_event_keys = {
            (
                event.event_type,
                str(event.metadata.get("artifact_id") or ""),
            )
            for event in self.event_store.list(task.task_id)
        }
        for artifact in self.artifact_store.list_artifacts(task.task_id):
            events = artifact.content.get("scheduler_events")
            if not isinstance(events, list):
                continue
            for event in events:
                if not isinstance(event, dict):
                    continue
                event_type = str(event.get("event_type") or "")
                if not event_type:
                    continue
                if (event_type, artifact.artifact_id) in existing_event_keys:
                    continue
                pending_events.append(
                    (artifact_order.get(artifact.artifact_id, 100000), artifact, event)
                )
        for _, artifact, event in sorted(
            pending_events, key=lambda item: (item[0], item[1].artifact_id)
        ):
            event_type = str(event.get("event_type") or "")
            if not event_type:
                continue
            metadata = dict(event.get("metadata") or {})
            metadata.update(
                {
                    "worker_id": owner,
                    "lease_owner": claim.lease_owner,
                    "lease_generation": claim.lease_generation,
                    "queue_generation": claim.generation,
                    "artifact_id": artifact.artifact_id,
                }
            )
            self._append_scheduler_event(
                task.task_id,
                event_type,
                str(event.get("message") or event_type.replace("_", " ")),
                metadata,
            )
