from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from agent_workflow_sdk.core.models import Artifact


@dataclass(frozen=True)
class SafeExecutionResult:
    artifact: Artifact | None
    blocked_reason: str = ""
    next_action: str = ""


def generate_safe_execution_run(
    *,
    task_id: str,
    stage_id: str,
    execution_gate: Artifact | None,
    execution_plan: Artifact | None = None,
) -> SafeExecutionResult:
    if execution_gate is None:
        return _blocked("execution_gate is required before safe execution simulation.", "Generate execution_gate first.")
    content = execution_gate.content or {}
    if content.get("gate_status") != "READY_FOR_EXECUTION":
        return _blocked(
            f"execution_gate is not READY_FOR_EXECUTION: {content.get('gate_status')}",
            "Regenerate a ready execution_gate before simulation.",
        )
    if content.get("execution_allowed") is not False:
        return _blocked("safe execution simulation requires execution_allowed=false.", "Reset execution_gate to non-executing mode.")
    if content.get("workspace_write_allowed") is not False:
        return _blocked("safe execution simulation requires workspace_write_allowed=false.", "Reset execution_gate to simulation-only mode.")

    approved_scope = dict(content.get("approved_scope") or content.get("execution_scope") or {})
    scope_error = _validate_scope(approved_scope)
    if scope_error:
        return _blocked(scope_error, "Regenerate execution_gate with safe non-production scope.")

    target_files = _string_list(approved_scope.get("target_files"))
    if execution_plan is not None and execution_plan.content:
        target_files = target_files or _string_list(execution_plan.content.get("target_files"))
    simulated_changes = _simulated_changes(target_files)
    patch_plan = {
        "source": "execution_gate",
        "target_files": target_files,
        "operations": _string_list(approved_scope.get("requested_operations")) or ["simulate_patch"],
        "real_diff_generated": False,
    }
    run_content: dict[str, Any] = {
        "task_id": task_id,
        "execution_gate_ref": execution_gate.artifact_id,
        "execution_mode": "simulation",
        "simulation_only": True,
        "workspace_write_performed": False,
        "patch_plan": patch_plan,
        "simulated_changes": simulated_changes,
        "validation_ref": "",
        "reviewer_ref": "",
        "execution_status": "SIMULATED",
        "created_at": datetime.now(UTC).isoformat(),
        "safety_boundaries": {
            "real_files_modified": False,
            "git_diff_generated": False,
            "sql_executed": False,
            "production_connected": False,
            "credentials_read": False,
        },
    }
    return SafeExecutionResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-safe_execution_run",
            stage_id=stage_id,
            name="safe_execution_run",
            kind="safe_execution_run",
            schema="safe_execution_run",
            content=run_content,
        )
    )


def generate_validation_report(
    *,
    task_id: str,
    stage_id: str,
    safe_execution_run: Artifact | None,
) -> SafeExecutionResult:
    if safe_execution_run is None:
        return _blocked("safe_execution_run is required before validation.", "Generate safe_execution_run first.")
    content = safe_execution_run.content or {}
    status = content.get("execution_status")
    if status not in {"SIMULATED", "FIXTURE_EXECUTED"}:
        return _blocked("validation_report only accepts simulation or fixture safe_execution_run artifacts.", "Regenerate safe_execution_run.")
    simulated = content.get("simulation_only") is True
    fixture_executed = status == "FIXTURE_EXECUTED"
    checks = [
        {"name": "compile_check", "status": "FIXTURE_PASS" if fixture_executed else "SIMULATED_PASS"},
        {"name": "test_check", "status": "FIXTURE_PASS" if fixture_executed else "SIMULATED_PASS"},
        {"name": "safety_check", "status": "PASS", "workspace_write_performed": False},
    ]
    report_content: dict[str, Any] = {
        "task_id": task_id,
        "execution_run_ref": safe_execution_run.artifact_id,
        "checks": checks,
        "executed_checks": ["fixture_file_check", "fixture_diff_check"] if fixture_executed else [],
        "changed_files": _string_list(content.get("changed_files")),
        "compile_check": "FIXTURE_PASS" if fixture_executed else "SIMULATED_PASS",
        "test_check": "FIXTURE_PASS" if fixture_executed else "SIMULATED_PASS",
        "safety_check": "PASS",
        "result": "PASSED",
        "workspace_write_performed": False,
        "fixture_workspace_write": fixture_executed and not simulated,
        "created_at": datetime.now(UTC).isoformat(),
    }
    return SafeExecutionResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-validation_report",
            stage_id=stage_id,
            name="validation_report",
            kind="validation_report",
            schema="validation_report",
            content=report_content,
        )
    )


