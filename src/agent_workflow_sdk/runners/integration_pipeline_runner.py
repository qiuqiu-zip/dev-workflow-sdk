from __future__ import annotations

import filecmp
import os
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import hashlib

from agent_workflow_sdk.core.enums import FailureType, StageResultStatus
from agent_workflow_sdk.core.models import (
    Artifact,
    ContextPackage,
    RunnerCapabilities,
    RunnerError,
    RunEvent,
    StageResult,
)
from agent_workflow_sdk.execution_gate import generate_execution_gate
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.registry import RunnerRegistry


def _event(event_type: str, message: str, **metadata: Any) -> dict[str, Any]:
    return {"event_type": event_type, "message": message, "metadata": metadata}


def _artifact_by_schema(context: ContextPackage, schema: str) -> Artifact | None:
    for artifact in context.input_artifacts:
        if artifact.schema == schema:
            return artifact
    return None


def _stage_metadata(context: ContextPackage) -> dict[str, Any]:
    stage = context.metadata.get("stage", {})
    return stage.get("metadata", {}) if isinstance(stage, dict) else {}


def _task_metadata(context: ContextPackage) -> dict[str, Any]:
    task = context.metadata.get("task", {})
    return task if isinstance(task, dict) else {}


def _resume_metadata(context: ContextPackage) -> dict[str, Any]:
    resume = _task_metadata(context).get("scheduler_resume", {})
    return resume if isinstance(resume, dict) else {}


def _fail(context: ContextPackage, message: str, details: dict[str, Any]) -> StageResult:
    return StageResult(
        task_id=context.task_id,
        stage_id=context.stage_id,
        status=StageResultStatus.FAILED,
        message=message,
        failure_type=FailureType.VALIDATION_ERROR,
        runner_error=RunnerError(
            failure_type=FailureType.VALIDATION_ERROR,
            message=message,
            runner_name=context.runner,
            stage_id=context.stage_id,
            retryable=False,
            details=details,
        ),
    )


def _maybe_crash_integration_failpoint(name: str) -> None:
    if os.environ.get("AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS") != "1":
        return
    if os.environ.get("AGENT_WORKFLOW_INTEGRATION_FAILPOINT") == name:
        os._exit(88)


def _scope_and_baseline(conflict: Artifact | None) -> tuple[str, str]:
    content = conflict.content if conflict is not None else {}
    return (
        str(content.get("current_scope_hash") or ""),
        str(content.get("baseline_sha") or ""),
    )


