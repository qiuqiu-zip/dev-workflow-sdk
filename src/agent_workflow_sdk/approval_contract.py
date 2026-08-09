from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from agent_workflow_sdk.core.models import Artifact


@dataclass(frozen=True)
class ApprovalRequestResult:
    artifact: Artifact | None
    blocked_reason: str = ""
    next_action: str = ""


def generate_approval_request(
    *,
    task_id: str,
    stage_id: str,
    delivery_plan: Artifact | None,
    source_delivery_artifact: Artifact | None,
) -> ApprovalRequestResult:
    if delivery_plan is None:
        return ApprovalRequestResult(
            artifact=None,
            blocked_reason="delivery_plan is required before approval request generation.",
            next_action="Generate delivery_plan before approval_request.",
        )
    if source_delivery_artifact is None:
        return ApprovalRequestResult(
            artifact=None,
            blocked_reason="source delivery artifact is required before approval request generation.",
            next_action="Provide the artifact referenced by delivery_plan.artifact_ref.",
        )
    if not delivery_plan.content:
        return ApprovalRequestResult(
            artifact=None,
            blocked_reason="delivery_plan content is empty.",
            next_action="Regenerate delivery_plan before approval_request.",
        )

    delivery_type = str(delivery_plan.content.get("delivery_type") or "")
    task_type = str(delivery_plan.content.get("task_type") or "")
    if delivery_type == "analysis_delivery_plan":
        return ApprovalRequestResult(
            artifact=None,
            blocked_reason="analysis_delivery_plan does not require write approval.",
            next_action="Route analysis delivery to done or review without approval_request.",
        )

    extracted = _extract_scope(delivery_type, source_delivery_artifact)
    invalid_paths = [path for path in extracted["target_files"] if not _safe_relative_path(path)]
    invalid_scopes = [scope for scope in extracted["allowed_write_scope"] if not _safe_relative_scope(scope)]
    if invalid_paths or invalid_scopes:
        invalid = ", ".join([*invalid_paths, *invalid_scopes])
        return ApprovalRequestResult(
            artifact=None,
            blocked_reason=f"approval request contains forbidden scope: {invalid}",
            next_action="Remove absolute, parent-traversal, or system paths before approval.",
        )

    content: dict[str, Any] = {
        "task_id": task_id,
        "delivery_plan_ref": delivery_plan.artifact_id,
        "source_delivery_artifact_ref": source_delivery_artifact.artifact_id,
        "task_type": task_type,
        "delivery_type": delivery_type,
        "target_files": extracted["target_files"],
        "target_tables": extracted["target_tables"],
        "requested_operations": extracted["requested_operations"],
        "allowed_write_scope": extracted["allowed_write_scope"],
        "forbidden_paths": _dedupe(
            [
                *extracted["forbidden_paths"],
                "RTMS/**",
                "TMS/**",
                "cstar-rtms-web/**",
                "/**",
                "../**",
            ]
        ),
        "test_plan": extracted["test_plan"],
        "rollback_plan": extracted["rollback_plan"],
        "risk_notes": extracted["risk_notes"],
        "approval_required": True,
        "approved": False,
        "approval_status": "WAITING_APPROVAL",
        "workspace_write_allowed": False,
        "workspace_write_performed": False,
        "safety_boundaries": {
            "workspace_write_performed": False,
            "auto_execute_after_approval": False,
            "production_connected": False,
            "credentials_read": False,
        },
        "next_action": "Review this approval_request; approval does not execute workspace_write automatically.",
    }
    return ApprovalRequestResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-approval_request",
            stage_id=stage_id,
            name="approval_request",
            kind="approval_request",
            schema="approval_request",
            content=content,
        )
    )


def _extract_scope(delivery_type: str, artifact: Artifact) -> dict[str, list[str]]:
    content = artifact.content
    if delivery_type == "execution_plan":
        return {
            "target_files": _string_list(content.get("target_files")),
            "target_tables": [],
            "requested_operations": ["modify_files"],
            "allowed_write_scope": _string_list(content.get("write_scope")),
            "forbidden_paths": _string_list(content.get("forbidden_paths")),
            "test_plan": _string_list(content.get("test_plan")),
            "rollback_plan": _string_list(content.get("rollback_plan")),
            "risk_notes": _string_list(content.get("risk_notes")),
        }
    if delivery_type == "sql_delivery_plan":
        return {
            "target_files": [],
            "target_tables": _string_list(content.get("target_tables")),
            "requested_operations": ["review_sql", "dba_execute_after_separate_approval"],
            "allowed_write_scope": [],
            "forbidden_paths": ["production_db_direct_execution"],
            "test_plan": _sql_test_plan(content),
            "rollback_plan": _string_list(content.get("rollback_sql")),
            "risk_notes": _string_list(content.get("risk_notes")),
        }
    return {
        "target_files": [],
        "target_tables": [],
        "requested_operations": [],
        "allowed_write_scope": [],
        "forbidden_paths": [],
        "test_plan": [],
        "rollback_plan": [],
        "risk_notes": [f"Unsupported delivery_type for approval request: {delivery_type}"],
    }


def _sql_test_plan(content: dict[str, Any]) -> list[str]:
    plan: list[str] = []
    if content.get("precheck_sql"):
        plan.append("Review and run precheck_sql in an approved DBA process before any change.")
    if content.get("verify_sql"):
        plan.append("Run verify_sql after approved SQL execution.")
    return plan or ["Review SQL delivery plan with DBA before execution."]


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                result.append(item.strip())
        return result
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


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        normalized = value.strip().replace("\\", "/")
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result