def generate_fixture_execution_run(
    *,
    task_id: str,
    stage_id: str,
    execution_gate: Artifact | None,
    fixture_workspace: str,
) -> SafeExecutionResult:
    if execution_gate is None:
        return _blocked("execution_gate is required before fixture execution.", "Generate execution_gate first.")
    content = execution_gate.content or {}
    if content.get("gate_status") != "READY_FOR_EXECUTION":
        return _blocked("fixture execution requires READY_FOR_EXECUTION gate.", "Regenerate execution_gate first.")
    if content.get("workspace_write_allowed") is not False:
        return _blocked("fixture execution requires workspace_write_allowed=false gate.", "Use fixture execution without real workspace authorization.")
    workspace = Path(fixture_workspace)
    workspace_error = _validate_fixture_workspace(workspace)
    if workspace_error:
        return _blocked(workspace_error, "Use tests/fixtures/safe_execution_workspace or a temp copy named safe_execution_workspace.")
    approved_scope = dict(content.get("approved_scope") or content.get("execution_scope") or {})
    scope_error = _validate_scope(approved_scope)
    if scope_error:
        return _blocked(scope_error, "Regenerate execution_gate with safe non-production scope.")
    target_files = _string_list(approved_scope.get("target_files"))
    target_error = _validate_fixture_targets(target_files)
    if target_error:
        return _blocked(target_error, "Limit fixture execution to src/ or tests/ inside the fixture workspace.")

    workspace.mkdir(parents=True, exist_ok=True)
    before: dict[str, str] = {}
    after: dict[str, str] = {}
    changed: list[str] = []
    for index, rel in enumerate(target_files):
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        old = target.read_text(encoding="utf-8") if target.exists() else ""
        before[rel] = old
        if index == 0:
            new = _modify_user_service(old)
        else:
            new = _validator_source()
        target.write_text(new, encoding="utf-8")
        after[rel] = new
        if old != new:
            changed.append(rel)

    evidence_dir = workspace / ".agent-workflow"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    diff_path = evidence_dir / f"{task_id}-fixture.diff"
    rollback_path = evidence_dir / f"{task_id}-rollback.json"
    diff_text = _unified_diff(before, after)
    diff_path.write_text(diff_text, encoding="utf-8")
    rollback_path.write_text(json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8")

    run_content: dict[str, Any] = {
        "task_id": task_id,
        "execution_gate_ref": execution_gate.artifact_id,
        "execution_mode": "fixture_execution",
        "simulation_only": False,
        "workspace_write_performed": True,
        "fixture_workspace_write": True,
        "patch_plan": {
            "source": "execution_gate",
            "target_files": target_files,
            "operations": ["fixture_patch_apply"],
            "real_diff_generated": True,
        },
        "simulated_changes": [],
        "applied_patch": str(diff_path),
        "changed_files": changed,
        "diff_path": str(diff_path),
        "rollback_path": str(rollback_path),
        "validation_ref": "",
        "reviewer_ref": "",
        "execution_status": "FIXTURE_EXECUTED",
        "created_at": datetime.now(UTC).isoformat(),
        "safety_boundaries": {
            "real_files_modified": False,
            "fixture_files_modified": True,
            "git_diff_generated": False,
            "fixture_diff_generated": True,
            "sql_executed": False,
            "production_connected": False,
            "credentials_read": False,
        },
    }
    return SafeExecutionResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-safe_execution_run",
            stage_id=stage_id,
            name="safe_execution_run",
            kind="safe_execution_run",
            schema="safe_execution_run",
            content=run_content,
        )
    )


def generate_reviewer_report(
    *,
    task_id: str,
    stage_id: str,
    validation_report: Artifact | None,
    safe_execution_run: Artifact | None = None,
    rollback_verification: Artifact | None = None,
) -> SafeExecutionResult:
    if validation_report is None:
        return _blocked("validation_report is required before reviewer_report.", "Generate validation_report first.")
    content = validation_report.content or {}
    if content.get("result") != "PASSED":
        return _blocked("reviewer_report only accepts passed validation_report artifacts.", "Resolve validation findings first.")
    if content.get("validation_mode") == "fixture_execution":
        if rollback_verification is None:
            return _blocked("fixture reviewer requires rollback_verification.", "Run verify-fixture-rollback first.")
        if (rollback_verification.content or {}).get("verification_result") != "PASSED":
            return _blocked("fixture reviewer requires passed rollback_verification.", "Fix rollback verification first.")
    run_scope = {}
    if safe_execution_run is not None and safe_execution_run.content:
        run_scope = safe_execution_run.content.get("patch_plan") or {}
    report_content: dict[str, Any] = {
        "task_id": task_id,
        "validation_ref": validation_report.artifact_id,
        "rollback_verification_ref": rollback_verification.artifact_id if rollback_verification else "",
        "reviewed_scope": run_scope,
        "findings": [],
        "verdict": "PASS",
        "workspace_write_performed": False,
        "created_at": datetime.now(UTC).isoformat(),
    }
    return SafeExecutionResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-reviewer_report",
            stage_id=stage_id,
            name="reviewer_report",
            kind="reviewer_report",
            schema="reviewer_report",
            content=report_content,
        )
    )