def _matches_scope(content: dict[str, Any], scope_sha256: str, baseline_sha: str) -> bool:
    return (
        bool(content)
        and str(content.get("scope_sha256") or "") == scope_sha256
        and str(content.get("baseline_sha") or "") == baseline_sha
    )


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sha256_content(content: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _artifact_store(context: ContextPackage):
    from agent_workflow_sdk.memory.artifact_store import FileArtifactStore

    root = str(context.metadata.get("artifact_store_root") or "").strip()
    if not root:
        root = str(_task_metadata(context).get("run_root") or "").strip()
    if not root:
        return None
    return FileArtifactStore(root)


def _scheduler_root(context: ContextPackage) -> Path:
    raw = str(context.metadata.get("artifact_store_root") or "").strip()
    if not raw:
        raw = str(_task_metadata(context).get("run_root") or "").strip()
    if not raw:
        raise ValueError("scheduler root is required")
    return Path(raw).resolve()


def _scheduler_claim(context: ContextPackage) -> dict[str, Any]:
    claim = _task_metadata(context).get("scheduler_claim")
    return claim if isinstance(claim, dict) else {}


def _append_domain_event(
    context: ContextPackage,
    event_type: str,
    message: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    root = str(context.metadata.get("artifact_store_root") or "").strip()
    if not root:
        root = str(_task_metadata(context).get("run_root") or "").strip()
    if not root:
        return
    claim = _scheduler_claim(context)
    stage_run_id = str(context.metadata.get("stage_run_id") or "")
    event_metadata = {
        **(metadata or {}),
        "worker_id": claim.get("worker_id", ""),
        "lease_owner": claim.get("lease_owner", ""),
        "lease_generation": claim.get("lease_generation", 0),
        "queue_generation": claim.get("queue_generation", 0),
        "stage_run_id": stage_run_id,
        "attempt_id": str(context.metadata.get("attempt") or ""),
    }
    event_metadata["event_idempotency_key"] = (
        f"{context.task_id}:{stage_run_id}:{event_type}:"
        f"{event_metadata.get('store_generation', '')}:"
        f"{event_metadata.get('artifact_sha256', '')}:"
        f"{event_metadata.get('receipt_sha256', '')}"
    )
    store = FileEventStore(root)
    existing = {
        str(event.metadata.get("event_idempotency_key") or "")
        for event in store.list(context.task_id)
    }
    if event_metadata["event_idempotency_key"] in existing:
        return
    store.append(
        RunEvent(
            task_id=context.task_id,
            stage_id=context.stage_id,
            stage_run_id=stage_run_id,
            event_type=event_type,
            message=message,
            lifecycle_source="runner_action",
            metadata=event_metadata,
        )
    )


def _verify_scheduler_lease(context: ContextPackage, action: str) -> dict[str, Any]:
    claim = _scheduler_claim(context)
    if not claim:
        return {"checked": False, "reason": "no_scheduler_claim", "action": action}
    root = _scheduler_root(context)
    queue_path = root / "_scheduler" / "queue.json"
    if not queue_path.exists():
        raise RuntimeError(f"scheduler lease fence failed before {action}: queue missing")
    data = json.loads(queue_path.read_text(encoding="utf-8"))
    records = data.get("records") if isinstance(data, dict) else []
    record = next(
        (item for item in records if isinstance(item, dict) and item.get("task_id") == context.task_id),
        None,
    )
    if record is None:
        raise RuntimeError(f"scheduler lease fence failed before {action}: queue record missing")
    expected_owner = str(claim.get("lease_owner") or "")
    expected_lease_generation = int(claim.get("lease_generation") or 0)
    expected_queue_generation = int(claim.get("queue_generation") or 0)
    now = time.time()
    valid = (
        record.get("status") == "running"
        and str(record.get("lease_owner") or "") == expected_owner
        and int(record.get("lease_generation") or 0) == expected_lease_generation
        and int(record.get("generation") or 0) == expected_queue_generation
        and float(record.get("lease_expires_at") or 0) > now
    )
    if not valid:
        raise RuntimeError(
            "scheduler lease fence failed before "
            f"{action}: status={record.get('status')!r}, "
            f"owner={record.get('lease_owner')!r}, "
            f"lease_generation={record.get('lease_generation')!r}, "
            f"generation={record.get('generation')!r}"
        )
    return {
        "checked": True,
        "action": action,
        "lease_owner": expected_owner,
        "lease_generation": expected_lease_generation,
        "queue_generation": expected_queue_generation,
        "lease_expires_at": record.get("lease_expires_at"),
    }


def _test_wait_at_integration_boundary(context: ContextPackage, action: str) -> None:
    if os.environ.get("AGENT_WORKFLOW_ENABLE_TEST_FAILPOINTS") != "1":
        return
    metadata = context.metadata.get("test_integration_boundary_wait")
    if not isinstance(metadata, dict) or str(metadata.get("action") or "") != action:
        return
    root = metadata.get("dir")
    if not root:
        return
    wait_dir = Path(str(root))
    wait_dir.mkdir(parents=True, exist_ok=True)
    (wait_dir / f"{action}.ready").write_text(
        json.dumps(
            {
                "task_id": context.task_id,
                "stage_id": context.stage_id,
                "action": action,
                "pid": os.getpid(),
                "ready_at_epoch": time.time(),
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    release_path = wait_dir / f"{action}.release"
    deadline = time.time() + float(metadata.get("timeout_seconds") or 10)
    while not release_path.exists():
        if time.time() >= deadline:
            raise RuntimeError(f"test integration boundary wait timeout at {action}")
        time.sleep(0.02)


def _authorization_store_path(context: ContextPackage, authorization_id: str) -> Path:
    safe = authorization_id.replace("/", "_").replace("\\", "_").replace("..", "_")
    safe_task = context.task_id.replace("/", "_").replace("\\", "_").replace("..", "_")
    return _scheduler_root(context) / "_scheduler" / "authorizations" / safe_task / f"{safe}.json"


class _FileLock:
    def __init__(self, path: Path, *, timeout_seconds: float = 5.0) -> None:
        self.path = path
        self.timeout_seconds = timeout_seconds
        self._handle = None

    def __enter__(self):
        import msvcrt

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a+b")
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"lock timeout for {self.path}")
                time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb):
        import msvcrt

        if self._handle is not None:
            self._handle.seek(0)
            msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            self._handle.close()
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any], *, suffix: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + suffix)
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    tmp_path.replace(path)


def _read_authorization_state(context: ContextPackage, authorization_id: str) -> dict[str, Any] | None:
    path = _authorization_store_path(context, authorization_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return {"path": str(path), **data}


def _write_authorization_state(
    context: ContextPackage,
    *,
    authorization_id: str,
    state: str,
    payload: dict[str, Any],
    expected_state: str | None = None,
    expected_generation: int | None = None,
) -> dict[str, Any]:
    path = _authorization_store_path(context, authorization_id)
    with _FileLock(path.with_suffix(path.suffix + ".lock")):
        generation = 1
        current: dict[str, Any] = {}
        if path.exists():
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
                if str(current.get("task_id") or "") != context.task_id:
                    raise RuntimeError(
                        "authorization persistent record task mismatch: "
                        f"expected {context.task_id!r}, found {current.get('task_id')!r}"
                    )
                if str(current.get("authorization_id") or "") != authorization_id:
                    raise RuntimeError(
                        "authorization persistent record authorization mismatch: "
                        f"expected {authorization_id!r}, found {current.get('authorization_id')!r}"
                    )
                if expected_state is not None and current.get("state") != expected_state:
                    raise RuntimeError(
                        "authorization CAS state mismatch: "
                        f"expected {expected_state!r}, found {current.get('state')!r}"
                    )
                if expected_generation is not None and int(current.get("generation") or 0) != expected_generation:
                    raise RuntimeError(
                        "authorization CAS generation mismatch: "
                        f"expected {expected_generation!r}, found {current.get('generation')!r}"
                    )
                generation = int(current.get("generation") or 0) + 1
            except Exception:
                if expected_state is not None or expected_generation is not None:
                    raise
                generation = 1
        transition = f"{current.get('state') or '<none>'}->{state}"
        allowed_transitions = {
            "<none>->ready",
            "ready->reserved",
            "reserved->reserved",
            "reserved->consumed",
            "reserved->failed_requires_reapproval",
        }
        if transition not in allowed_transitions:
            raise RuntimeError(f"authorization state transition is not allowed: {transition}")
        if transition == "reserved->reserved":
            if str(current.get("task_id") or "") != context.task_id:
                raise RuntimeError(
                    "authorization reserved takeover task mismatch: "
                    f"expected {context.task_id!r}, found {current.get('task_id')!r}"
                )
            if str(current.get("authorization_id") or "") != authorization_id:
                raise RuntimeError(
                    "authorization reserved takeover authorization mismatch: "
                    f"expected {authorization_id!r}, found {current.get('authorization_id')!r}"
                )
            invariant_keys = (
                "scope_sha256",
                "baseline_sha",
                "approved_patch_artifact_ref",
                "approved_patch_sha256",
                "conflict_report_ref",
                "conflict_report_sha256",
                "integration_workspace",
                "approval_decision_ref",
                "approval_decision_sha256",
                "revalidation_artifact_ref",
                "revalidation_artifact_sha256",
                "one_shot",
            )
            for key in invariant_keys:
                if str(current.get(key) or "") != str(payload.get(key) or ""):
                    raise RuntimeError(
                        "authorization reserved takeover binding mismatch: "
                        f"{key} expected {current.get(key)!r}, found {payload.get(key)!r}"
                    )
            previous_lease_generation = int(current.get("lease_generation") or 0)
            next_lease_generation = int(payload.get("lease_generation") or 0)
            if previous_lease_generation and next_lease_generation <= previous_lease_generation:
                raise RuntimeError(
                    "authorization reserved takeover requires a newer lease generation: "
                    f"previous {previous_lease_generation}, next {next_lease_generation}"
                )
        record = {
            **current,
            **payload,
            "authorization_id": authorization_id,
            "task_id": context.task_id,
            "state": state,
            "generation": generation,
            "previous_state": str(current.get("state") or ""),
            "previous_generation": int(current.get("generation") or 0),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        record["record_sha256"] = hashlib.sha256(
            json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        _atomic_write_json(path, record, suffix=f".tmp-{context.stage_id}")
        return {"path": str(path), "lock_path": str(path.with_suffix(path.suffix + ".lock")), **record}


def _side_effect_receipt_path(context: ContextPackage, authorization_id: str) -> Path:
    safe = authorization_id.replace("/", "_").replace("\\", "_").replace("..", "_")
    return _scheduler_root(context) / "_scheduler" / "side-effects" / context.task_id / f"{safe}.json"


def _read_side_effect_receipt(context: ContextPackage, authorization_id: str) -> dict[str, Any] | None:
    path = _side_effect_receipt_path(context, authorization_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return {"path": str(path), **data}


def _write_side_effect_receipt(
    context: ContextPackage,
    *,
    authorization_id: str,
    target_file: str,
    before_sha256: str,
    after_sha256: str,
    workspace_sha256: str,
) -> dict[str, Any]:
    path = _side_effect_receipt_path(context, authorization_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    claim = _scheduler_claim(context)
    receipt = {
        "authorization_id": authorization_id,
        "task_id": context.task_id,
        "stage_id": context.stage_id,
        "stage_run_id": str(context.metadata.get("stage_run_id") or ""),
        "attempt_id": str(context.metadata.get("attempt") or ""),
        "worker_id": claim.get("worker_id", ""),
        "lease_owner": claim.get("lease_owner", ""),
        "lease_generation": claim.get("lease_generation", 0),
        "target_file": target_file,
        "before_sha256": before_sha256,
        "after_sha256": after_sha256,
        "workspace_sha256": workspace_sha256,
        "written_at": datetime.now(timezone.utc).isoformat(),
    }
    receipt["receipt_sha256"] = hashlib.sha256(
        json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("receipt_sha256") != receipt["receipt_sha256"]:
            raise RuntimeError("side-effect receipt already exists with different content")
        return {"path": str(path), **existing}
    _atomic_write_json(path, receipt, suffix=f".tmp-{context.stage_id}")
    return {"path": str(path), **receipt}


def _artifact_receipt(context: ContextPackage, artifact: Artifact) -> dict[str, Any] | None:
    store = _artifact_store(context)
    if store is None:
        return None
    try:
        receipt = store.read_receipt(artifact.task_id, artifact.artifact_id)
    except Exception:
        return None
    if not isinstance(receipt, dict):
        return None
    return receipt


def _verify_artifact(
    context: ContextPackage,
    artifact: Artifact | None,
    *,
    schema: str,
    stage_id: str | None = None,
    expected_sha256: str = "",
) -> tuple[bool, dict[str, Any]]:
    if artifact is None:
        return False, {"missing_schema": schema}
    content_sha256 = _sha256_content(artifact.content)
    receipt = _artifact_receipt(context, artifact)
    manifest = None
    store = _artifact_store(context)
    if store is not None:
        try:
            manifest = store.latest_manifest_entry(artifact.task_id, artifact.artifact_id)
        except Exception:
            manifest = None
    artifact_file_sha256 = ""
    if receipt is not None and receipt.get("artifact_path"):
        path = Path(str(receipt.get("artifact_path")))
        if path.exists():
            artifact_file_sha256 = _file_sha256(path)
    receipt_payload = dict(receipt or {})
    receipt_sha = str(receipt_payload.pop("receipt_sha256", ""))
    computed_receipt_sha = hashlib.sha256(
        json.dumps(receipt_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest() if receipt is not None else ""
    receipt_ok = (
        receipt is not None
        and receipt.get("task_id") == artifact.task_id == context.task_id
        and receipt.get("artifact_id") == artifact.artifact_id
        and receipt.get("schema") == artifact.schema == schema
        and receipt.get("stage_id") == artifact.stage_id
        and receipt.get("content_sha256") == content_sha256
        and receipt.get("artifact_file_sha256") == artifact_file_sha256
        and receipt_sha == computed_receipt_sha
    )
    manifest_ok = (
        manifest is not None
        and manifest.get("task_id") == artifact.task_id
        and manifest.get("artifact_id") == artifact.artifact_id
        and manifest.get("schema") == artifact.schema
        and manifest.get("stage_id") == artifact.stage_id
        and manifest.get("content_sha256") == content_sha256
        and manifest.get("artifact_file_sha256") == artifact_file_sha256
        and manifest.get("receipt_sha256") == receipt_sha
    )
    stage_ok = stage_id is None or artifact.stage_id == stage_id
    expected_ok = not expected_sha256 or expected_sha256 == content_sha256
    ok = bool(
        artifact.task_id == context.task_id
        and artifact.schema == schema
        and stage_ok
        and receipt_ok
        and manifest_ok
        and expected_ok
    )
    return ok, {
        "artifact_id": artifact.artifact_id,
        "task_id": artifact.task_id,
        "schema": artifact.schema,
        "stage_id": artifact.stage_id,
        "content_sha256": content_sha256,
        "expected_sha256": expected_sha256,
        "receipt_ok": receipt_ok,
        "manifest_ok": manifest_ok,
        "artifact_file_sha256": artifact_file_sha256,
        "stage_ok": stage_ok,
        "expected_ok": expected_ok,
    }


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _workspace_sha256(workspace: Path) -> str:
    entries: list[dict[str, str]] = []
    if workspace.exists():
        for path in sorted(workspace.rglob("*")):
            if path.is_file():
                entries.append(
                    {
                        "path": path.relative_to(workspace).as_posix(),
                        "sha256": _file_sha256(path),
                    }
                )
    return hashlib.sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _reject_reparse_tree(path: Path) -> None:
    if not path.exists():
        return
    candidates = [path, *path.rglob("*")]
    for candidate in candidates:
        is_junction = False
        try:
            is_junction = bool(getattr(candidate, "is_junction", lambda: False)())
        except OSError:
            is_junction = False
        if candidate.is_symlink() or is_junction:
            raise ValueError("symlink or junction is not allowed in integration workspace boundary")


def _safe_relative_path(value: str) -> str:
    normalized = str(value or "").replace("\\", "/")
    parts = Path(normalized).parts
    if (
        not normalized
        or Path(normalized).is_absolute()
        or normalized.startswith("/")
        or normalized.startswith("//")
        or ".." in parts
        or ":" in normalized
    ):
        raise ValueError("path is outside authorized integration workspace")
    return normalized


def _safe_child(root: Path, relative: str) -> Path:
    root_resolved = root.resolve()
    child = (root_resolved / _safe_relative_path(relative)).resolve()
    try:
        child.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError("path escapes authorized integration workspace") from exc
    return child


def _integration_root(context: ContextPackage, baseline_workspace: Path) -> Path:
    del baseline_workspace
    return _scheduler_root(context)


def _workspace_for(
    context: ContextPackage,
    *,
    baseline_workspace: Path,
    scope_sha256: str,
    kind: str,
) -> Path:
    safe_task = context.task_id.replace("/", "_").replace("\\", "_").replace("..", "_")
    safe_scope = (scope_sha256 or "unknown-scope")[:24]
    return (
        _integration_root(context, baseline_workspace)
        / "_integration"
        / safe_task
        / safe_scope
        / kind
    ).resolve()


def _prepare_owned_workspace(
    workspace: Path,
    *,
    baseline_workspace: Path,
    context: ContextPackage,
    scope_sha256: str,
) -> dict[str, Any]:
    _reject_reparse_tree(baseline_workspace)
    owner_marker = workspace / ".agent-workflow-integration-owner.json"
    owner_receipt = (
        _integration_root(context, baseline_workspace)
        / "_integration"
        / "ownership"
        / context.task_id
        / f"{scope_sha256}-{workspace.name}.json"
    )
    expected_owner = {
        "owner": "agent-workflow-sdk",
        "task_id": context.task_id,
        "scope_sha256": scope_sha256,
        "workspace": str(workspace),
    }
    if workspace.exists():
        _reject_reparse_tree(workspace)
        if not owner_marker.exists():
            raise ValueError("integration workspace exists without SDK ownership marker")
        if not owner_receipt.exists():
            raise ValueError("integration workspace exists without scheduler ownership receipt")
        try:
            current_owner = json.loads(owner_marker.read_text(encoding="utf-8"))
            current_receipt = json.loads(owner_receipt.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("integration workspace ownership marker is invalid") from exc
        if {
            "owner": current_owner.get("owner"),
            "task_id": current_owner.get("task_id"),
            "scope_sha256": current_owner.get("scope_sha256"),
            "workspace": current_owner.get("workspace"),
        } != expected_owner:
            raise ValueError("integration workspace ownership marker mismatch")
        if {
            "owner": current_receipt.get("owner"),
            "task_id": current_receipt.get("task_id"),
            "scope_sha256": current_receipt.get("scope_sha256"),
            "workspace": current_receipt.get("workspace"),
        } != expected_owner:
            raise ValueError("integration workspace ownership receipt mismatch")
        shutil.rmtree(workspace)
    workspace.parent.mkdir(parents=True, exist_ok=True)
    owner_receipt.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(baseline_workspace, workspace, symlinks=False)
    _reject_reparse_tree(workspace)
    owner_marker.write_text(
        json.dumps(
            {**expected_owner, "created_at": datetime.now(timezone.utc).isoformat()},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    owner_receipt.write_text(
        json.dumps(
            {**expected_owner, "created_at": datetime.now(timezone.utc).isoformat()},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return {
        "workspace": str(workspace),
        "owner_marker": str(owner_marker),
        "ownership_receipt": str(owner_receipt),
        "workspace_sha256": _workspace_sha256(workspace),
    }


def _verify_existing_owned_workspace(
    workspace: Path,
    *,
    baseline_workspace: Path,
    context: ContextPackage,
    scope_sha256: str,
) -> dict[str, Any]:
    _reject_reparse_tree(baseline_workspace)
    if not workspace.exists():
        raise ValueError("integration workspace is missing for receipt recovery")
    _reject_reparse_tree(workspace)
    owner_marker = workspace / ".agent-workflow-integration-owner.json"
    owner_receipt = (
        _integration_root(context, baseline_workspace)
        / "_integration"
        / "ownership"
        / context.task_id
        / f"{scope_sha256}-{workspace.name}.json"
    )
    expected_owner = {
        "owner": "agent-workflow-sdk",
        "task_id": context.task_id,
        "scope_sha256": scope_sha256,
        "workspace": str(workspace),
    }
    if not owner_marker.exists() or not owner_receipt.exists():
        raise ValueError("integration workspace ownership proof is missing")
    current_owner = json.loads(owner_marker.read_text(encoding="utf-8"))
    current_receipt = json.loads(owner_receipt.read_text(encoding="utf-8"))
    for proof in (current_owner, current_receipt):
        if {
            "owner": proof.get("owner"),
            "task_id": proof.get("task_id"),
            "scope_sha256": proof.get("scope_sha256"),
            "workspace": proof.get("workspace"),
        } != expected_owner:
            raise ValueError("integration workspace ownership proof mismatch")
    return {
        "workspace": str(workspace),
        "owner_marker": str(owner_marker),
        "ownership_receipt": str(owner_receipt),
        "workspace_sha256": _workspace_sha256(workspace),
    }


def _run_validation_subprocess(
    argv: list[str],
    *,
    cwd: Path,
    expected_stdout: str = "",
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    if not argv or not all(isinstance(item, str) and item for item in argv):
        raise ValueError("validation argv must be a non-empty string array")
    started_dt = datetime.now(timezone.utc)
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        shell=False,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout_seconds)
        exit_code = int(process.returncode)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
        exit_code = 124
        stderr = ((stderr or "") + "\nvalidation timed out").strip()
    ended_dt = datetime.now(timezone.utc)
    expected_matched = expected_stdout in (stdout or "") if expected_stdout else True
    return {
        "argv": list(argv),
        "cwd": str(cwd),
        "pid": str(process.pid),
        "started_at": started_dt.isoformat(),
        "ended_at": ended_dt.isoformat(),
        "duration_seconds": (ended_dt - started_dt).total_seconds(),
        "exit_code": exit_code,
        "expected_stdout": expected_stdout,
        "expected_stdout_matched": expected_matched,
        "stdout_excerpt": (stdout or "")[-2000:],
        "stderr_excerpt": (stderr or "")[-2000:],
        "status": "passed" if exit_code == 0 and expected_matched else "failed",
    }


class IntegrationApprovalValidationRunner(BaseRunner):
    name = "integration_approval_validate"

    @property
    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            runner_name=self.name,
            supported_roles=["integrator"],
            supported_sandboxes=["read_only"],
            can_read_workspace=True,
        )

    def run(self, context: ContextPackage) -> StageResult:
        conflict = _artifact_by_schema(context, "integration_conflict_report")
        approval = _artifact_by_schema(context, "approval_decision")
        proposal = _artifact_by_schema(context, "integration_resolution_proposal")
        if conflict is None or approval is None:
            return _fail(
                context,
                "integration approval validation requires conflict report and approval decision",
                {"missing": ["integration_conflict_report", "approval_decision"]},
            )
        for artifact, schema in (
            (conflict, "integration_conflict_report"),
            (approval, "approval_decision"),
            (proposal, "integration_resolution_proposal"),
        ):
            ok, details = _verify_artifact(context, artifact, schema=schema)
            if not ok:
                return _fail(context, f"{schema} artifact receipt validation failed", details)
        scope_sha256, baseline_sha = _scope_and_baseline(conflict)
        approved = str(approval.content.get("status") or "").lower() in {
            "approved",
            "authorized",
            "ready",
        }
        proposal_ref = str(approval.content.get("resolution_proposal_ref") or "")
        proposal_matches = (
            proposal is not None
            and proposal.artifact_id == proposal_ref
            and _matches_scope(proposal.content, scope_sha256, baseline_sha)
        )
        valid = approved and proposal_matches and _matches_scope(approval.content, scope_sha256, baseline_sha)
        _append_domain_event(
            context,
            "approval_validated" if valid else "approval_validation_failed",
            "new integration approval validated for current scope" if valid else "new integration approval failed validation for current scope",
            {"status": "passed" if valid else "failed"},
        )
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-integration_approval_validation_result",
            stage_id=context.stage_id,
            name="integration_approval_validation_result",
            kind="integration_approval_validation_result",
            schema="integration_approval_validation_result",
            content={
                "task_id": context.task_id,
                "status": "passed" if valid else "failed",
                "approval_artifact_ref": approval.artifact_id,
                "resolution_proposal_ref": proposal_ref,
                "conflict_report_ref": conflict.artifact_id,
                "scope_sha256": scope_sha256,
                "baseline_sha": baseline_sha,
                "approved": approved,
                "proposal_matches": proposal_matches,
                "workspace_write_performed": False,
            },
        )
        if not approved:
            return _fail(context, "integration approval was rejected", artifact.content)
        if not valid:
            return _fail(context, "new approval does not match current integration scope", artifact.content)
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="integration approval validated",
        )


class IntegrationRevalidationCheckRunner(BaseRunner):
    name = "integration_revalidation_check"

    @property
    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            runner_name=self.name,
            supported_roles=["validator"],
            supported_sandboxes=["local_validation", "read_only"],
            can_read_workspace=True,
        )

    def run(self, context: ContextPackage) -> StageResult:
        conflict = _artifact_by_schema(context, "integration_conflict_report")
        approval = _artifact_by_schema(context, "approval_decision")
        patch = _artifact_by_schema(context, "integration_approved_patch")
        spec = _artifact_by_schema(context, "integration_revalidation_spec")
        existing = _artifact_by_schema(context, "integration_revalidation_result")
        if conflict is None:
            return _fail(
                context,
                "integration revalidation requires conflict report",
                {"missing": ["integration_conflict_report"]},
            )
        scope_sha256, baseline_sha = _scope_and_baseline(conflict)
        if spec is not None:
            if approval is None or patch is None:
                return _fail(
                    context,
                    "workflow revalidation requires approval decision and approved patch",
                    {"missing": ["approval_decision", "integration_approved_patch"]},
                )
            for artifact, schema in (
                (conflict, "integration_conflict_report"),
                (approval, "approval_decision"),
                (patch, "integration_approved_patch"),
                (spec, "integration_revalidation_spec"),
            ):
                ok, details = _verify_artifact(context, artifact, schema=schema)
                if not ok:
                    return _fail(context, f"{schema} artifact receipt validation failed", details)
            if not _matches_scope(patch.content, scope_sha256, baseline_sha):
                return _fail(context, "approved patch is stale for revalidation", patch.content)
            if not _matches_scope(spec.content, scope_sha256, baseline_sha):
                return _fail(context, "revalidation spec is stale for current scope", spec.content)
            baseline_workspace = Path(str(conflict.content.get("baseline_workspace") or ""))
            if not baseline_workspace.exists():
                return _fail(context, "baseline workspace is required for revalidation", conflict.content)
            preview_workspace = _workspace_for(
                context,
                baseline_workspace=baseline_workspace,
                scope_sha256=scope_sha256,
                kind="preview",
            )
            try:
                ownership = _prepare_owned_workspace(
                    preview_workspace,
                    baseline_workspace=baseline_workspace,
                    context=context,
                    scope_sha256=scope_sha256,
                )
                target = _safe_child(preview_workspace, str(patch.content.get("target_file") or ""))
            except ValueError as exc:
                return _fail(context, str(exc), {"workspace": str(preview_workspace)})
            before = target.read_text(encoding="utf-8") if target.exists() else ""
            if _sha256_text(before) != str(patch.content.get("before_content_sha256") or ""):
                return _fail(
                    context,
                    "preview workspace target does not match patch baseline",
                    {"target_file": patch.content.get("target_file", "")},
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(patch.content.get("after_content") or ""), encoding="utf-8")
            argv = list(spec.content.get("argv") or spec.content.get("command") or [])
            expected_stdout = str(spec.content.get("expected_stdout") or "")
            if not expected_stdout:
                return _fail(context, "revalidation expected_stdout assertion is required", spec.content)
            timeout_seconds = int(spec.content.get("timeout_seconds") or 60)
            target_before_subprocess_sha = _sha256_text(target.read_text(encoding="utf-8"))
            workspace_before_subprocess_sha = _workspace_sha256(preview_workspace)
            _append_domain_event(
                context,
                "revalidation_started",
                "integration revalidation subprocess started",
                {"argv": argv, "preview_workspace": str(preview_workspace)},
            )
            run = _run_validation_subprocess(
                argv,
                cwd=preview_workspace,
                expected_stdout=expected_stdout,
                timeout_seconds=timeout_seconds,
            )
            target_after_subprocess_sha = _sha256_text(target.read_text(encoding="utf-8")) if target.exists() else ""
            workspace_after_subprocess_sha = _workspace_sha256(preview_workspace)
            target_after_passed = target_after_subprocess_sha == str(patch.content.get("after_content_sha256") or "")
            workspace_after_passed = workspace_after_subprocess_sha == workspace_before_subprocess_sha
            preview_baseline_derived = _same_files_except(
                preview_workspace,
                baseline_workspace,
                str(patch.content.get("target_file") or ""),
            )
            actual_assertions = [
                {
                    "type": "expected_stdout",
                    "expected": expected_stdout,
                    "passed": bool(run["expected_stdout_matched"]),
                },
                {
                    "type": "target_after_sha256",
                    "expected": patch.content.get("after_content_sha256", ""),
                    "actual": target_after_subprocess_sha,
                    "passed": target_after_passed,
                },
                {
                    "type": "workspace_after_subprocess_sha256",
                    "expected": workspace_before_subprocess_sha,
                    "actual": workspace_after_subprocess_sha,
                    "passed": workspace_after_passed,
                },
                {
                    "type": "preview_baseline_derived",
                    "expected": True,
                    "actual": preview_baseline_derived,
                    "passed": preview_baseline_derived,
                },
            ]
            all_assertions_passed = all(bool(item.get("passed")) for item in actual_assertions)
            status = "passed" if run["exit_code"] == 0 and all_assertions_passed else "failed"
            _append_domain_event(
                context,
                "revalidation_passed" if status == "passed" else "revalidation_failed",
                "integration revalidation subprocess completed",
                {"status": status},
            )
            result_content = {
                "task_id": context.task_id,
                "status": status,
                "baseline_sha": baseline_sha,
                "scope_sha256": scope_sha256,
                "command": argv,
                "argv": argv,
                "cwd": run["cwd"],
                "pid": run["pid"],
                "started_at": run["started_at"],
                "ended_at": run["ended_at"],
                "duration_seconds": run["duration_seconds"],
                "exit_code": run["exit_code"],
                "expected_stdout": expected_stdout,
                "expected_stdout_matched": run["expected_stdout_matched"],
                "stdout_excerpt": run["stdout_excerpt"],
                "stderr_excerpt": run["stderr_excerpt"],
                "conflict_report_ref": conflict.artifact_id,
                "approval_decision_ref": approval.artifact_id,
                "approved_patch_artifact_ref": patch.artifact_id,
                "approved_patch_sha256": _sha256_content(patch.content),
                "baseline_workspace": str(baseline_workspace),
                "preview_workspace": str(preview_workspace),
                "preview_workspace_sha256_before_subprocess": workspace_before_subprocess_sha,
                "preview_workspace_sha256": workspace_after_subprocess_sha,
                "preview_baseline_derived": preview_baseline_derived,
                "preview_workspace_owner_marker": ownership["owner_marker"],
                "preview_workspace_ownership_receipt": ownership["ownership_receipt"],
                "business_workspace_write_performed": False,
                "isolated_preview_write_performed": True,
                "target_file": patch.content.get("target_file", ""),
                "expected_after_content_sha256": patch.content.get("after_content_sha256", ""),
                "target_sha256_before_subprocess": target_before_subprocess_sha,
                "target_sha256_after_subprocess": target_after_subprocess_sha,
                "actual_assertions": actual_assertions,
                "all_actual_assertions_passed": all_assertions_passed,
                "validation_execution_count": 1,
                "workspace_write_performed": False,
            }
            revalidation = Artifact(
                task_id=context.task_id,
                artifact_id=f"{context.stage_id}-integration_revalidation_result",
                stage_id=context.stage_id,
                name="integration_revalidation_result",
                kind="integration_revalidation_result",
                schema="integration_revalidation_result",
                content=result_content,
            )
        elif existing is not None:
            revalidation = existing
        else:
            return _fail(
                context,
                "integration revalidation requires a validation spec or result",
                {"missing": ["integration_revalidation_spec", "integration_revalidation_result"]},
            )
        passed = str(revalidation.content.get("status") or "").lower() in {
            "passed",
            "pass",
            "success",
            "ok",
        }
        assertions = revalidation.content.get("actual_assertions")
        assertions_passed = (
            isinstance(assertions, list)
            and bool(assertions)
            and all(bool(item.get("passed")) for item in assertions if isinstance(item, dict))
        )
        valid = (
            passed
            and _matches_scope(revalidation.content, scope_sha256, baseline_sha)
            and assertions_passed
            and str(revalidation.content.get("target_sha256_after_subprocess") or "")
            == str(revalidation.content.get("expected_after_content_sha256") or "")
        )
        _append_domain_event(
            context,
            "revalidation_result_checked",
            "integration revalidation result inspected",
            {"status": "passed" if valid else "failed"},
        )
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-integration_revalidation_check_result",
            stage_id=context.stage_id,
            name="integration_revalidation_check_result",
            kind="integration_revalidation_check_result",
            schema="integration_revalidation_check_result",
            content={
                "task_id": context.task_id,
                "status": "passed" if valid else "failed",
                "revalidation_artifact_ref": revalidation.artifact_id,
                "conflict_report_ref": conflict.artifact_id,
                "scope_sha256": scope_sha256,
                "baseline_sha": baseline_sha,
                "workspace_write_performed": False,
            },
        )
        if not valid:
            return _fail(context, "integration revalidation is missing, failed, or stale", artifact.content)
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[revalidation, artifact] if spec is not None else [artifact],
            message="integration revalidation checked",
        )


class IntegrationAuthorizationIssueRunner(BaseRunner):
    name = "integration_authorization_issue"

    @property
    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            runner_name=self.name,
            supported_roles=["integrator"],
            supported_sandboxes=["read_only"],
            can_read_workspace=True,
        )

    def run(self, context: ContextPackage) -> StageResult:
        approval = _artifact_by_schema(context, "approval_decision")
        request = _artifact_by_schema(context, "approval_request")
        revalidation = _artifact_by_schema(context, "integration_revalidation_result")
        patch = _artifact_by_schema(context, "integration_approved_patch")
        conflict = _artifact_by_schema(context, "integration_conflict_report")
        if approval is None or request is None or revalidation is None or patch is None or conflict is None:
            return _fail(
                context,
                "authorization requires conflict, approval request, decision, approved patch, and revalidation",
                {"missing": ["integration_conflict_report", "approval_request", "approval_decision", "integration_approved_patch", "integration_revalidation_result"]},
            )
        for artifact, schema in (
            (conflict, "integration_conflict_report"),
            (request, "approval_request"),
            (approval, "approval_decision"),
            (patch, "integration_approved_patch"),
            (revalidation, "integration_revalidation_result"),
        ):
            ok, details = _verify_artifact(context, artifact, schema=schema)
            if not ok:
                return _fail(context, f"{schema} artifact receipt validation failed", details)
        if str(revalidation.content.get("status") or "").lower() != "passed":
            return _fail(context, "authorization requires passed revalidation", revalidation.content)
        if not bool(revalidation.content.get("all_actual_assertions_passed")):
            return _fail(context, "authorization requires all revalidation assertions to pass", revalidation.content)
        scope_sha256 = str(revalidation.content.get("scope_sha256") or "")
        baseline_sha = str(revalidation.content.get("baseline_sha") or "")
        if not _matches_scope(patch.content, scope_sha256, baseline_sha):
            return _fail(context, "authorization requires patch matching passed revalidation", patch.content)
        baseline_workspace = Path(str(conflict.content.get("baseline_workspace") or ""))
        integration_workspace = _workspace_for(
            context,
            baseline_workspace=baseline_workspace,
            scope_sha256=scope_sha256,
            kind="workspace",
        )
        gate = generate_execution_gate(
            task_id=context.task_id,
            stage_id=context.stage_id,
            approval_decision=approval,
            approval_request=request,
        )
        if gate.artifact is None:
            return _fail(context, gate.blocked_reason or "authorization blocked", {})
        gate.artifact.artifact_id = f"{context.stage_id}-integration_execution_authorization"
        gate.artifact.kind = "integration_execution_authorization"
        gate.artifact.schema = "integration_execution_authorization"
        gate.artifact.name = "integration_execution_authorization"
        gate.artifact.content.update(
            {
                "task_id": context.task_id,
                "authorization_id": "integration-execution-authorization",
                "authorization_status": "READY_FOR_ISOLATED_INTEGRATION",
                "status": "authorized",
                "state": "ready",
                "scope_sha256": scope_sha256,
                "baseline_sha": baseline_sha,
                "approval_decision_ref": approval.artifact_id,
                "approval_decision_sha256": _sha256_content(approval.content),
                "revalidation_artifact_ref": revalidation.artifact_id,
                "revalidation_artifact_sha256": _sha256_content(revalidation.content),
                "approved_patch_artifact_ref": patch.artifact_id,
                "approved_patch_sha256": _sha256_content(patch.content),
                "conflict_report_ref": conflict.artifact_id,
                "conflict_report_sha256": _sha256_content(conflict.content),
                "left_patch_sha256": conflict.content.get("left_task", {}).get("actual_patch_sha256", ""),
                "right_patch_sha256": conflict.content.get("right_task", {}).get("actual_patch_sha256", ""),
                "integration_workspace": str(integration_workspace),
                "integration_workspace_sha256": "",
                "validation_result": "passed",
                "execution_allowed": True,
                "workspace_write_allowed": True,
                "isolated_workspace_write_allowed": True,
                "real_workspace_write_allowed": False,
                "one_shot": True,
                "consumed": False,
                "issued_at": datetime.now(timezone.utc).isoformat(),
                "expires_at": "",
                "workspace_write_performed": False,
            }
        )
        try:
            authorization_store_record = _write_authorization_state(
                context,
                authorization_id=str(gate.artifact.content["authorization_id"]),
                state="ready",
                payload={
                    "scope_sha256": scope_sha256,
                    "baseline_sha": baseline_sha,
                    "approval_decision_ref": approval.artifact_id,
                    "approval_decision_sha256": _sha256_content(approval.content),
                    "revalidation_artifact_ref": revalidation.artifact_id,
                    "revalidation_artifact_sha256": _sha256_content(revalidation.content),
                    "approved_patch_artifact_ref": patch.artifact_id,
                    "approved_patch_sha256": _sha256_content(patch.content),
                    "conflict_report_ref": conflict.artifact_id,
                    "conflict_report_sha256": _sha256_content(conflict.content),
                    "one_shot": True,
                },
            )
        except Exception as exc:
            return _fail(
                context,
                "authorization store record could not be persisted",
                {"error": str(exc)},
            )
        _append_domain_event(
            context,
            "authorization_issued",
            "one-shot isolated integration authorization issued",
            {
                "store_generation": authorization_store_record.get("generation", 0),
                "authorization_id": gate.artifact.content["authorization_id"],
                "authorization_store_sha256": authorization_store_record.get("record_sha256", ""),
            },
        )
        gate.artifact.content["authorization_store_record"] = authorization_store_record
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[gate.artifact],
            message="integration authorization issued",
        )


class IntegrationExecutorRunner(BaseRunner):
    name = "integration_executor"

    @property
    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            runner_name=self.name,
            supported_roles=["integrator"],
            supported_sandboxes=["workspace_write"],
            can_read_workspace=True,
            can_write_workspace=True,
        )

    def run(self, context: ContextPackage) -> StageResult:
        conflict = _artifact_by_schema(context, "integration_conflict_report")
        auth = _artifact_by_schema(context, "integration_execution_authorization")
        patch = _artifact_by_schema(context, "integration_approved_patch")
        if conflict is None or auth is None or patch is None:
            return _fail(
                context,
                "integration executor requires conflict report, authorization, and approved patch",
                {"missing": ["integration_conflict_report", "integration_execution_authorization", "integration_approved_patch"]},
            )
        authorization_id = str(
            auth.content.get("authorization_id") or auth.artifact_id
        )
        auth_state = str(auth.content.get("state") or "ready")
        if bool(auth.content.get("consumed")):
            return _fail(
                context,
                "integration authorization is not ready for one-shot execution",
                {
                    "authorization_artifact_ref": auth.artifact_id,
                    "state": auth.content.get("state", ""),
                    "consumed_at": auth.content.get("consumed_at", ""),
                    "consumed_by": auth.content.get("consumed_by", ""),
                },
            )
        try:
            current_authorization_store = _read_authorization_state(context, authorization_id)
            existing_side_effect_receipt = _read_side_effect_receipt(context, authorization_id)
        except ValueError:
            current_authorization_store = None
            existing_side_effect_receipt = None
        reserved_artifact_can_recover = bool(
            auth_state == "reserved"
            and current_authorization_store
            and current_authorization_store.get("state") == "reserved"
        )
        if auth_state not in {"ready"} and not reserved_artifact_can_recover:
            return _fail(
                context,
                "integration authorization is not ready for one-shot execution",
                {
                    "authorization_artifact_ref": auth.artifact_id,
                    "state": auth.content.get("state", ""),
                    "consumed_at": auth.content.get("consumed_at", ""),
                    "consumed_by": auth.content.get("consumed_by", ""),
                },
            )
        for artifact, schema, expected_sha in (
            (conflict, "integration_conflict_report", str(auth.content.get("conflict_report_sha256") or "")),
            (auth, "integration_execution_authorization", ""),
            (patch, "integration_approved_patch", str(auth.content.get("approved_patch_sha256") or "")),
        ):
            ok, details = _verify_artifact(
                context,
                artifact,
                schema=schema,
                expected_sha256=expected_sha,
            )
            if not ok:
                return _fail(context, f"{schema} artifact trust validation failed", details)
        output_file = str(patch.content.get("target_file") or conflict.content.get("target_file") or "").replace("\\", "/")
        baseline_workspace = Path(str(conflict.content.get("baseline_workspace") or ""))
        workspace_raw = str(auth.content.get("integration_workspace") or "")
        if not workspace_raw or not output_file or not baseline_workspace.exists():
            return _fail(
                context,
                "authorized integration workspace, output file, and baseline workspace are required",
                {
                    "integration_workspace": workspace_raw,
                    "output_file": output_file,
                    "baseline_workspace": str(baseline_workspace),
                },
            )
        try:
            _safe_relative_path(output_file)
        except ValueError as exc:
            return _fail(context, str(exc), {"output_file": output_file})
        if str(patch.content.get("target_file") or "").replace("\\", "/") != output_file:
            return _fail(context, "approved patch target does not match integration output file", patch.content)
        if not _matches_scope(
            patch.content,
            str(auth.content.get("scope_sha256") or ""),
            str(auth.content.get("baseline_sha") or ""),
        ):
            return _fail(context, "approved patch is stale for current authorization scope", patch.content)
        approved_scope = auth.content.get("execution_scope") or auth.content.get("approved_scope") or {}
        approved_files = approved_scope.get("target_files") if isinstance(approved_scope, dict) else []
        normalized_approved = {str(item).replace("\\", "/") for item in approved_files or []}
        if normalized_approved and output_file not in normalized_approved:
            return _fail(
                context,
                "integration output file is not authorized",
                {"output_file": output_file, "approved_target_files": sorted(normalized_approved)},
            )
        workspace = Path(workspace_raw).resolve()
        expected_workspace = _workspace_for(
            context,
            baseline_workspace=baseline_workspace,
            scope_sha256=str(auth.content.get("scope_sha256") or ""),
            kind="workspace",
        )
        if workspace != expected_workspace:
            return _fail(
                context,
                "integration workspace is not SDK-derived for this task and scope",
                {"workspace": str(workspace), "expected_workspace": str(expected_workspace)},
            )
        claim = _scheduler_claim(context)
        recovering_reserved_side_effect = bool(
            current_authorization_store
            and current_authorization_store.get("state") == "reserved"
            and existing_side_effect_receipt
        )
        taking_over_reserved_without_receipt = bool(
            current_authorization_store
            and current_authorization_store.get("state") == "reserved"
            and not existing_side_effect_receipt
        )
        if current_authorization_store and current_authorization_store.get("state") not in {"ready", "reserved"}:
            return _fail(
                context,
                "authorization store state blocks stale writer",
                {
                    "authorization_id": authorization_id,
                    "state": current_authorization_store.get("state"),
                    "generation": current_authorization_store.get("generation"),
                },
            )
        try:
            _test_wait_at_integration_boundary(context, "authorization_reservation")
            reservation_fence = _verify_scheduler_lease(context, "authorization_reservation")
            authorization_store_record = (
                _write_authorization_state(
                    context,
                    authorization_id=authorization_id,
                    state="reserved",
                    expected_state=(
                        "reserved"
                        if (recovering_reserved_side_effect or taking_over_reserved_without_receipt)
                        else ("ready" if current_authorization_store else None)
                    ),
                    expected_generation=(
                        int(current_authorization_store.get("generation") or 0)
                        if current_authorization_store
                        else None
                    ),
                    payload={
                        "scope_sha256": str(auth.content.get("scope_sha256") or ""),
                        "baseline_sha": str(auth.content.get("baseline_sha") or ""),
                        "approval_decision_ref": str(auth.content.get("approval_decision_ref") or ""),
                        "approval_decision_sha256": str(auth.content.get("approval_decision_sha256") or ""),
                        "revalidation_artifact_ref": str(auth.content.get("revalidation_artifact_ref") or ""),
                        "revalidation_artifact_sha256": str(auth.content.get("revalidation_artifact_sha256") or ""),
                        "approved_patch_artifact_ref": patch.artifact_id,
                        "approved_patch_sha256": str(auth.content.get("approved_patch_sha256") or ""),
                        "conflict_report_ref": conflict.artifact_id,
                        "conflict_report_sha256": str(auth.content.get("conflict_report_sha256") or ""),
                        "integration_workspace": str(workspace),
                        "worker_id": claim.get("worker_id", ""),
                        "lease_owner": claim.get("lease_owner", ""),
                        "lease_generation": claim.get("lease_generation", 0),
                        "queue_generation": claim.get("queue_generation", 0),
                        "reservation_fence": reservation_fence,
                        "takeover_without_receipt": taking_over_reserved_without_receipt,
                        "recovered_from_side_effect_receipt": recovering_reserved_side_effect,
                        "previous_worker_id": (
                            str(current_authorization_store.get("worker_id") or "")
                            if current_authorization_store
                            else ""
                        ),
                        "previous_lease_owner": (
                            str(current_authorization_store.get("lease_owner") or "")
                            if current_authorization_store
                            else ""
                        ),
                        "previous_lease_generation": (
                            int(current_authorization_store.get("lease_generation") or 0)
                            if current_authorization_store
                            else 0
                        ),
                        "stage_run_id": str(context.metadata.get("stage_run_id") or ""),
                        "attempt_id": str(context.metadata.get("attempt") or ""),
                        "one_shot": True,
                    },
                )
            )
        except Exception as exc:
            return _fail(
                context,
                "authorization reservation could not be persisted to authorization store",
                {"error": str(exc)},
            )
        _append_domain_event(
            context,
            "authorization_reserved",
            "one-shot isolated integration authorization reserved",
            {
                "store_generation": authorization_store_record.get("generation", 0),
                "authorization_id": authorization_id,
                "authorization_store_sha256": authorization_store_record.get("record_sha256", ""),
            },
        )
        reserved_auth = Artifact(
            task_id=auth.task_id,
            artifact_id=auth.artifact_id,
            stage_id=auth.stage_id,
            name=auth.name,
            kind=auth.kind,
            schema=auth.schema,
            content={
                **auth.content,
                "state": "reserved",
                "reserved_at": datetime.now(timezone.utc).isoformat(),
                "reserved_by": context.stage_id,
                "reserved_stage_run_id": str(context.metadata.get("stage_run_id") or ""),
                "reserved_attempt_id": str(context.metadata.get("attempt") or ""),
                "authorization_store_record": authorization_store_record,
            },
            metadata=dict(auth.metadata),
        )
        store = _artifact_store(context)
        if store is None:
            return _fail(context, "artifact store root is required for authorization reservation", {})
        try:
            _test_wait_at_integration_boundary(context, "authorization_artifact_write")
            _verify_scheduler_lease(context, "authorization_artifact_write")
            store.write_artifact(reserved_auth)
            _maybe_crash_integration_failpoint("after_reservation_before_workspace_create")
        except Exception as exc:
            return _fail(context, "authorization reservation could not be persisted", {"error": str(exc)})
        try:
            _test_wait_at_integration_boundary(context, "workspace_prepare")
            _verify_scheduler_lease(context, "workspace_prepare")
            if recovering_reserved_side_effect or (
                taking_over_reserved_without_receipt
                and (workspace / ".agent-workflow-integration-owner.json").exists()
            ):
                ownership = _verify_existing_owned_workspace(
                    workspace,
                    baseline_workspace=baseline_workspace,
                    context=context,
                    scope_sha256=str(auth.content.get("scope_sha256") or ""),
                )
            else:
                ownership = _prepare_owned_workspace(
                    workspace,
                    baseline_workspace=baseline_workspace,
                    context=context,
                    scope_sha256=str(auth.content.get("scope_sha256") or ""),
                )
            output_path = _safe_child(workspace, output_file)
            _maybe_crash_integration_failpoint("after_workspace_create_before_target_file_write")
        except ValueError as exc:
            return _fail(context, str(exc), {"workspace": str(workspace), "target_file": output_file})
        except Exception as exc:
            return _fail(context, "scheduler lease fence blocked workspace prepare", {"error": str(exc)})
        before = output_path.read_text(encoding="utf-8") if output_path.exists() else ""
        before_sha = _sha256_text(before)
        integrated = str(patch.content.get("after_content") or "")
        after_content_sha = _sha256_text(integrated)
        target_already_written_without_receipt = bool(
            taking_over_reserved_without_receipt and before_sha == after_content_sha
        )
        if (
            not recovering_reserved_side_effect
            and not target_already_written_without_receipt
            and before_sha != str(patch.content.get("before_content_sha256") or "")
        ):
            return _fail(
                context,
                "integration workspace target does not match approved patch baseline",
                {
                    "target_file": output_file,
                    "workspace_before_sha256": before_sha,
                    "patch_before_sha256": patch.content.get("before_content_sha256", ""),
                    "patch_after_sha256": after_content_sha,
                    "takeover_without_receipt": taking_over_reserved_without_receipt,
                },
            )
        if recovering_reserved_side_effect:
            side_effect_receipt = existing_side_effect_receipt or {}
            current_workspace_sha = _workspace_sha256(workspace)
            if (
                side_effect_receipt.get("target_file") != output_file
                or side_effect_receipt.get("after_sha256") != after_content_sha
                or before_sha != after_content_sha
                or str(side_effect_receipt.get("workspace_sha256") or "") != current_workspace_sha
            ):
                return _fail(
                    context,
                    "side-effect receipt does not match approved patch or workspace",
                    {
                        "receipt": side_effect_receipt,
                        "target_file": output_file,
                        "after_content_sha256": after_content_sha,
                        "target_sha256": before_sha,
                        "workspace_sha256": current_workspace_sha,
                    },
                )
            after_workspace_sha = current_workspace_sha
        else:
            if target_already_written_without_receipt:
                _append_domain_event(
                    context,
                    "integration_file_recovered",
                    "approved integration target file already written before receipt",
                    {"target_file": output_file, "target_sha256": after_content_sha},
                )
            else:
                try:
                    _test_wait_at_integration_boundary(context, "integration_file_write")
                    _verify_scheduler_lease(context, "integration_file_write")
                except Exception as exc:
                    return _fail(context, "scheduler lease fence blocked integration file write", {"error": str(exc)})
                _append_domain_event(
                    context,
                    "integration_started",
                    "isolated integration started",
                    {"target_file": output_file, "workspace": str(workspace)},
                )
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(integrated, encoding="utf-8")
                _append_domain_event(
                    context,
                    "integration_file_written",
                    "approved integration target file written",
                    {"target_file": output_file, "target_sha256": after_content_sha},
                )
                _maybe_crash_integration_failpoint("after_target_file_write_before_side_effect_receipt")
            after_workspace_sha = _workspace_sha256(workspace)
            try:
                _test_wait_at_integration_boundary(context, "side_effect_receipt_write")
                _verify_scheduler_lease(context, "side_effect_receipt_write")
                side_effect_receipt = _write_side_effect_receipt(
                    context,
                    authorization_id=authorization_id,
                    target_file=output_file,
                    before_sha256=before_sha,
                    after_sha256=after_content_sha,
                    workspace_sha256=after_workspace_sha,
                )
                _maybe_crash_integration_failpoint("after_side_effect_receipt_before_execution_artifact")
            except Exception as exc:
                return _fail(
                    context,
                    "side-effect receipt could not be persisted",
                    {"error": str(exc)},
                )
            _append_domain_event(
                context,
                "integration_completed",
                "isolated integration side-effect receipt committed",
                {
                    "target_file": output_file,
                    "receipt_sha256": side_effect_receipt.get("receipt_sha256", ""),
                    "workspace_sha256": after_workspace_sha,
                },
            )
        if recovering_reserved_side_effect:
            _append_domain_event(
                context,
                "integration_file_recovered",
                "approved integration target file recovered from receipt",
                {
                    "target_file": output_file,
                    "receipt_sha256": side_effect_receipt.get("receipt_sha256", ""),
                    "workspace_sha256": after_workspace_sha,
                },
            )
        diff = [
            f"--- a/{output_file}",
            f"+++ b/{output_file}",
            "@@",
            before,
            integrated,
        ]
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-integration_execution_result",
            stage_id=context.stage_id,
            name="integration_execution_result",
            kind="integration_execution_result",
            schema="integration_execution_result",
            content={
                "task_id": context.task_id,
                "status": "completed",
                "authorization_artifact_ref": auth.artifact_id,
                "approved_patch_artifact_ref": patch.artifact_id,
                "conflict_report_ref": conflict.artifact_id,
                "baseline_workspace": str(baseline_workspace),
                "integration_workspace": str(workspace),
                "integration_workspace_owner_marker": ownership["owner_marker"],
                "integration_workspace_ownership_receipt": ownership["ownership_receipt"],
                "integration_workspace_sha256_before": ownership["workspace_sha256"],
                "integration_workspace_sha256_after": after_workspace_sha,
                "target_file": output_file,
                "baseline_derived": _same_files_except(workspace, baseline_workspace, output_file),
                "workspace_write_performed": True,
                "original_workspace_modified": False,
                "unified_diff": "\n".join(diff),
                "approved_patch_sha256": _sha256_text(str(patch.content.get("unified_diff") or "")),
                "approved_patch_content_sha256": _sha256_content(patch.content),
                "after_content_sha256": after_content_sha,
                "applied_patch_target_files": [output_file],
                "authorization_consumed": False,
                "side_effect_receipt_ref": side_effect_receipt["path"],
                "side_effect_receipt": side_effect_receipt,
                "recovered_from_side_effect_receipt": recovering_reserved_side_effect,
                "takeover_without_receipt": taking_over_reserved_without_receipt,
                "target_already_written_without_receipt": target_already_written_without_receipt,
            },
            )
        reserved_auth.content["integration_workspace_sha256"] = after_workspace_sha
        try:
            _test_wait_at_integration_boundary(context, "execution_artifact_return")
            _verify_scheduler_lease(context, "execution_artifact_return")
            _maybe_crash_integration_failpoint("after_execution_artifact_before_post_validation")
        except Exception as exc:
            return _fail(context, "scheduler lease fence blocked execution artifact", {"error": str(exc)})
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[reserved_auth, artifact],
            message="isolated integration completed",
        )


class IntegrationPostValidationRunner(BaseRunner):
    name = "integration_post_validate"

    @property
    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            runner_name=self.name,
            supported_roles=["validator"],
            supported_sandboxes=["read_only"],
            can_read_workspace=True,
        )

    def run(self, context: ContextPackage) -> StageResult:
        execution = _artifact_by_schema(context, "integration_execution_result")
        auth = _artifact_by_schema(context, "integration_execution_authorization")
        if execution is None:
            return _fail(context, "post validation requires integration execution result", {})
        if auth is None:
            return _fail(context, "post validation requires reserved authorization", {})
        for artifact, schema, expected_sha in (
            (execution, "integration_execution_result", ""),
            (auth, "integration_execution_authorization", ""),
        ):
            ok, details = _verify_artifact(context, artifact, schema=schema, expected_sha256=expected_sha)
            if not ok:
                return _fail(context, f"{schema} artifact trust validation failed", details)
        workspace = Path(str(execution.content.get("integration_workspace") or ""))
        target_file = str(execution.content.get("target_file") or "")
        if str(auth.content.get("state") or "") != "reserved":
            return _fail(context, "post validation requires reserved authorization", auth.content)
        if auth.artifact_id != str(execution.content.get("authorization_artifact_ref") or ""):
            return _fail(context, "post validation authorization does not match execution result", execution.content)
        if str(auth.content.get("approved_patch_sha256") or "") != str(execution.content.get("approved_patch_content_sha256") or auth.content.get("approved_patch_sha256") or ""):
            return _fail(context, "post validation approved patch binding mismatch", execution.content)
        try:
            target = _safe_child(workspace, target_file)
        except ValueError as exc:
            return _fail(context, str(exc), {"target_file": target_file})
        expected_sha = str(execution.content.get("after_content_sha256") or "")
        actual_sha_before_run = _sha256_text(target.read_text(encoding="utf-8")) if target.exists() else ""
        workspace_sha_before_run = _workspace_sha256(workspace)
        metadata = _stage_metadata(context)
        argv = list(metadata.get("argv") or metadata.get("command") or [])
        if not argv:
            argv = [
                sys.executable,
                "-c",
                (
                    "from pathlib import Path\n"
                    "import hashlib\n"
                    "import sys\n"
                    f"p = Path({target_file!r})\n"
                    f"expected = {expected_sha!r}\n"
                    "actual = hashlib.sha256(p.read_text(encoding='utf-8').encode('utf-8')).hexdigest() if p.exists() else ''\n"
                    "print('post validation target sha', actual)\n"
                    "sys.exit(0 if actual == expected else 7)\n"
                ),
            ]
        expected_stdout = str(metadata.get("expected_stdout") or "post validation target sha")
        timeout_seconds = int(metadata.get("timeout_seconds") or 60)
        _append_domain_event(
            context,
            "post_integration_validation_started",
            "post integration validation started",
            {"target_file": target_file},
        )
        run = _run_validation_subprocess(
            argv,
            cwd=workspace,
            expected_stdout=expected_stdout,
            timeout_seconds=timeout_seconds,
        )
        actual_sha_after_run = _sha256_text(target.read_text(encoding="utf-8")) if target.exists() else ""
        workspace_sha_after_run = _workspace_sha256(workspace)
        passed = bool(
            target.exists()
            and expected_sha
            and actual_sha_before_run == expected_sha
            and actual_sha_after_run == expected_sha
            and workspace_sha_after_run == workspace_sha_before_run
            and run["status"] == "passed"
        )
        final_state = "consumed" if passed else "failed_requires_reapproval"
        _append_domain_event(
            context,
            "post_integration_validation_passed" if passed else "post_integration_validation_failed",
            "post integration validation completed",
            {"status": "passed" if passed else "failed"},
        )
        authorization_store_record = None
        try:
            _test_wait_at_integration_boundary(context, "authorization_terminal_transition")
            terminal_fence = _verify_scheduler_lease(context, "authorization_terminal_transition")
            current_store = _read_authorization_state(
                context,
                str(auth.content.get("authorization_id") or auth.artifact_id),
            )
            authorization_store_record = _write_authorization_state(
                context,
                authorization_id=str(auth.content.get("authorization_id") or auth.artifact_id),
                state=final_state,
                expected_state="reserved",
                expected_generation=(
                    int(current_store.get("generation") or 0)
                    if current_store
                    else None
                ),
                payload={
                    "integration_execution_ref": execution.artifact_id,
                    "post_validation_status": "passed" if passed else "failed",
                    "expected_after_content_sha256": expected_sha,
                    "actual_after_content_sha256_before_run": actual_sha_before_run,
                    "actual_after_content_sha256_after_run": actual_sha_after_run,
                    "workspace_sha256_before_run": workspace_sha_before_run,
                    "workspace_sha256_after_run": workspace_sha_after_run,
                    "approval_decision_ref": str(auth.content.get("approval_decision_ref") or ""),
                    "approval_decision_sha256": str(auth.content.get("approval_decision_sha256") or ""),
                    "revalidation_artifact_ref": str(auth.content.get("revalidation_artifact_ref") or ""),
                    "revalidation_artifact_sha256": str(auth.content.get("revalidation_artifact_sha256") or ""),
                    "approved_patch_artifact_ref": str(auth.content.get("approved_patch_artifact_ref") or ""),
                    "approved_patch_sha256": str(auth.content.get("approved_patch_sha256") or ""),
                    "conflict_report_ref": str(auth.content.get("conflict_report_ref") or ""),
                    "conflict_report_sha256": str(auth.content.get("conflict_report_sha256") or ""),
                    "integration_workspace": str(execution.content.get("integration_workspace") or ""),
                    "worker_id": _scheduler_claim(context).get("worker_id", ""),
                    "lease_owner": _scheduler_claim(context).get("lease_owner", ""),
                    "lease_generation": _scheduler_claim(context).get("lease_generation", 0),
                    "queue_generation": _scheduler_claim(context).get("queue_generation", 0),
                    "terminal_fence": terminal_fence,
                },
            )
        except Exception as exc:
            return _fail(
                context,
                "authorization final state could not be persisted",
                {"error": str(exc)},
            )
        _append_domain_event(
            context,
            "authorization_consumed" if passed else "authorization_failed",
            "one-shot authorization consumed" if passed else "one-shot authorization failed after post validation",
            {
                "store_generation": authorization_store_record.get("generation", 0),
                "authorization_id": str(auth.content.get("authorization_id") or auth.artifact_id),
                "authorization_store_sha256": authorization_store_record.get("record_sha256", ""),
                "post_validation_status": "passed" if passed else "failed",
            },
        )
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-post_integration_validation_result",
            stage_id=context.stage_id,
            name="post_integration_validation_result",
            kind="post_integration_validation_result",
            schema="post_integration_validation_result",
            content={
                "task_id": context.task_id,
                "status": "passed" if passed else "failed",
                "integration_execution_ref": execution.artifact_id,
                "target_file": target_file,
                "expected_after_content_sha256": expected_sha,
                "actual_after_content_sha256_before_run": actual_sha_before_run,
                "actual_after_content_sha256_after_run": actual_sha_after_run,
                "argv": argv,
                "cwd": run["cwd"],
                "pid": run["pid"],
                "started_at": run["started_at"],
                "ended_at": run["ended_at"],
                "duration_seconds": run["duration_seconds"],
                "exit_code": run["exit_code"],
                "expected_stdout": expected_stdout,
                "expected_stdout_matched": run["expected_stdout_matched"],
                "stdout_excerpt": run["stdout_excerpt"],
                "stderr_excerpt": run["stderr_excerpt"],
                "authorization_final_state": final_state,
                "workspace_sha256_before_run": workspace_sha_before_run,
                "workspace_sha256_after_run": workspace_sha_after_run,
                "authorization_store_record": authorization_store_record,
                "workspace_write_performed": False,
            },
        )
        final_auth = None
        if auth is not None:
            final_auth = Artifact(
                task_id=auth.task_id,
                artifact_id=auth.artifact_id,
                stage_id=auth.stage_id,
                name=auth.name,
                kind=auth.kind,
                schema=auth.schema,
                content={
                    **auth.content,
                    "state": final_state,
                    "consumed": bool(passed),
                    "consumed_at": datetime.now(timezone.utc).isoformat() if passed else "",
                    "consumed_by": context.stage_id if passed else "",
                    "failed_at": "" if passed else datetime.now(timezone.utc).isoformat(),
                    "failed_by": "" if passed else context.stage_id,
                    "post_validation_ref": artifact.artifact_id,
                    "authorization_store_record": authorization_store_record,
                },
                metadata=dict(auth.metadata),
            )
        if not passed:
            failed = _fail(context, "post integration validation failed", artifact.content)
            failed.artifacts = [item for item in (final_auth, artifact) if item is not None]
            return failed
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[item for item in (final_auth, artifact) if item is not None],
            message="post integration validation passed",
        )


def _same_files_except(workspace: Path, baseline: Path, changed_relative: str) -> bool:
    changed = Path(changed_relative)
    for path in baseline.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(baseline)
        if relative == changed:
            continue
        candidate = workspace / relative
        if not candidate.exists() or not filecmp.cmp(path, candidate, shallow=False):
            return False
    return True


def register_integration_pipeline_runners(registry: RunnerRegistry) -> RunnerRegistry:
    registry.register(IntegrationApprovalValidationRunner.name, IntegrationApprovalValidationRunner())
    registry.register(IntegrationRevalidationCheckRunner.name, IntegrationRevalidationCheckRunner())
    registry.register(IntegrationAuthorizationIssueRunner.name, IntegrationAuthorizationIssueRunner())
    registry.register(IntegrationExecutorRunner.name, IntegrationExecutorRunner())
    registry.register(IntegrationPostValidationRunner.name, IntegrationPostValidationRunner())
    return registry
