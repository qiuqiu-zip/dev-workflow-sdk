from __future__ import annotations

import hashlib
import os
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_workflow_sdk.core.enums import FailureType, StageResultStatus
from agent_workflow_sdk.core.models import (
    Artifact,
    ContextPackage,
    RunnerCapabilities,
    RunnerError,
    RunEvent,
    StageResult,
)
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.registry import RunnerRegistry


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


class IntegrationConflictRunner(BaseRunner):
    name = "integration_conflict_check"

    @property
    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            runner_name=self.name,
            supported_roles=["integrator"],
            supported_sandboxes=["read_only", "local_validation"],
            can_read_workspace=True,
            can_write_workspace=False,
            can_use_browser=False,
            can_call_external_api=False,
            supports_streaming=False,
            supports_resume=False,
        )

    def run(self, context: ContextPackage) -> StageResult:
        stage = context.metadata.get("stage", {})
        stage_metadata = stage.get("metadata", {}) if isinstance(stage, dict) else {}
        task_metadata = context.metadata.get("task", {})
        left = _dict(stage_metadata.get("left_task"))
        right = _dict(stage_metadata.get("right_task"))
        declared_baseline_sha = str(stage_metadata.get("baseline_sha") or "")
        baseline_workspace = Path(str(stage_metadata.get("baseline_workspace") or ""))
        actual_baseline_sha = (
            _workspace_sha256(baseline_workspace) if baseline_workspace.exists() else ""
        )
        baseline_sha = actual_baseline_sha or declared_baseline_sha
        baseline_mismatch = bool(
            declared_baseline_sha
            and actual_baseline_sha
            and declared_baseline_sha != actual_baseline_sha
        )
        if baseline_workspace.exists():
            if left.get("workspace"):
                left["changed_files"] = _changed_files_against_baseline(
                    baseline_workspace,
                    Path(str(left["workspace"])),
                )
                left["actual_patch_sha256"] = _patch_sha256_against_baseline(
                    baseline_workspace,
                    Path(str(left["workspace"])),
                    left["changed_files"],
                )
            if right.get("workspace"):
                right["changed_files"] = _changed_files_against_baseline(
                    baseline_workspace,
                    Path(str(right["workspace"])),
                )
                right["actual_patch_sha256"] = _patch_sha256_against_baseline(
                    baseline_workspace,
                    Path(str(right["workspace"])),
                    right["changed_files"],
                )
        target_file = str(stage_metadata.get("target_file") or "")
        baseline_changed = bool(stage_metadata.get("baseline_changed", False))
        approval_artifact = _load_json_artifact(stage_metadata.get("approval_artifact"))
        authorization_artifact = _load_json_artifact(
            stage_metadata.get("authorization_artifact")
        )

        left_files = _string_set(left.get("changed_files"))
        right_files = _string_set(right.get("changed_files"))
        overlapping_files = sorted(left_files & right_files)
        if target_file and target_file in left_files and target_file in right_files:
            overlapping_files = sorted(set(overlapping_files) | {target_file})

        left_declared_patch = str(left.get("patch_sha256") or "")
        right_declared_patch = str(right.get("patch_sha256") or "")
        left_actual_patch = str(left.get("actual_patch_sha256") or "")
        right_actual_patch = str(right.get("actual_patch_sha256") or "")
        patch_mismatch = any(
            declared
            and actual
            and declared != actual
            for declared, actual in (
                (left_declared_patch, left_actual_patch),
                (right_declared_patch, right_actual_patch),
            )
        )
        left_baseline_mismatch = bool(
            left.get("baseline_sha")
            and baseline_sha
            and str(left.get("baseline_sha")) != baseline_sha
        )
        right_baseline_mismatch = bool(
            right.get("baseline_sha")
            and baseline_sha
            and str(right.get("baseline_sha")) != baseline_sha
        )
        same_baseline = (
            bool(baseline_sha)
            and not baseline_mismatch
            and not left_baseline_mismatch
            and not right_baseline_mismatch
        )
        conflict_detected = same_baseline and bool(overlapping_files)
        current_scope_hash = _scope_hash(
            baseline_sha=baseline_sha,
            overlapping_files=overlapping_files,
            left_patch_sha256=left_actual_patch or left_declared_patch,
            right_patch_sha256=right_actual_patch or right_declared_patch,
        )
        approval_scope_hash = str(
            stage_metadata.get("approval_scope_hash")
            or approval_artifact.get("scope_sha256")
            or ""
        )
        authorization_scope_hash = str(
            stage_metadata.get("authorization_scope_hash")
            or authorization_artifact.get("scope_sha256")
            or approval_scope_hash
        )
        approval_baseline_hash = str(approval_artifact.get("baseline_sha") or "")
        authorization_baseline_hash = str(authorization_artifact.get("baseline_sha") or "")
        revalidation_required = (
            conflict_detected
            or baseline_changed
            or baseline_mismatch
            or patch_mismatch
            or left_baseline_mismatch
            or right_baseline_mismatch
        )
        old_approval_valid = (
            bool(approval_scope_hash)
            and approval_scope_hash == current_scope_hash
            and (not approval_baseline_hash or approval_baseline_hash == baseline_sha)
            and not revalidation_required
        )
        old_authorization_valid = (
            bool(authorization_scope_hash)
            and authorization_scope_hash == current_scope_hash
            and (
                not authorization_baseline_hash
                or authorization_baseline_hash == baseline_sha
            )
            and not revalidation_required
        )
        new_approval_required = revalidation_required or not old_approval_valid
        new_authorization_required = revalidation_required or not old_authorization_valid
        new_approval_artifact = _load_json_artifact(stage_metadata.get("new_approval_artifact"))
        new_authorization_artifact = _load_json_artifact(
            stage_metadata.get("new_authorization_artifact")
        )
        revalidation_artifact = _load_json_artifact(stage_metadata.get("revalidation_artifact"))
        new_approval_valid = _approval_matches_scope(
            new_approval_artifact,
            current_scope_hash=current_scope_hash,
            baseline_sha=baseline_sha,
        )
        new_authorization_valid = _approval_matches_scope(
            new_authorization_artifact,
            current_scope_hash=current_scope_hash,
            baseline_sha=baseline_sha,
        )
        revalidation_valid = _revalidation_passed(
            revalidation_artifact,
            current_scope_hash=current_scope_hash,
            baseline_sha=baseline_sha,
        )
        revalidation_pending = revalidation_required and not revalidation_valid
        scheduler_root = Path(
            str(
                context.metadata.get("artifact_store_root")
                or context.metadata.get("run_root")
                or "."
            )
        ).resolve()
        approval_store_dir_raw = str(stage_metadata.get("approval_store_dir") or "")
        approval_store_dir = (
            Path(approval_store_dir_raw)
            if approval_store_dir_raw
            else scheduler_root / "_scheduler" / "bindings"
        )
        binding_store_configured = True
        gate_ready = (
            not conflict_detected
            and not revalidation_required
            and old_approval_valid
            and old_authorization_valid
            and binding_store_configured
        ) or (
            bool(stage_metadata.get("allow_integration_after_new_approval"))
            and new_approval_valid
            and new_authorization_valid
            and (not revalidation_required or revalidation_valid)
            and not baseline_mismatch
            and not patch_mismatch
            and not left_baseline_mismatch
            and not right_baseline_mismatch
        )
        integration_execution = {
            "performed": False,
            "reason": "conflict_runner_is_read_only",
            "workspace_write_performed": False,
            "original_workspace_modified": False,
        }
        can_integrate = False
        must_wait_for_new_approval = (
            not gate_ready
            and (
                conflict_detected
                or revalidation_pending
                or new_approval_required
                or new_authorization_required
            )
        )
        approval_pending = bool(new_approval_required and not new_approval_valid)
        authorization_pending = bool(
            new_authorization_required and not new_authorization_valid
        )
        if gate_ready:
            new_approval_required = False
            new_authorization_required = False
            approval_pending = False
            authorization_pending = False
        invalidation_store = _persist_invalidation_records(
            approval_store_dir,
            task_id=context.task_id,
            approval_artifact=approval_artifact,
            authorization_artifact=authorization_artifact,
            current_scope_hash=current_scope_hash,
            baseline_sha=baseline_sha,
            reason="integration_conflict" if conflict_detected else "scope_revalidation",
            conflict_report_ref=f"{context.stage_id}-integration_conflict_report",
            should_invalidate=(
                conflict_detected
                or revalidation_required
                or not old_approval_valid
                or not old_authorization_valid
            ),
        )
        if conflict_detected:
            _append_domain_event(
                context,
                "integration_conflict_detected",
                "serial integration conflict detected",
                {
                    "overlapping_files": overlapping_files,
                    "current_scope_hash": current_scope_hash,
                },
            )
        approval_record = invalidation_store.get("approval_record")
        if isinstance(approval_record, dict):
            _append_domain_event(
                context,
                "approval_invalidated",
                "previous approval is no longer valid",
                {
                    "binding_id": approval_record.get("binding_id", ""),
                    "store_generation": approval_record.get("generation", 0),
                    "record_sha256": approval_record.get("record_sha256", ""),
                },
            )
        authorization_record = invalidation_store.get("authorization_record")
        if isinstance(authorization_record, dict):
            _append_domain_event(
                context,
                "authorization_invalidated",
                "previous authorization is no longer valid",
                {
                    "binding_id": authorization_record.get("binding_id", ""),
                    "store_generation": authorization_record.get("generation", 0),
                    "record_sha256": authorization_record.get("record_sha256", ""),
                },
            )
        execution_gate = {
            "task_id": context.task_id,
            "gate_status": (
                "READY_FOR_ISOLATED_INTEGRATION"
                if gate_ready
                else "BLOCKED_NEW_APPROVAL_REQUIRED"
            ),
            "execution_allowed": gate_ready,
            "integration_performed": bool(can_integrate),
            "integration_execution": integration_execution,
            "old_approval_probe": _probe_old_binding(
                approval_artifact,
                invalidation_store.get("approval_record", {}),
                binding_type="approval",
                store_configured=binding_store_configured,
            ),
            "old_authorization_probe": _probe_old_binding(
                authorization_artifact,
                invalidation_store.get("authorization_record", {}),
                binding_type="authorization",
                store_configured=binding_store_configured,
            ),
            "new_approval_valid": new_approval_valid,
            "new_authorization_valid": new_authorization_valid,
            "new_approval_required": new_approval_required,
            "new_authorization_required": new_authorization_required,
            "revalidation_valid": revalidation_valid,
            "revalidation_pending": revalidation_pending,
            "approval_pending": approval_pending,
            "authorization_pending": authorization_pending,
            "approved_scope_hash": current_scope_hash if can_integrate else "",
            "workspace_write_performed": bool(integration_execution.get("performed")),
        }

        content: dict[str, Any] = {
            "task_id": context.task_id,
            "schema": "integration_conflict_report",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "integration_mode": "serial",
            "project_key": str(stage_metadata.get("project_key") or ""),
            "baseline_sha": baseline_sha,
            "declared_baseline_sha": declared_baseline_sha,
            "actual_baseline_sha": actual_baseline_sha,
            "baseline_mismatch": baseline_mismatch,
            "baseline_changed": baseline_changed,
            "baseline_workspace": str(baseline_workspace) if baseline_workspace.exists() else "",
            "left_task": left,
            "right_task": right,
            "target_file": target_file,
            "overlapping_files": overlapping_files,
            "actual_overlapping_file_count": len(overlapping_files),
            "common_baseline_verified": same_baseline,
            "conflict_detected": conflict_detected,
            "integration_performed": bool(can_integrate),
            "integration_allowed": gate_ready,
            "revalidation_required": revalidation_pending,
            "revalidation_was_required": revalidation_required,
            "revalidation_valid": revalidation_valid,
            "revalidation_artifact": revalidation_artifact,
            "baseline_tamper_detected": baseline_mismatch
            or left_baseline_mismatch
            or right_baseline_mismatch,
            "patch_tamper_detected": patch_mismatch,
            "old_approval_valid": old_approval_valid,
            "old_authorization_valid": old_authorization_valid,
            "new_approval_required": new_approval_required,
            "new_authorization_required": new_authorization_required,
            "new_approval_was_required": (
                revalidation_required or not old_approval_valid
            ),
            "new_authorization_was_required": (
                revalidation_required or not old_authorization_valid
            ),
            "new_approval_valid": new_approval_valid,
            "new_authorization_valid": new_authorization_valid,
            "approval_pending": approval_pending,
            "authorization_pending": authorization_pending,
            "approval_artifact": approval_artifact,
            "authorization_artifact": authorization_artifact,
            "new_approval_artifact": new_approval_artifact,
            "new_authorization_artifact": new_authorization_artifact,
            "approval_scope_hash": approval_scope_hash,
            "current_scope_hash": current_scope_hash,
            "authorization_scope_hash": authorization_scope_hash,
            "invalidation_store": invalidation_store,
            "execution_gate": execution_gate,
            "integration_execution": integration_execution,
            "workspace_write_performed": bool(integration_execution.get("performed")),
            "original_workspace_modified": False,
        }
        content["report_sha256"] = hashlib.sha256(
            repr(sorted(content.items())).encode("utf-8")
        ).hexdigest()

        report_artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-integration_conflict_report",
            stage_id=context.stage_id,
            name="integration_conflict_report",
            kind="integration_conflict_report",
            schema="integration_conflict_report",
            content=content,
        )
        revalidation_artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-revalidation_request",
            stage_id=context.stage_id,
            name="revalidation_request",
            kind="revalidation_request",
            schema="revalidation_request",
            content={
                "task_id": context.task_id,
                "required": revalidation_required,
                "pending": revalidation_pending,
                "passed": revalidation_valid,
                "reason": "integration_conflict" if conflict_detected else "baseline_changed",
                "baseline_sha": baseline_sha,
                "overlapping_files": overlapping_files,
                "integration_conflict_report_ref": report_artifact.artifact_id,
                "workspace_write_performed": bool(integration_execution.get("performed")),
                "baseline_mismatch": baseline_mismatch,
                "patch_mismatch": patch_mismatch,
            },
        )
        invalidation_artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-approval_invalidation_report",
            stage_id=context.stage_id,
            name="approval_invalidation_report",
            kind="approval_invalidation_report",
            schema="approval_invalidation_report",
            content={
                "task_id": context.task_id,
                "old_approval_valid": old_approval_valid,
                "old_authorization_valid": old_authorization_valid,
                "new_approval_required": new_approval_required,
                "new_authorization_required": new_authorization_required,
                "new_approval_was_required": content["new_approval_was_required"],
                "new_authorization_was_required": content[
                    "new_authorization_was_required"
                ],
                "approval_scope_hash": approval_scope_hash,
                "authorization_scope_hash": authorization_scope_hash,
                "current_scope_hash": current_scope_hash,
                "integration_conflict_report_ref": report_artifact.artifact_id,
                "invalidation_store": invalidation_store,
                "workspace_write_performed": bool(integration_execution.get("performed")),
            },
        )
        gate_artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-integration_execution_gate_report",
            stage_id=context.stage_id,
            name="integration_execution_gate_report",
            kind="integration_execution_gate_report",
            schema="integration_execution_gate_report",
            content=execution_gate,
        )
        artifacts = [
            report_artifact,
            revalidation_artifact,
            invalidation_artifact,
            gate_artifact,
        ]
        if must_wait_for_new_approval:
            return StageResult(
                task_id=context.task_id,
                stage_id=context.stage_id,
                status=StageResultStatus.NEEDS_HUMAN,
                artifacts=artifacts,
                message="integration blocked until new approval and authorization",
                failure_type=FailureType.NEEDS_HUMAN,
                runner_error=RunnerError(
                    failure_type=FailureType.NEEDS_HUMAN,
                    message="new approval and authorization required before integration",
                    runner_name=self.name,
                    stage_id=context.stage_id,
                    retryable=True,
                    details={
                        "resume_point": "waiting_approval",
                        "current_scope_hash": current_scope_hash,
                    },
                ),
                metadata={
                    "resume_point": "waiting_approval",
                    "new_approval_required": new_approval_required,
                    "new_authorization_required": new_authorization_required,
                    "revalidation_pending": revalidation_pending,
                },
            )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=artifacts,
            message="integration conflict check completed",
        )


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _string_set(value: Any) -> set[str]:
    if isinstance(value, list):
        return {str(item) for item in value if str(item)}
    if isinstance(value, str) and value:
        return {value}
    return set()


