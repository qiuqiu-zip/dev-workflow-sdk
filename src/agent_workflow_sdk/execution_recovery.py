from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agent_workflow_sdk.core.models import Artifact


@dataclass(frozen=True)
class RecoveryResult:
    artifact: Artifact | None
    blocked_reason: str = ""
    next_action: str = ""


def generate_execution_failure_report(
    *,
    task_id: str,
    stage_id: str,
    validation_report: Artifact | None = None,
    blocked_report: Artifact | None = None,
    safe_execution_run: Artifact | None = None,
    failure_stage: str = "",
) -> RecoveryResult:
    if validation_report is None and blocked_report is None:
        return _blocked("validation_report or blocked_report is required.", "Provide a failed artifact.")
    failure_type = "validation_failed"
    error_message = ""
    command = ""
    exit_code = 0
    changed_files: list[str] = []
    if validation_report is not None:
        content = validation_report.content or {}
        if content.get("result") == "PASSED":
            return _blocked("passed validation_report cannot generate failure_report.", "Use a failed validation_report.")
        exit_code = int(content.get("exit_code") or 0)
        commands = content.get("commands") or []
        command = str(commands[0]) if commands else ""
        error_message = str(content.get("stderr") or content.get("stdout") or f"validation failed with exit_code={exit_code}")
        changed_files = [str(item) for item in content.get("changed_files") or []]
        if "timeout" in error_message.lower():
            failure_type = "timeout"
    if blocked_report is not None:
        content = blocked_report.content or {}
        reason = str(content.get("reason") or "")
        error_message = reason
        if "rollback" in str(content.get("blocked_at") or "").lower() or "rollback" in reason.lower():
            failure_type = "rollback_failed"
        elif "forbidden" in reason.lower() or "protected" in reason.lower() or "production" in reason.lower():
            failure_type = "scope_violation"
        else:
            failure_type = "command_failed"
    if not failure_stage:
        failure_stage = "rollback" if failure_type == "rollback_failed" else "validation"
    run_content = safe_execution_run.content if safe_execution_run else {}
    report = {
        "task_id": task_id,
        "execution_run_ref": safe_execution_run.artifact_id if safe_execution_run else "",
        "failure_stage": failure_stage,
        "failure_type": failure_type,
        "error_message": error_message,
        "command": command,
        "exit_code": exit_code,
        "changed_files": changed_files or list(run_content.get("changed_files") or []),
        "rollback_status": "available" if run_content.get("rollback_path") else "unknown",
        "recoverable": failure_type in {"validation_failed", "rollback_failed", "timeout"},
        "requires_human_action": failure_type in {"validation_failed", "rollback_failed", "scope_violation"},
        "created_at": datetime.now(UTC).isoformat(),
    }
    return RecoveryResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-execution_failure_report",
            stage_id=stage_id,
            name="execution_failure_report",
            kind="execution_failure_report",
            schema="execution_failure_report",
            content=report,
        )
    )


def generate_recovery_plan(
    *,
    task_id: str,
    stage_id: str,
    failure_report: Artifact | None,
) -> RecoveryResult:
    if failure_report is None:
        return _blocked("execution_failure_report is required.", "Generate failure_report first.")
    content = failure_report.content or {}
    failure_type = str(content.get("failure_type") or "")
    retry_allowed = failure_type in {"timeout"}
    if failure_type == "validation_failed":
        recommended = "rollback_then_human_review"
        human = True
    elif failure_type == "rollback_failed":
        recommended = "human_escalation"
        human = True
    elif failure_type == "timeout":
        recommended = "retry_fixture_validation"
        human = False
    elif failure_type == "scope_violation":
        recommended = "block_and_revise_scope"
        human = True
    else:
        recommended = "inspect_failure"
        human = True
    retry_policy = {
        "max_attempts": 2 if retry_allowed else 0,
        "retryable_errors": ["timeout", "transient command failure"],
        "backoff_strategy": "fixed_short",
        "current_attempt": 1,
        "retry_allowed": retry_allowed,
    }
    plan = {
        "task_id": task_id,
        "failure_ref": failure_report.artifact_id,
        "recommended_action": recommended,
        "rollback_action": "available" if content.get("rollback_status") == "available" else "manual_review",
        "retry_allowed": retry_allowed,
        "retry_policy": retry_policy,
        "human_escalation_required": human,
        "next_steps": _next_steps(recommended),
        "created_at": datetime.now(UTC).isoformat(),
    }
    return RecoveryResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-recovery_plan",
            stage_id=stage_id,
            name="recovery_plan",
            kind="recovery_plan",
            schema="recovery_plan",
            content=plan,
        )
    )


def generate_recovery_final_conclusion(
    *,
    task_id: str,
    stage_id: str,
    recovery_plan: Artifact | None,
) -> RecoveryResult:
    if recovery_plan is None:
        return _blocked("recovery_plan is required.", "Generate recovery_plan first.")
    content = recovery_plan.content or {}
    status = "FAILED_RECOVERABLE" if content.get("retry_allowed") else "FAILED_HUMAN_REQUIRED"
    if content.get("recommended_action") == "human_escalation":
        status = "FAILED_HUMAN_REQUIRED"
    conclusion = {
        "task_id": task_id,
        "safe_execution_run_ref": "",
        "validation_ref": "",
        "reviewer_ref": "",
        "recovery_plan_ref": recovery_plan.artifact_id,
        "summary": "Execution failure captured with recovery plan; no recovery action was executed.",
        "final_status": status,
        "workspace_write_performed": False,
        "created_at": datetime.now(UTC).isoformat(),
    }
    return RecoveryResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-final_conclusion",
            stage_id=stage_id,
            name="final_conclusion",
            kind="final_conclusion",
            schema="final_conclusion",
            content=conclusion,
        )
    )


def _blocked(reason: str, next_action: str) -> RecoveryResult:
    return RecoveryResult(artifact=None, blocked_reason=reason, next_action=next_action)


def _next_steps(action: str) -> list[str]:
    if action == "retry_fixture_validation":
        return ["review timeout evidence", "retry fixture validation once", "escalate if retry fails"]
    if action == "block_and_revise_scope":
        return ["do not retry automatically", "revise approved scope", "request human review"]
    if action == "human_escalation":
        return ["stop automated recovery", "preserve fixture evidence", "request human rollback review"]
    return ["rollback fixture workspace", "inspect validation output", "request human review"]
