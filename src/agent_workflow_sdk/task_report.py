from __future__ import annotations

from datetime import UTC, datetime
from typing import Iterable

from agent_workflow_sdk.core.models import Artifact


STAGE_LABELS = {
    "requirement_snapshot": "Requirement Analysis",
    "context_memory": "Context Memory",
    "code_investigation": "Code Investigation",
    "change_plan": "Change Plan",
    "delivery_plan": "Delivery Plan",
    "approval_request": "Human Approval",
    "human_approval_record": "Human Approval Record",
    "approval_decision": "Approval Decision",
    "execution_gate": "Execution Gate",
    "safe_workspace_write": "Safe Workspace Write",
    "safe_execution_run": "Safe Execution",
    "local_validation_result": "Validation",
    "validation_report": "Validation",
    "rollback_verification": "Rollback Verification",
    "reviewer_report": "Reviewer",
    "execution_failure_report": "Failure Report",
    "recovery_plan": "Recovery Plan",
    "final_safe_conclusion": "Final Conclusion",
    "final_conclusion": "Final Conclusion",
}


def generate_task_lifecycle_report(
    *,
    task_id: str,
    artifacts: Iterable[Artifact],
    lifecycle_timeline: Artifact | None = None,
) -> Artifact:
    artifact_list = list(artifacts)
    by_schema = {artifact.schema: artifact for artifact in artifact_list}
    timeline = lifecycle_timeline or by_schema.get("lifecycle_timeline")
    available = sorted({artifact.schema for artifact in artifact_list})
    completed = [STAGE_LABELS[schema] for schema in STAGE_LABELS if schema in by_schema]
    current_stage = _timeline_current_stage(timeline) or _current_stage(by_schema)
    status = _timeline_current_status(timeline) or _lifecycle_status(by_schema)
    blocker = _blocker(by_schema)
    next_actions = _next_actions(status, by_schema)
    failure_summary = _failure_summary(by_schema)
    recovery_status = _recovery_status(by_schema)
    report = {
        "task_id": task_id,
        "current_stage": current_stage,
        "lifecycle_status": status,
        "progress_summary": _progress_summary(status, completed),
        "completed_stages": completed,
        "pending_stages": _pending_stages(completed),
        "artifacts_available": available,
        "current_blocker": blocker,
        "failure_summary": failure_summary,
        "recovery_status": recovery_status,
        "next_actions": next_actions,
        "safety_summary": {
            "workspace_write_triggered": False,
            "report_only": True,
            "production_connected": False,
            "credentials_read": False,
        },
        "timeline_summary": _timeline_field(timeline, "timeline_summary", ""),
        "last_event": _timeline_field(timeline, "last_event", {}),
        "duration": _timeline_field(timeline, "duration", {}),
        "stage_history": _timeline_field(timeline, "stage_history", []),
        "generated_at": datetime.now(UTC).isoformat(),
    }
    return Artifact(
        task_id=task_id,
        artifact_id="task_lifecycle_report-task_lifecycle_report",
        stage_id="task_lifecycle_report",
        name="task_lifecycle_report",
        kind="task_lifecycle_report",
        schema="task_lifecycle_report",
        content=report,
    )


def format_task_summary(report: Artifact) -> str:
    content = report.content
    lines = [
        "Task:",
        str(content.get("task_id", "")),
        "",
        "Status:",
        str(content.get("lifecycle_status", "")),
        "",
        "Completed:",
    ]
    completed = content.get("completed_stages") or []
    lines.extend(f"- {item}" for item in completed)
    lines.extend(
        [
            "",
            "Current:",
            str(content.get("current_stage", "")),
            "",
            "Blocker:",
            str(content.get("current_blocker") or "(none)"),
            "",
            "Next:",
        ]
    )
    lines.extend(f"- {item}" for item in content.get("next_actions") or [])
    return "\n".join(lines)


def _current_stage(by_schema: dict[str, Artifact]) -> str:
    for schema in reversed(list(STAGE_LABELS)):
        if schema in by_schema:
            return STAGE_LABELS[schema]
    return "Not Started"