def _load_json_artifact(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    path = Path(str(value))
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("content"), dict):
        return dict(data["content"])
    return dict(data) if isinstance(data, dict) else {}


def _changed_files_against_baseline(
    baseline_workspace: Path,
    task_workspace: Path,
) -> list[str]:
    if not task_workspace.exists():
        return []
    changed: list[str] = []
    for path in sorted(task_workspace.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(task_workspace).as_posix()
        baseline_path = baseline_workspace / relative
        if not baseline_path.exists() or _file_sha256(path) != _file_sha256(
            baseline_path
        ):
            changed.append(relative)
    return changed


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _workspace_sha256(workspace: Path) -> str:
    entries: list[dict[str, str]] = []
    if not workspace.exists():
        return ""
    for path in sorted(workspace.rglob("*")):
        if path.is_file():
            relative = path.relative_to(workspace).as_posix()
            entries.append({"path": relative, "sha256": _file_sha256(path)})
    return hashlib.sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _patch_sha256_against_baseline(
    baseline_workspace: Path,
    task_workspace: Path,
    changed_files: list[str],
) -> str:
    patch_entries: list[dict[str, Any]] = []
    for relative in sorted(changed_files):
        before_path = baseline_workspace / relative
        after_path = task_workspace / relative
        patch_entries.append(
            {
                "path": relative,
                "before_sha256": _file_sha256(before_path) if before_path.exists() else "",
                "after_sha256": _file_sha256(after_path) if after_path.exists() else "",
            }
        )
    return hashlib.sha256(
        json.dumps(patch_entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _scope_hash(
    *,
    baseline_sha: str,
    overlapping_files: list[str],
    left_patch_sha256: str,
    right_patch_sha256: str,
) -> str:
    payload = {
        "baseline_sha": baseline_sha,
        "overlapping_files": overlapping_files,
        "left_patch_sha256": left_patch_sha256,
        "right_patch_sha256": right_patch_sha256,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _approval_matches_scope(
    artifact: dict[str, Any],
    *,
    current_scope_hash: str,
    baseline_sha: str,
) -> bool:
    return (
        bool(artifact)
        and str(artifact.get("scope_sha256") or "") == current_scope_hash
        and str(artifact.get("baseline_sha") or "") == baseline_sha
        and str(artifact.get("status") or "approved").lower()
        in {"approved", "authorized", "ready"}
    )


def _revalidation_passed(
    artifact: dict[str, Any],
    *,
    current_scope_hash: str,
    baseline_sha: str,
) -> bool:
    if not artifact:
        return False
    status = str(
        artifact.get("status")
        or artifact.get("result")
        or artifact.get("validation_status")
        or ""
    ).lower()
    return (
        status in {"passed", "pass", "success", "ok"}
        and str(artifact.get("scope_sha256") or "") == current_scope_hash
        and str(artifact.get("baseline_sha") or "") == baseline_sha
    )


def _persist_invalidation_records(
    store_dir: Path | None,
    *,
    task_id: str,
    approval_artifact: dict[str, Any],
    authorization_artifact: dict[str, Any],
    current_scope_hash: str,
    baseline_sha: str,
    reason: str,
    conflict_report_ref: str,
    should_invalidate: bool,
) -> dict[str, Any]:
    if store_dir is None:
        return {"written": False, "reason": "approval_store_dir_not_configured"}
    store_dir.mkdir(parents=True, exist_ok=True)
    records: dict[str, Any] = {"written": False, "store_dir": str(store_dir)}
    if should_invalidate:
        approval_id = str(approval_artifact.get("approval_id") or "")
        authorization_id = str(authorization_artifact.get("authorization_id") or "")
        if approval_id:
            records["approval_record"] = _write_supersession_record(
                store_dir / "approvals",
                approval_id,
                task_id=task_id,
                state="invalidated",
                reason=reason,
                current_scope_hash=current_scope_hash,
                baseline_sha=baseline_sha,
                conflict_report_ref=conflict_report_ref,
            )
        if authorization_id:
            records["authorization_record"] = _write_supersession_record(
                store_dir / "authorizations",
                authorization_id,
                task_id=task_id,
                state="revoked",
                reason=reason,
                current_scope_hash=current_scope_hash,
                baseline_sha=baseline_sha,
                conflict_report_ref=conflict_report_ref,
            )
        records["written"] = bool(
            records.get("approval_record") or records.get("authorization_record")
        )
    return records


def _append_domain_event(
    context: ContextPackage,
    event_type: str,
    message: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    root = str(context.metadata.get("artifact_store_root") or "").strip()
    if not root:
        return
    task = context.metadata.get("task")
    claim = task.get("scheduler_claim") if isinstance(task, dict) else {}
    claim = claim if isinstance(claim, dict) else {}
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
        f"{event_metadata.get('record_sha256', '')}"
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


def _write_supersession_record(
    directory: Path,
    binding_id: str,
    *,
    task_id: str,
    state: str,
    reason: str,
    current_scope_hash: str,
    baseline_sha: str,
    conflict_report_ref: str,
) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{binding_id}.json"
    lock_path = path.with_suffix(path.suffix + ".lock")
    with _FileLock(lock_path):
        generation = 1
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                if (
                    existing.get("binding_id") == binding_id
                    and existing.get("task_id") == task_id
                    and existing.get("current_scope_hash") == current_scope_hash
                    and existing.get("baseline_sha") == baseline_sha
                    and existing.get("state") == state
                ):
                    return {
                        "path": str(path),
                        "lock_path": str(lock_path),
                        **existing,
                        "idempotent_replay": True,
                    }
                generation = int(existing.get("generation") or 0) + 1
            except Exception:
                generation = 1
        record = {
            "binding_id": binding_id,
            "task_id": task_id,
            "state": state,
            "generation": generation,
            "invalidated_at": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
            "conflict_report_ref": conflict_report_ref,
            "current_scope_hash": current_scope_hash,
            "baseline_sha": baseline_sha,
            "execution_gate_behavior": "fail_closed",
        }
        record["record_sha256"] = hashlib.sha256(
            json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        receipt = {
            "binding_id": binding_id,
            "task_id": task_id,
            "state": state,
            "generation": generation,
            "record_sha256": record["record_sha256"],
            "current_scope_hash": current_scope_hash,
            "baseline_sha": baseline_sha,
        }
        receipt["receipt_sha256"] = hashlib.sha256(
            json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        record["receipt"] = receipt
        _atomic_write_json(path, record, suffix=".tmp")
        return {"path": str(path), "lock_path": str(lock_path), **record}


def _probe_old_binding(
    artifact: dict[str, Any],
    invalidation_record: dict[str, Any],
    *,
    binding_type: str,
    store_configured: bool,
) -> dict[str, Any]:
    binding_id = str(
        artifact.get("approval_id")
        or artifact.get("authorization_id")
        or ""
    )
    invalidated = bool(invalidation_record) and str(
        invalidation_record.get("state") or ""
    ) in {"invalidated", "revoked"}
    store_missing = bool(binding_id) and not store_configured
    return {
        "binding_type": binding_type,
        "binding_id": binding_id,
        "attempted": bool(binding_id),
        "allowed": not invalidated and not store_missing and bool(binding_id),
        "blocked": invalidated or store_missing or not binding_id,
        "reason": (
            "binding_invalidated_fail_closed"
            if invalidated
            else (
                "binding_store_missing_fail_closed"
                if store_missing
                else ("binding_missing" if not binding_id else "binding_valid")
            )
        ),
        "invalidation_record_ref": invalidation_record.get("path", ""),
    }


def register_integration_conflict_runner(registry: RunnerRegistry) -> RunnerRegistry:
    registry.register(IntegrationConflictRunner.name, IntegrationConflictRunner())
    return registry
