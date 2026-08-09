from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from agent_workflow_sdk.core.models import Artifact


@dataclass(frozen=True)
class ExecutionGateResult:
    artifact: Artifact | None
    blocked_reason: str = ""
    next_action: str = ""


def generate_execution_gate(
    *,
    task_id: str,
    stage_id: str,
    approval_decision: Artifact | None,
    approval_request: Artifact | None = None,
    delivery_plan: Artifact | None = None,
) -> ExecutionGateResult:
    if approval_decision is None:
        return _blocked("approval_decision is required before execution gate.", "Generate approval_decision first.")
    content = approval_decision.content
    if not content:
        return _blocked("approval_decision content is empty.", "Regenerate approval_decision before execution_gate.")
    if content.get("decision_status") != "APPROVED":
        return _blocked(
            f"approval_decision is not APPROVED: {content.get('decision_status') or content.get('decision')}",
            "Only APPROVED decisions may reach execution_gate.",
        )
    approved_scope = dict(content.get("approved_scope") or {})
    validation_error = _validate_scope(approved_scope, approval_request)
    if validation_error:
        return _blocked(validation_error, "Regenerate approval_decision with approved scope only.")

    gate_content: dict[str, Any] = {
        "task_id": task_id,
        "approval_decision_ref": approval_decision.artifact_id,
        "delivery_plan_ref": delivery_plan.artifact_id if delivery_plan else "",
        "execution_scope": approved_scope,
        "approved_scope": approved_scope,
        "validation_result": "passed",
        "gate_status": "READY_FOR_EXECUTION",
        "execution_allowed": False,
        "workspace_write_allowed": False,
        "blocked_reason": "",
        "created_at": datetime.now(UTC).isoformat(),
        "safety_boundaries": {
            "workspace_write_performed": False,
            "auto_execute_after_approval": False,
            "production_connected": False,
            "credentials_read": False,
        },
        "next_action": "Execution gate is ready for a future explicit execution phase; no workspace_write is allowed now.",
    }
    return ExecutionGateResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-execution_gate",
            stage_id=stage_id,
            name="execution_gate",
            kind="execution_gate",
            schema="execution_gate",
            content=gate_content,
        )
    )


def _blocked(reason: str, next_action: str) -> ExecutionGateResult:
    return ExecutionGateResult(artifact=None, blocked_reason=reason, next_action=next_action)


def _validate_scope(scope: dict[str, Any], approval_request: Artifact | None) -> str:
    target_files = _string_list(scope.get("target_files"))
    allowed_write_scope = _string_list(scope.get("allowed_write_scope"))
    target_tables = _string_list(scope.get("target_tables"))
    invalid_paths = [path for path in target_files if not _safe_relative_path(path)]
    invalid_scopes = [item for item in allowed_write_scope if not _safe_relative_scope(item)]
    if invalid_paths or invalid_scopes:
        return f"execution gate scope contains forbidden path syntax: {', '.join([*invalid_paths, *invalid_scopes])}"
    if any(_production_table(table) for table in target_tables):
        return "execution gate blocks production SQL execution scope."
    if approval_request is not None and approval_request.content:
        request_files = set(_string_list(approval_request.content.get("target_files")))
        request_scopes = set(_string_list(approval_request.content.get("allowed_write_scope")))
        request_tables = set(_string_list(approval_request.content.get("target_tables")))
        extra_files = set(target_files) - request_files
        extra_scopes = set(allowed_write_scope) - request_scopes
        extra_tables = set(target_tables) - request_tables
        if extra_files:
            return f"execution gate scope expands target_files beyond approval_request: {', '.join(sorted(extra_files))}"
        if extra_scopes:
            return f"execution gate scope expands allowed_write_scope beyond approval_request: {', '.join(sorted(extra_scopes))}"
        if extra_tables:
            return f"execution gate scope expands target_tables beyond approval_request: {', '.join(sorted(extra_tables))}"
    return ""


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _safe_relative_path(value: str) -> bool:
    path = value.replace("\\", "/").strip()
    if not path or path.startswith("/") or path.startswith("~"):
        return False
    if PureWindowsPath(value).is_absolute() or PurePosixPath(path).is_absolute():
        return False
    return ".." not in [part for part in path.split("/") if part]


def _safe_relative_scope(value: str) -> bool:
    scope = value.replace("\\", "/").strip()
    if not scope or scope.startswith("/") or scope.startswith("~"):
        return False
    if PureWindowsPath(value).is_absolute() or PurePosixPath(scope).is_absolute():
        return False
    return ".." not in [part for part in scope.split("/") if part and part != "**"]


def _production_table(table: str) -> bool:
    lowered = table.lower()
    return lowered.startswith("prod.") or lowered.startswith("production.")
