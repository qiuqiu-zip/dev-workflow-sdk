from __future__ import annotations

import shlex
import json
import subprocess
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
    StageResult,
)
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.registry import RunnerRegistry


class CommandValidationRunner(BaseRunner):
    name = "command_validation"

    @property
    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            runner_name=self.name,
            supported_roles=["validator"],
            supported_sandboxes=["local_validation", "read_only"],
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
        command = self._command_from_metadata(stage_metadata)
        cwd = Path(str(stage_metadata.get("cwd") or Path.cwd()))
        timeout = int(stage_metadata.get("timeout_seconds") or 60)
        process_trace_path = (
            Path(str(stage_metadata.get("process_trace_path")))
            if stage_metadata.get("process_trace_path")
            else None
        )
        task_metadata = context.metadata.get("task", {})
        if not command:
            return self._failed(context, "validation command is required")

        started_at = datetime.now(timezone.utc).isoformat()
        started = time.monotonic()
        pid = ""
        scheduler_claim = task_metadata.get("scheduler_claim") if isinstance(task_metadata, dict) else None
        scheduler_pid = (
            int(task_metadata.get("scheduler_owner_pid") or 0)
            if isinstance(task_metadata, dict)
            else 0
        )
        attempt_id = ""
        if isinstance(scheduler_claim, dict):
            attempt_id = (
                f"{scheduler_claim.get('lease_owner', '')}:"
                f"{scheduler_claim.get('lease_generation', '')}:"
                f"{scheduler_claim.get('attempt', '')}"
            )
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            pid = str(process.pid)
            self._write_process_trace(
                process_trace_path,
                {
                    "task_id": context.task_id,
                    "stage_id": context.stage_id,
                    "attempt_id": attempt_id,
                    "command": command,
                    "cwd": str(cwd),
                    "pid": pid,
                    "started_at": started_at,
                    "process_group": "subprocess.Popen-default",
                    "status": "running",
                },
            )
            stdout_full, stderr_full = process.communicate(timeout=timeout)
            exit_code = process.returncode
            stdout = (stdout_full or "")[-2000:]
            stderr = (stderr_full or "")[-2000:]
        except subprocess.TimeoutExpired as exc:
            process.kill()
            stdout_full, stderr_full = process.communicate()
            exit_code = 124
            stdout = (stdout_full or exc.stdout or "")[-2000:] if isinstance((stdout_full or exc.stdout or ""), str) else ""
            stderr = (stderr_full or exc.stderr or "")[-2000:] if isinstance((stderr_full or exc.stderr or ""), str) else ""
            stderr = (stderr + "\nvalidation command timed out").strip()
        ended_at = datetime.now(timezone.utc).isoformat()
        self._write_process_trace(
            process_trace_path,
            {
                "task_id": context.task_id,
                "stage_id": context.stage_id,
                "attempt_id": attempt_id,
                "command": command,
                "cwd": str(cwd),
                "pid": pid,
                "started_at": started_at,
                "ended_at": ended_at,
                "duration_seconds": round(time.monotonic() - started, 3),
                "exit_code": exit_code,
                "process_group": "subprocess.Popen-default",
                "status": "exited",
            },
        )
        content: dict[str, Any] = {
            "validation_mode": "command_validation",
            "command": command,
            "cwd": str(cwd),
            "pid": pid,
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_seconds": round(time.monotonic() - started, 3),
            "exit_code": exit_code,
            "stdout_excerpt": stdout,
            "stderr_excerpt": stderr,
            "result": "passed" if exit_code == 0 else "failed",
        }
        if isinstance(scheduler_claim, dict):
            content["scheduler_claim"] = dict(scheduler_claim)
        if process_trace_path is not None:
            content["process_trace_path"] = str(process_trace_path)
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-local_validation_result",
            stage_id=context.stage_id,
            name="local_validation_result",
            kind="local_validation_result",
            schema="local_validation_result",
            content=content,
        )
        status = (
            StageResultStatus.SUCCESS
            if exit_code == 0
            else StageResultStatus.FAILED
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=status,
            artifacts=[artifact],
            message=f"validation command exited {exit_code}",
            failure_type=None if exit_code == 0 else FailureType.VALIDATION_ERROR,
        )

    @staticmethod
    def _command_from_metadata(stage_metadata: dict[str, Any]) -> list[str]:
        raw = stage_metadata.get("command")
        if isinstance(raw, list):
            return [str(part) for part in raw if str(part)]
        if isinstance(raw, str) and raw.strip():
            return shlex.split(raw, posix=False)
        return []

    def _failed(self, context: ContextPackage, message: str) -> StageResult:
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.FAILED,
            message=message,
            failure_type=FailureType.VALIDATION_ERROR,
            runner_error=RunnerError(
                failure_type=FailureType.VALIDATION_ERROR,
                message=message,
                runner_name=self.name,
                stage_id=context.stage_id,
                retryable=False,
            ),
        )

    @staticmethod
    def _write_process_trace(path: Path | None, payload: dict[str, Any]) -> None:
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    @staticmethod
    def _upsert_child_registry(path: Path | None, record: dict[str, Any]) -> None:
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                payload = {"records": []}
        else:
            payload = {"records": []}
        records = payload.setdefault("records", [])
        if not isinstance(records, list):
            payload["records"] = records = []
        key = (record.get("task_id"), record.get("stage_id"), record.get("attempt_id"))
        for index, existing in enumerate(records):
            if not isinstance(existing, dict):
                continue
            existing_key = (
                existing.get("task_id"),
                existing.get("stage_id"),
                existing.get("attempt_id"),
            )
            if existing_key == key:
                records[index] = {**existing, **record}
                break
        else:
            records.append(record)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )


def register_command_validation_runner(registry: RunnerRegistry) -> RunnerRegistry:
    registry.register(CommandValidationRunner.name, CommandValidationRunner())
    return registry
