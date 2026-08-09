from __future__ import annotations

from typing import Any


DOMAIN_STAGE_BY_STAGE_ID = {
    "requirement_snapshot": "requirement",
    "plan": "planning",
    "plan_changes": "planning",
    "investigate": "investigation",
    "code_investigation": "investigation",
    "change_plan": "planning",
    "delivery_router": "delivery",
    "approval_request": "approval",
    "human_approval": "approval",
    "approval_decision": "approval",
    "execution_gate": "execution_gate",
    "safe_execution_run": "execution",
    "execute": "execution",
    "validation_report": "validation",
    "rollback_verification": "rollback",
    "review": "review",
    "reviewer_report": "review",
    "execution_failure_report": "failure",
    "recovery_plan": "recovery",
    "final_conclusion": "final_conclusion",
}


COMPLETED_LIFECYCLE_BY_STAGE_ID = {
    "requirement_snapshot": "REQUIREMENT_CAPTURED",
    "investigate": "CODE_INVESTIGATION_COMPLETED",
    "code_investigation": "CODE_INVESTIGATION_COMPLETED",
    "plan_changes": "CHANGE_PLAN_CREATED",
    "change_plan": "CHANGE_PLAN_CREATED",
    "delivery_router": "DELIVERY_PLAN_CREATED",
    "approval_request": "APPROVAL_REQUEST_CREATED",
    "human_approval": "APPROVAL_APPROVED",
    "approval_decision": "APPROVAL_APPROVED",
    "execution_gate": "EXECUTION_GATE_CREATED",
    "safe_execution_run": "EXECUTION_COMPLETED",
    "execute": "EXECUTION_COMPLETED",
    "validation_report": "VALIDATION_COMPLETED",
    "rollback_verification": "ROLLBACK_COMPLETED",
    "review": "REVIEW_COMPLETED",
    "reviewer_report": "REVIEW_COMPLETED",
    "execution_failure_report": "EXECUTION_FAILED",
    "recovery_plan": "RECOVERY_CREATED",
    "final_conclusion": "FINAL_CONCLUSION_CREATED",
}


STARTED_LIFECYCLE_BY_STAGE_ID = {
    "investigate": "CODE_INVESTIGATION_STARTED",
    "code_investigation": "CODE_INVESTIGATION_STARTED",
    "safe_execution_run": "EXECUTION_STARTED",
    "execute": "EXECUTION_STARTED",
    "validation_report": "VALIDATION_STARTED",
    "review": "REVIEW_STARTED",
    "reviewer_report": "REVIEW_STARTED",
}


def lifecycle_event_for_stage(
    stage_id: str,
    event_type: str,
    metadata: dict[str, Any] | None = None,
) -> tuple[str, str]:
    metadata = metadata or {}
    if metadata.get("lifecycle_event_type"):
        return str(metadata["lifecycle_event_type"]), _domain_stage(stage_id, metadata)
    if event_type == "stage_started":
        return (
            STARTED_LIFECYCLE_BY_STAGE_ID.get(stage_id, f"{stage_id.upper()}_STARTED"),
            _domain_stage(stage_id, metadata),
        )
    if event_type == "stage_needs_human":
        return "APPROVAL_WAITING", _domain_stage(stage_id, metadata)
    if event_type in {"stage_failed", "runner_error"}:
        if stage_id == "validation_report":
            return "VALIDATION_FAILED", _domain_stage(stage_id, metadata)
        return "EXECUTION_FAILED", _domain_stage(stage_id, metadata)
    if event_type == "stage_completed":
        return (
            COMPLETED_LIFECYCLE_BY_STAGE_ID.get(stage_id, f"{stage_id.upper()}_COMPLETED"),
            _domain_stage(stage_id, metadata),
        )
    if event_type == "terminal":
        return "FINAL_CONCLUSION_CREATED", _domain_stage(stage_id, metadata)
    return event_type.upper(), _domain_stage(stage_id, metadata)


def _domain_stage(stage_id: str, metadata: dict[str, Any]) -> str:
    return str(metadata.get("domain_stage") or DOMAIN_STAGE_BY_STAGE_ID.get(stage_id) or stage_id)
