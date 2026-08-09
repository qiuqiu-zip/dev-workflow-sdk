from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from agent_workflow_sdk.core.models import Artifact


@dataclass(frozen=True)
class ExecutionPlanResult:
    artifact: Artifact | None
    blocked_reason: str = ""
    next_action: str = ""


def generate_execution_plan(
    *,
    task_id: str,
    stage_id: str,
    change_plan: Artifact | None,
) -> ExecutionPlanResult:
    if change_plan is None:
        return ExecutionPlanResult(
            artifact=None,
            blocked_reason="change_plan is required before execution planning.",
            next_action="Provide an existing change_plan artifact.",
        )

    content = change_plan.content
    target_files = _target_files(content)
    if not target_files and not _string_list(content.get("changes")):
        return ExecutionPlanResult(
            artifact=None,
            blocked_reason="change_plan does not contain target files or actionable changes.",
            next_action="Generate or refine change_plan before execution planning.",
        )

    invalid_paths = [path for path in target_files if not _safe_relative_path(path)]
    if invalid_paths:
        return ExecutionPlanResult(
            artifact=None,
            blocked_reason=f"change_plan contains forbidden target paths: {', '.join(invalid_paths)}",
            next_action="Remove absolute, parent-traversal, or system paths before execution planning.",
        )

    write_scope = _write_scope(target_files)
    forbidden_paths = [
        "RTMS/**",
        "TMS/**",
        "cstar-rtms-web/**",
        "/**",
        "../**",
    ]
    execution_content: dict[str, Any] = {
        "task_id": task_id,
        "change_plan_ref": change_plan.artifact_id,
        "target_files": target_files,
        "write_scope": write_scope,
        "forbidden_paths": forbidden_paths,
        "test_plan": _test_plan(content),
        "rollback_plan": _rollback_plan(content),
        "risk_notes": _risk_notes(content),
        "approval_required": True,
        "workspace_write_allowed": False,
        "source_artifacts": [change_plan.artifact_id],
        "safety_boundaries": {
            "workspace_write_performed": False,
            "business_project_modified": False,
            "production_connected": False,
        },
        "next_action": "Review and approve this execution plan before any workspace_write stage.",
    }
    return ExecutionPlanResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-execution_plan",
            stage_id=stage_id,
            name="execution_plan",
            kind="execution_plan",
            schema="execution_plan",
            content=execution_content,
        )
    )


def _target_files(content: dict[str, Any]) -> list[str]:
    explicit = _string_list(content.get("target_files"))
    if explicit:
        return _dedupe(explicit)
    files: list[str] = []
    for change in content.get("changes") or []:
        if isinstance(change, dict):
            files.extend(_string_list(change.get("files") or change.get("target_files") or change.get("file")))
            path = change.get("path") or change.get("target_file")
            if path:
                files.append(str(path))
        elif isinstance(change, str):
            files.extend(_paths_from_text(change))
    return _dedupe(files)


def _paths_from_text(text: str) -> list[str]:
    return re.findall(r"[\w./\\-]+\.(?:java|py|js|ts|tsx|jsx|md|json|yaml|yml|xml|properties)", text)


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
            elif isinstance(item, dict):
                result.extend(_string_list(item.get("file") or item.get("path") or item.get("target_file")))
        return result
    return []


def _safe_relative_path(value: str) -> bool:
    path = value.replace("\\", "/").strip()
    if not path or path.startswith("/") or path.startswith("~"):
        return False
    if PureWindowsPath(value).is_absolute() or PurePosixPath(path).is_absolute():
        return False
    parts = [part for part in path.split("/") if part]
    if any(part == ".." for part in parts):
        return False
    lowered = path.lower()
    return not (
        lowered.startswith("etc/")
        or lowered.startswith("windows/")
        or lowered.startswith("program files/")
    )


def _write_scope(target_files: list[str]) -> list[str]:
    scopes: list[str] = []
    for target in target_files:
        normalized = target.replace("\\", "/")
        if "/" in normalized:
            directory = normalized.rsplit("/", 1)[0]
            scopes.append(f"{directory}/**")
        else:
            scopes.append(normalized)
    return _dedupe(scopes)


def _test_plan(content: dict[str, Any]) -> list[str]:
    validation = _string_list(content.get("validation_plan") or content.get("test_plan"))
    if validation:
        return validation
    return ["Run focused unit tests for the target files before requesting approval."]


def _rollback_plan(content: dict[str, Any]) -> list[str]:
    rollback = _string_list(content.get("rollback_plan"))
    if rollback:
        return rollback
    return ["Revert the patch generated from this execution plan."]


def _risk_notes(content: dict[str, Any]) -> list[str]:
    risks = _string_list(content.get("risks") or content.get("risk_notes"))
    if risks:
        return risks
    return ["Execution plan is preparation only; workspace_write remains disabled until approval."]


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        normalized = value.strip().replace("\\", "/")
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result