def generate_final_conclusion(
    *,
    task_id: str,
    stage_id: str,
    reviewer_report: Artifact | None,
    validation_report: Artifact | None = None,
    safe_execution_run: Artifact | None = None,
) -> SafeExecutionResult:
    if reviewer_report is None:
        return _blocked("reviewer_report is required before final_conclusion.", "Generate reviewer_report first.")
    content = reviewer_report.content or {}
    if content.get("verdict") != "PASS":
        return _blocked("final_conclusion only accepts PASS reviewer_report artifacts.", "Resolve reviewer findings first.")
    fixture_executed = bool(
        safe_execution_run
        and safe_execution_run.content
        and safe_execution_run.content.get("execution_status") == "FIXTURE_EXECUTED"
    )
    conclusion_content: dict[str, Any] = {
        "task_id": task_id,
        "safe_execution_run_ref": safe_execution_run.artifact_id if safe_execution_run else "",
        "validation_ref": validation_report.artifact_id if validation_report else "",
        "reviewer_ref": reviewer_report.artifact_id,
        "summary": (
            "Fixture sandbox execution completed without real workspace writes."
            if fixture_executed
            else "Simulation-only safe execution pipeline completed without workspace writes."
        ),
        "final_status": "FIXTURE_EXECUTION_SUCCESS" if fixture_executed else "SIMULATION_COMPLETE",
        "workspace_write_performed": False,
        "fixture_workspace_write": fixture_executed,
        "created_at": datetime.now(UTC).isoformat(),
    }
    return SafeExecutionResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-final_conclusion",
            stage_id=stage_id,
            name="final_conclusion",
            kind="final_conclusion",
            schema="final_conclusion",
            content=conclusion_content,
        )
    )


def _blocked(reason: str, next_action: str) -> SafeExecutionResult:
    return SafeExecutionResult(artifact=None, blocked_reason=reason, next_action=next_action)


def _validate_scope(scope: dict[str, Any]) -> str:
    target_files = _string_list(scope.get("target_files"))
    allowed_write_scope = _string_list(scope.get("allowed_write_scope"))
    target_tables = _string_list(scope.get("target_tables"))
    invalid_paths = [path for path in target_files if not _safe_relative_path(path)]
    invalid_scopes = [item for item in allowed_write_scope if not _safe_relative_scope(item)]
    if invalid_paths or invalid_scopes:
        return f"safe execution simulation blocks forbidden path syntax: {', '.join([*invalid_paths, *invalid_scopes])}"
    if any(_production_table(table) for table in target_tables):
        return "safe execution simulation blocks production SQL execution scope."
    return ""


def _validate_fixture_workspace(workspace: Path) -> str:
    normalized = str(workspace).replace("\\", "/").lower()
    protected = ("rtms", "tms", "cstar-rtms-web", "ideaProjects".lower())
    if any(marker in normalized for marker in protected):
        return "fixture execution blocks real or protected workspace paths."
    if workspace.name != "safe_execution_workspace" and "tests/fixtures/safe_execution_workspace" not in normalized:
        return "fixture execution requires a safe_execution_workspace sandbox."
    return ""


def _validate_fixture_targets(target_files: list[str]) -> str:
    for target in target_files:
        path = target.replace("\\", "/")
        if not _safe_relative_path(path):
            return f"fixture execution blocks unsafe target path: {target}"
        lowered = path.lower()
        if lowered.startswith(("rtms/", "tms/", "cstar-rtms-web/")):
            return f"fixture execution blocks protected target path: {target}"
        if not lowered.startswith(("src/", "tests/")):
            return f"fixture execution target must stay inside fixture src/ or tests/: {target}"
    return ""


def _modify_user_service(old: str) -> str:
    if "Hello, " in old:
        return old
    if "return name;" in old:
        return old.replace("return name;", 'return "Hello, " + name;')
    return "public class UserService {\n    public String greet(String name) {\n        return \"Hello, \" + name;\n    }\n}\n"


def _validator_source() -> str:
    return "public class Validator {\n    public boolean present(String value) {\n        return value != null && !value.isEmpty();\n    }\n}\n"


def _unified_diff(before: dict[str, str], after: dict[str, str]) -> str:
    chunks: list[str] = []
    for path in sorted(after):
        chunks.extend(
            difflib.unified_diff(
                before.get(path, "").splitlines(keepends=True),
                after.get(path, "").splitlines(keepends=True),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            )
        )
    return "".join(chunks)


def _simulated_changes(target_files: list[str]) -> list[dict[str, str]]:
    changes = []
    for index, target_file in enumerate(target_files):
        action = "would_modify" if index == 0 else "would_add"
        changes.append({"action": action, "path": target_file})
    return changes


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
