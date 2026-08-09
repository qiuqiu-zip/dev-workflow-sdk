from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from agent_workflow_sdk.core.models import Artifact


@dataclass(frozen=True)
class ApprovalDecisionResult:
    artifact: Artifact | None
    blocked_reason: str = ""
    next_action: str = ""


def generate_approval_decision(
    *,
    task_id: str,
    stage_id: str,
    approval_request: Artifact | None,
    decision: str,
    decided_by: str = "local-user",
    approved_scope: dict[str, Any] | None = None,
    rejected_reason: str = "",
) -> ApprovalDecisionResult:
    if approval_request is None:
        return ApprovalDecisionResult(
            artifact=None,
            blocked_reason="approval_request is required before approval decision.",
            next_action="Generate approval_request before approval_decision.",
        )
    if not approval_request.content:
        return ApprovalDecisionResult(
            artifact=None,
            blocked_reason="approval_request content is empty.",
            next_action="Regenerate approval_request before approval_decision.",
        )

    normalized_decision = decision.strip().upper()
    if normalized_decision not in {"APPROVED", "REJECTED"}:
        return ApprovalDecisionResult(
            artifact=None,
            blocked_reason=f"unsupported approval decision: {decision}",
            next_action="Use APPROVED or REJECTED.",
        )

    request_content = approval_request.content
    if normalized_decision == "REJECTED":
        content = _base_content(task_id, approval_request, normalized_decision, decided_by)
        content.update(
            {
                "approved_scope": {},
                "rejected_reason": rejected_reason or "Rejected by approval decision.",
                "decision_status": "REJECTED",
                "approval_granted": False,
                "execution_gate_required": False,
                "workspace_write_permission_granted": False,
                "execution_allowed": False,
            }
        )
        return _decision_artifact(task_id, stage_id, content)

    scope = approved_scope or _default_approved_scope(request_content)
    validation_error = _validate_scope(request_content, scope)
    if validation_error:
        return ApprovalDecisionResult(
            artifact=None,
            blocked_reason=validation_error,
            next_action="Limit approved_scope to the approval_request allowed scope.",
        )

    content = _base_content(task_id, approval_request, normalized_decision, decided_by)
    content.update(
        {
            "approved_scope": scope,
            "rejected_reason": "",
            "decision_status": "APPROVED",
            "approval_granted": True,
            "execution_gate_required": True,
            "workspace_write_permission_granted": False,
            "execution_allowed": False,
        }
    )
    return _decision_artifact(task_id, stage_id, content)


def _base_content(
    task_id: str,
    approval_request: Artifact,
    decision: str,
    decided_by: str,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "approval_request_ref": approval_request.artifact_id,
        "decision": decision,
        "decided_by": decided_by,
        "decided_at": datetime.now(UTC).isoformat(),
        "workspace_write_performed": False,
        "safety_boundaries": {
            "workspace_write_performed": False,
            "auto_execute_after_approval": False,
            "production_connected": False,
            "credentials_read": False,
        },
    }


def _decision_artifact(
    task_id: str,
    stage_id: str,
    content: dict[str, Any],
) -> ApprovalDecisionResult:
    return ApprovalDecisionResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-approval_decision",
            stage_id=stage_id,
            name="approval_decision",
            kind="approval_decision",
            schema="approval_decision",
            content=content,
        )
    )


def _default_approved_scope(content: dict[str, Any]) -> dict[str, Any]:
    return {
        "target_files": list(content.get("target_files") or []),
        "target_tables": list(content.get("target_tables") or []),
        "allowed_write_scope": list(content.get("allowed_write_scope") or []),
        "requested_operations": list(content.get("requested_operations") or []),
    }


def _validate_scope(request: dict[str, Any], scope: dict[str, Any]) -> str:
    request_files = set(_string_list(request.get("target_files")))
    request_tables = set(_string_list(request.get("target_tables")))
    request_scopes = set(_string_list(request.get("allowed_write_scope")))
    forbidden_paths = _string_list(request.get("forbidden_paths"))

    approved_files = set(_string_list(scope.get("target_files")))
    approved_tables = set(_string_list(scope.get("target_tables")))
    approved_scopes = set(_string_list(scope.get("allowed_write_scope")))

    unknown_files = approved_files - request_files
    if unknown_files:
        return f"approved_scope expands target_files beyond approval_request: {', '.join(sorted(unknown_files))}"
    unknown_tables = approved_tables - request_tables
    if unknown_tables:
        return f"approved_scope expands target_tables beyond approval_request: {', '.join(sorted(unknown_tables))}"
    unknown_scopes = approved_scopes - request_scopes
    if unknown_scopes:
        return f"approved_scope expands allowed_write_scope beyond approval_request: {', '.join(sorted(unknown_scopes))}"
    invalid_paths = [path for path in approved_files if not _safe_relative_path(path)]
    invalid_scopes = [scope_item for scope_item in approved_scopes if not _safe_relative_scope(scope_item)]
    if invalid_paths or invalid_scopes:
        return f"approved_scope contains forbidden path syntax: {', '.join([*invalid_paths, *invalid_scopes])}"
    forbidden_hits = [
        path for path in approved_files if _matches_forbidden(path, forbidden_paths)
    ]
    if forbidden_hits:
        return f"approved_scope includes forbidden path: {', '.join(sorted(forbidden_hits))}"
    return ""


def _matches_forbidden(path: str, forbidden_paths: list[str]) -> bool:
    normalized = path.replace("\\", "/")
    for forbidden in forbidden_paths:
        candidate = forbidden.replace("\\", "/")
        if candidate == "/**":
            return normalized.startswith("/")
        if candidate == "../**":
            return ".." in normalized.split("/")
        if candidate.endswith("/**") and normalized.startswith(candidate[:-3]):
            return True
        if normalized == candidate:
            return True
    return False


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