def _lifecycle_status(by_schema: dict[str, Artifact]) -> str:
    final = by_schema.get("final_conclusion") or by_schema.get("final_safe_conclusion")
    if final is not None:
        final_status = str(final.content.get("final_status") or "")
        if final_status in {"PASS", "FIXTURE_EXECUTION_SUCCESS", "SIMULATION_COMPLETE", "SUCCESS"}:
            return "SUCCESS"
        if final_status in {"BLOCKED_HUMAN_REQUIRED", "FAILED_HUMAN_REQUIRED"}:
            return "FAILED_HUMAN_REQUIRED"
        if final_status in {"FAILED_RECOVERABLE"}:
            return "RECOVERING"
    if "recovery_plan" in by_schema:
        plan = by_schema["recovery_plan"].content
        return "RECOVERING" if plan.get("retry_allowed") else "FAILED_HUMAN_REQUIRED"
    if "execution_failure_report" in by_schema:
        return "FAILED"
    if "reviewer_report" in by_schema:
        return "REVIEWING"
    if "validation_report" in by_schema or "local_validation_result" in by_schema:
        return "VALIDATING"
    if "safe_execution_run" in by_schema or "safe_workspace_write" in by_schema:
        return "EXECUTING"
    if "execution_gate" in by_schema:
        return "READY_FOR_EXECUTION"
    if "approval_request" in by_schema and "approval_decision" not in by_schema:
        return "WAITING_APPROVAL"
    if by_schema:
        return "RUNNING"
    return "BLOCKED"


def _blocker(by_schema: dict[str, Artifact]) -> str:
    if "execution_failure_report" in by_schema:
        failure = by_schema["execution_failure_report"].content
        return str(failure.get("error_message") or failure.get("failure_type") or "")
    if "approval_request" in by_schema and "approval_decision" not in by_schema:
        return "Waiting for approval decision"
    if not by_schema:
        return "No artifacts available"
    return ""


def _next_actions(status: str, by_schema: dict[str, Artifact]) -> list[str]:
    if status == "WAITING_APPROVAL":
        return ["Approve scope or reject"]
    if status in {"FAILED", "FAILED_HUMAN_REQUIRED"}:
        return ["Review failure report", "Review recovery plan", "Human action required"]
    if status == "RECOVERING":
        return ["Review retry policy", "Run only fixture retry if explicitly approved"]
    if status == "SUCCESS":
        return ["Review final conclusion"]
    if status == "READY_FOR_EXECUTION":
        return ["Generate safe execution run"]
    if not by_schema:
        return ["Generate requirement artifacts first"]
    return ["Continue workflow"]


def _failure_summary(by_schema: dict[str, Artifact]) -> str:
    failure = by_schema.get("execution_failure_report")
    if failure is None:
        return ""
    content = failure.content
    return f"{content.get('failure_type')}: {content.get('error_message')}"


def _recovery_status(by_schema: dict[str, Artifact]) -> str:
    plan = by_schema.get("recovery_plan")
    if plan is None:
        return ""
    content = plan.content
    return f"{content.get('recommended_action')} retry_allowed={str(content.get('retry_allowed')).lower()}"


def _progress_summary(status: str, completed: list[str]) -> str:
    return f"{status}; {len(completed)} lifecycle stages have artifacts."


def _pending_stages(completed: list[str]) -> list[str]:
    return [label for label in STAGE_LABELS.values() if label not in completed]


def _timeline_current_stage(timeline: Artifact | None) -> str:
    if timeline is None:
        return ""
    return str(timeline.content.get("current_stage") or "")


def _timeline_current_status(timeline: Artifact | None) -> str:
    if timeline is None:
        return ""
    status = str(timeline.content.get("current_status") or "")
    return status if status != "READY_FOR_APPROVAL" else "RUNNING"


def _timeline_field(timeline: Artifact | None, field: str, default):
    if timeline is None:
        return default
    return timeline.content.get(field, default)
