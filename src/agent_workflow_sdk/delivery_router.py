from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agent_workflow_sdk.core.models import Artifact
from agent_workflow_sdk.execution_plan import generate_execution_plan
from agent_workflow_sdk.sql_delivery import generate_sql_delivery_plan
from agent_workflow_sdk.task_classifier import TaskType, classify_task_type


@dataclass(frozen=True)
class DeliveryRouterResult:
    router_artifact: Artifact | None
    delivery_plan_artifact: Artifact | None
    target_delivery_artifact: Artifact | None
    blocked_reason: str = ""
    next_action: str = ""


def route_delivery_plan(
    *,
    task_id: str,
    stage_id: str,
    requirement_snapshot: Artifact | None,
    change_plan: Artifact | None,
    code_investigation: Artifact | None = None,
) -> DeliveryRouterResult:
    classification = classify_task_type(requirement_snapshot)
    task_type = classification["task_type"]
    if task_type == TaskType.UNKNOWN.value:
        return DeliveryRouterResult(
            router_artifact=None,
            delivery_plan_artifact=None,
            target_delivery_artifact=None,
            blocked_reason=classification["reason"],
            next_action="Provide a clearer requirement_snapshot before delivery routing.",
        )
    if change_plan is None and task_type in {TaskType.CODE_CHANGE.value, TaskType.SQL_DATA_FIX.value}:
        return DeliveryRouterResult(
            router_artifact=None,
            delivery_plan_artifact=None,
            target_delivery_artifact=None,
            blocked_reason="change_plan is required before delivery routing.",
            next_action="Generate change_plan before delivery_router.",
        )

    if task_type == TaskType.CODE_CHANGE.value:
        selected_delivery_type = "execution_plan"
        generated = generate_execution_plan(
            task_id=task_id,
            stage_id=stage_id,
            change_plan=change_plan,
        )
        if generated.artifact is None:
            return _blocked_from_generation(generated.blocked_reason, generated.next_action)
        target_artifact = generated.artifact
    elif task_type == TaskType.SQL_DATA_FIX.value:
        selected_delivery_type = "sql_delivery_plan"
        generated_sql = generate_sql_delivery_plan(
            task_id=task_id,
            stage_id=stage_id,
            requirement_snapshot=requirement_snapshot,
            code_investigation=code_investigation,
            change_plan=change_plan,
        )
        if generated_sql.artifact is None:
            return _blocked_from_generation(generated_sql.blocked_reason, generated_sql.next_action)
        target_artifact = generated_sql.artifact
    else:
        selected_delivery_type = "analysis_delivery_plan"
        target_artifact = _analysis_delivery_artifact(task_id, stage_id, requirement_snapshot)

    router_content: dict[str, Any] = {
        "task_id": task_id,
        "task_type": task_type,
        "selected_delivery_type": selected_delivery_type,
        "source_artifact": requirement_snapshot.artifact_id if requirement_snapshot else "",
        "target_delivery_artifact": target_artifact.artifact_id,
        "reason": classification["reason"],
        "confidence": classification["confidence"],
        "matched_keywords": classification.get("matched_keywords", []),
        "workspace_write_performed": False,
    }
    router_artifact = Artifact(
        task_id=task_id,
        artifact_id=f"{stage_id}-delivery_plan_router",
        stage_id=stage_id,
        name="delivery_plan_router",
        kind="delivery_plan_router",
        schema="delivery_plan_router",
        content=router_content,
    )
    delivery_content: dict[str, Any] = {
        "task_id": task_id,
        "task_type": task_type,
        "delivery_type": selected_delivery_type,
        "artifact_ref": target_artifact.artifact_id,
        "router_ref": router_artifact.artifact_id,
        "approval_required": _approval_required(selected_delivery_type),
        "workspace_write_allowed": False,
        "workspace_write_performed": False,
        "next_stage": "HumanApproval" if _approval_required(selected_delivery_type) else "done",
    }
    delivery_artifact = Artifact(
        task_id=task_id,
        artifact_id=f"{stage_id}-delivery_plan",
        stage_id=stage_id,
        name="delivery_plan",
        kind="delivery_plan",
        schema="delivery_plan",
        content=delivery_content,
    )
    return DeliveryRouterResult(
        router_artifact=router_artifact,
        delivery_plan_artifact=delivery_artifact,
        target_delivery_artifact=target_artifact,
    )


def _blocked_from_generation(reason: str, next_action: str) -> DeliveryRouterResult:
    return DeliveryRouterResult(
        router_artifact=None,
        delivery_plan_artifact=None,
        target_delivery_artifact=None,
        blocked_reason=reason,
        next_action=next_action,
    )


def _analysis_delivery_artifact(
    task_id: str,
    stage_id: str,
    requirement_snapshot: Artifact | None,
) -> Artifact:
    return Artifact(
        task_id=task_id,
        artifact_id=f"{stage_id}-analysis_delivery_plan",
        stage_id=stage_id,
        name="analysis_delivery_plan",
        kind="analysis_delivery_plan",
        schema="analysis_delivery_plan",
        content={
            "task_id": task_id,
            "requirement_ref": requirement_snapshot.artifact_id if requirement_snapshot else "",
            "analysis_scope": "Read-only analysis or documentation delivery.",
            "deliverables": [
                "Summarize findings from requirement and investigation artifacts.",
                "No execution plan is required unless the requirement changes to code or data work.",
            ],
            "execution_required": False,
            "workspace_write_allowed": False,
            "workspace_write_performed": False,
        },
    )


def _approval_required(delivery_type: str) -> bool:
    return delivery_type in {"execution_plan", "sql_delivery_plan"}
