from __future__ import annotations

import difflib
import json
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_workflow_sdk.core.models import Artifact


@dataclass(frozen=True)
class FixtureValidationResult:
    artifact: Artifact | None
    blocked_reason: str = ""
    next_action: str = ""


def run_fixture_validation(
    *,
    task_id: str,
    stage_id: str,
    safe_execution_run: Artifact | None,
    fixture_workspace: str,
    commands: list[str] | None = None,
) -> FixtureValidationResult:
    workspace = Path(fixture_workspace)
    workspace_error = _validate_fixture_workspace(workspace)
    if workspace_error:
        return _blocked(workspace_error, "Use a safe_execution_workspace sandbox.")
    if safe_execution_run is None:
        return _blocked("safe_execution_run is required before fixture validation.", "Generate fixture execution first.")
    content = safe_execution_run.content or {}
    if content.get("execution_status") != "FIXTURE_EXECUTED":
        return _blocked("fixture validation requires FIXTURE_EXECUTED safe_execution_run.", "Run fixture execution first.")
    command_list = commands or [_default_validation_command()]
    executed = []
    overall = 0
    started = time.perf_counter()
    for command in command_list:
        command_error = _validate_command(command)
        if command_error:
            return _blocked(command_error, "Use a bounded fixture validation command.")
        item_started = time.perf_counter()
        completed = subprocess.run(
            command,
            cwd=workspace,
            shell=True,
            text=True,
            capture_output=True,
            timeout=30,
        )
        duration_ms = int((time.perf_counter() - item_started) * 1000)
        if completed.returncode != 0:
            overall = completed.returncode
        executed.append(
            {
                "command": command,
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "exit_code": completed.returncode,
                "duration_ms": duration_ms,
            }
        )
    content_out: dict[str, Any] = {
        "task_id": task_id,
        "execution_run_ref": safe_execution_run.artifact_id,
        "checks": [
            {"name": "fixture_validation_command", "status": "PASS" if overall == 0 else "FAIL"},
            {"name": "safety_check", "status": "PASS", "workspace_write_performed": False},
        ],
        "executed_checks": ["fixture_validation_command"],
        "executed_commands": executed,
        "commands": command_list,
        "stdout": "\n".join(item["stdout"] for item in executed),
        "stderr": "\n".join(item["stderr"] for item in executed),
        "exit_code": overall,
        "duration_ms": int((time.perf_counter() - started) * 1000),
        "validation_mode": "fixture_execution",
        "changed_files": list(content.get("changed_files") or []),
        "compile_check": "FIXTURE_PASS" if overall == 0 else "FIXTURE_FAIL",
        "test_check": "FIXTURE_PASS" if overall == 0 else "FIXTURE_FAIL",
        "safety_check": "PASS",
        "result": "PASSED" if overall == 0 else "FAILED",
        "workspace_write_performed": False,
        "fixture_workspace_write": True,
        "created_at": datetime.now(UTC).isoformat(),
    }
    return FixtureValidationResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-validation_report",
            stage_id=stage_id,
            name="validation_report",
            kind="validation_report",
            schema="validation_report",
            content=content_out,
        )
    )


def verify_fixture_rollback(
    *,
    task_id: str,
    stage_id: str,
    safe_execution_run: Artifact | None,
    fixture_workspace: str,
    apply_rollback: bool = True,
) -> FixtureValidationResult:
    workspace = Path(fixture_workspace)
    workspace_error = _validate_fixture_workspace(workspace)
    if workspace_error:
        return _blocked(workspace_error, "Use a safe_execution_workspace sandbox.")
    if safe_execution_run is None:
        return _blocked("safe_execution_run is required before rollback verification.", "Generate fixture execution first.")
    content = safe_execution_run.content or {}
    rollback_path = Path(str(content.get("rollback_path") or ""))
    if not rollback_path.is_file():
        return _blocked("rollback file is missing.", "Regenerate fixture execution with rollback_path.")
    before = json.loads(rollback_path.read_text(encoding="utf-8"))
    if not isinstance(before, dict):
        return _blocked("rollback file is invalid.", "Regenerate fixture execution rollback metadata.")
    restored_files = []
    if apply_rollback:
        for rel, old_text in before.items():
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if old_text:
                target.write_text(str(old_text), encoding="utf-8")
            elif target.exists():
                target.unlink()
            restored_files.append(rel)
    diff_after = _diff_against_rollback(workspace, before)
    if diff_after.strip():
        return _blocked("rollback verification found remaining diff.", "Inspect diff_after_rollback and repair rollback metadata.")
    content_out: dict[str, Any] = {
        "task_id": task_id,
        "execution_run_ref": safe_execution_run.artifact_id,
        "rollback_plan_ref": str(rollback_path),
        "rollback_applied": apply_rollback,
        "restored_files": restored_files,
        "diff_after_rollback": diff_after,
        "verification_result": "PASSED",
        "workspace_write_performed": False,
        "fixture_workspace_write": True,
        "created_at": datetime.now(UTC).isoformat(),
    }
    return FixtureValidationResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-rollback_verification",
            stage_id=stage_id,
            name="rollback_verification",
            kind="rollback_verification",
            schema="rollback_verification",
            content=content_out,
        )
    )


def _blocked(reason: str, next_action: str) -> FixtureValidationResult:
    return FixtureValidationResult(artifact=None, blocked_reason=reason, next_action=next_action)


def _validate_fixture_workspace(workspace: Path) -> str:
    normalized = str(workspace).replace("\\", "/").lower()
    if any(marker in normalized for marker in ("rtms", "tms", "cstar-rtms-web", "ideaprojects")):
        return "fixture validation blocks real or protected workspace paths."
    if workspace.name != "safe_execution_workspace" and "tests/fixtures/safe_execution_workspace" not in normalized:
        return "fixture validation requires a safe_execution_workspace sandbox."
    return ""


def _validate_command(command: str) -> str:
    lowered = command.lower()
    forbidden = ("git ", "curl ", "invoke-webrequest", "sql", "mysql", "psql", "mvn ", "npm ")
    if any(token in lowered for token in forbidden):
        return f"fixture validation command is not allowed: {command}"
    return ""


def _default_validation_command() -> str:
    return f"\"{sys.executable}\" -c \"from pathlib import Path; assert Path('src/UserService.java').is_file(); assert 'Hello, ' in Path('src/UserService.java').read_text(); assert Path('src/Validator.java').is_file(); print('fixture validation passed')\""


def _diff_against_rollback(workspace: Path, before: dict[str, Any]) -> str:
    chunks: list[str] = []
    for rel, old_text in sorted(before.items()):
        current = workspace / rel
        new_text = current.read_text(encoding="utf-8") if current.exists() else ""
        chunks.extend(
            difflib.unified_diff(
                str(old_text).splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"rollback/{rel}",
                tofile=f"current/{rel}",
            )
        )
    return "".join(chunks)
