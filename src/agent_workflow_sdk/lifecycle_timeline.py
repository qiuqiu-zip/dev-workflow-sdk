from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Iterable

from agent_workflow_sdk.core.models import Artifact, RunEvent
from agent_workflow_sdk.lifecycle_events import lifecycle_event_for_stage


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


STAGE_EVENT_TYPES = {
    "requirement_snapshot": "REQUIREMENT_CAPTURED",
    "context_memory": "CONTEXT_MEMORY_READY",
    "code_investigation": "CODE_INVESTIGATION_COMPLETED",
    "change_plan": "CHANGE_PLAN_CREATED",
    "delivery_router": "DELIVERY_PLAN_CREATED",
    "delivery_plan": "DELIVERY_PLAN_CREATED",
    "approval_request": "APPROVAL_WAITING",
    "human_approval": "APPROVAL_WAITING",
    "human_approval_record": "APPROVAL_WAITING",
    "approval_decision": "APPROVAL_APPROVED",
    "execution_gate": "APPROVAL_APPROVED",
    "safe_workspace_write": "EXECUTION_COMPLETED",
    "safe_execution_run": "EXECUTION_STARTED",
    "local_validation_result": "VALIDATION_COMPLETED",
    "validation_report": "VALIDATION_COMPLETED",
    "rollback_verification": "ROLLBACK_COMPLETED",
    "reviewer_report": "REVIEW_COMPLETED",
    "execution_failure_report": "EXECUTION_FAILED",
    "recovery_plan": "RECOVERY_CREATED",
    "final_safe_conclusion": "FINAL_CONCLUSION_CREATED",
    "final_conclusion": "FINAL_CONCLUSION_CREATED",
}

STATUS_BY_EVENT_TYPE = {
    "REQUIREMENT_CAPTURED": "RUNNING",
    "CODE_INVESTIGATION_COMPLETED": "RUNNING",
    "CHANGE_PLAN_CREATED": "RUNNING",
    "DELIVERY_PLAN_CREATED": "READY_FOR_APPROVAL",
    "APPROVAL_WAITING": "WAITING_APPROVAL",
    "APPROVAL_APPROVED": "READY_FOR_EXECUTION",
    "EXECUTION_GATE_CREATED": "READY_FOR_EXECUTION",
    "EXECUTION_STARTED": "EXECUTING",
    "EXECUTION_COMPLETED": "EXECUTING",
    "VALIDATION_COMPLETED": "VALIDATING",
    "VALIDATION_FAILED": "FAILED",
    "VALIDATION_STARTED": "VALIDATING",
    "ROLLBACK_COMPLETED": "VALIDATING",
    "REVIEW_STARTED": "REVIEWING",
    "REVIEW_COMPLETED": "REVIEWING",
    "FINAL_CONCLUSION_CREATED": "SUCCESS",
    "EXECUTION_FAILED": "FAILED",
    "RECOVERY_CREATED": "FAILED_HUMAN_REQUIRED",
}


def generate_lifecycle_timeline(
    *,
    task_id: str,
    events: Iterable[RunEvent | dict[str, Any]] = (),
    artifacts: Iterable[Artifact] = (),
) -> Artifact:
    normalized = _normalize_events(task_id, events)
    if not normalized:
        normalized = _events_from_artifacts(task_id, list(artifacts))
    timeline_start = normalized[0]["timestamp"] if normalized else ""
    timeline_end = normalized[-1]["timestamp"] if normalized else ""
    current = normalized[-1] if normalized else {}
    content = {
        "task_id": task_id,
        "events": normalized,
        "timeline_start": timeline_start,
        "timeline_end": timeline_end,
        "current_stage": current.get("stage", "Not Started"),
        "current_status": current.get("status", "BLOCKED"),
        "timeline_summary": _timeline_summary(normalized),
        "last_event": current,
        "duration": _duration_summary(timeline_start, timeline_end),
        "stage_history": _stage_history(normalized),
        "generated_at": datetime.now(UTC).isoformat(),
    }
    return Artifact(
        task_id=task_id,
        artifact_id="lifecycle_timeline-lifecycle_timeline",
        stage_id="lifecycle_timeline",
        name="lifecycle_timeline",
        kind="lifecycle_timeline",
        schema="lifecycle_timeline",
        content=content,
    )


def format_lifecycle_timeline(timeline: Artifact) -> str:
    content = timeline.content
    lines = [
        "Task:",
        str(content.get("task_id", "")),
        "",
        "Timeline:",
    ]
    events = content.get("events") or []
    if events:
        for event in events:
            timestamp = _display_time(str(event.get("timestamp") or ""))
            lines.append(
                f"- {timestamp} {event.get('event_type', '')}: "
                f"{event.get('summary') or event.get('stage') or ''}"
            )
    else:
        lines.append("- (no events)")
    lines.extend(
        [
            "",
            "Current:",
            str(content.get("current_status", "")),
            "",
            "Stage Durations:",
        ]
    )
    for item in content.get("stage_history") or []:
        lines.append(
            f"- {item.get('stage', '')}: {item.get('duration', 'unknown')}"
        )
    lines.extend(["", "Total Duration:", str((content.get("duration") or {}).get("human", "unknown"))])
    return "\n".join(lines)


def _normalize_events(
    task_id: str,
    events: Iterable[RunEvent | dict[str, Any]],
) -> list[dict[str, Any]]:
    seen: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(events):
        data = raw.to_dict() if isinstance(raw, RunEvent) else dict(raw)
        event_id = str(data.get("event_id") or f"event-{index}")
        if event_id in seen:
            continue
        seen.add(event_id)
        stage = str(data.get("stage") or data.get("stage_id") or "")
        metadata = dict(data.get("metadata") or {})
        event_type = _lifecycle_event_type(data, stage, str(data.get("event_type") or ""), metadata)
        timestamp = str(data.get("timestamp") or data.get("created_at") or "")
        status = str(data.get("status") or metadata.get("status") or _status_for(event_type))
        domain_stage = str(data.get("domain_stage") or metadata.get("domain_stage") or "")
        lifecycle_source = str(
            data.get("lifecycle_source")
            or metadata.get("lifecycle_source")
            or ("workflow_metadata" if metadata.get("lifecycle_event_type") else "default_mapper")
        )
        normalized.append(
            {
                "_source_index": index,
                "event_id": event_id,
                "timestamp": timestamp,
                "event_type": event_type,
                "stage": _stage_label(stage),
                "status": status,
                "artifact_ref": str(data.get("artifact_ref") or metadata.get("artifact_ref") or ""),
                "summary": str(data.get("summary") or data.get("message") or event_type),
                "metadata": {
                    **metadata,
                    "domain_stage": domain_stage,
                    "lifecycle_source": lifecycle_source,
                },
            }
        )
    sorted_events = sorted(
        normalized,
        key=lambda item: (_parse_time(str(item["timestamp"])), int(item["_source_index"])),
    )
    for item in sorted_events:
        item.pop("_source_index", None)
    return sorted_events


def _events_from_artifacts(task_id: str, artifacts: list[Artifact]) -> list[dict[str, Any]]:
    by_schema = {artifact.schema: artifact for artifact in artifacts}
    events: list[dict[str, Any]] = []
    synthetic_index = 0
    for schema in STAGE_LABELS:
        artifact = by_schema.get(schema)
        if artifact is None:
            continue
        timestamp = f"1970-01-01T00:00:{synthetic_index:02d}+00:00"
        event_type = STAGE_EVENT_TYPES.get(schema, f"{schema.upper()}_CREATED")
        events.append(
            {
                "event_id": f"artifact-{artifact.artifact_id}",
                "timestamp": timestamp,
                "event_type": event_type,
                "stage": _stage_label(schema),
                "status": _artifact_status(artifact, event_type),
                "artifact_ref": artifact.artifact_id,
                "summary": f"{_stage_label(schema)} artifact available",
                "metadata": {"source": "artifact_fallback", "schema": schema},
            }
        )
        synthetic_index += 1
    return sorted(events, key=lambda item: (_parse_time(str(item["timestamp"])), item["event_id"]))


def _lifecycle_event_type(
    data: dict[str, Any],
    stage: str,
    event_type: str,
    metadata: dict[str, Any],
) -> str:
    explicit = data.get("lifecycle_event_type") or metadata.get("lifecycle_event_type")
    if explicit:
        return str(explicit)
    if event_type in STATUS_BY_EVENT_TYPE:
        return event_type
    if event_type in {"stage_failed", "runner_error"}:
        return "EXECUTION_FAILED"
    if event_type == "stage_needs_human":
        return "APPROVAL_WAITING"
    if event_type == "stage_started" and stage == "safe_execution_run":
        return "EXECUTION_STARTED"
    if event_type in {"stage_completed", "terminal", "transition", "stage_started"}:
        if event_type in {"stage_completed", "stage_started"}:
            return lifecycle_event_for_stage(stage, event_type, metadata)[0]
        return STAGE_EVENT_TYPES.get(stage, event_type.upper())
    return STAGE_EVENT_TYPES.get(stage, event_type.upper() or "WORKFLOW_EVENT")


def _status_for(event_type: str) -> str:
    return STATUS_BY_EVENT_TYPE.get(event_type, "RUNNING")


def _artifact_status(artifact: Artifact, event_type: str) -> str:
    if artifact.schema in {"final_conclusion", "final_safe_conclusion"}:
        final_status = str(artifact.content.get("final_status") or "")
        if final_status in {"BLOCKED_HUMAN_REQUIRED", "FAILED_HUMAN_REQUIRED", "FAILED_RECOVERABLE", "FAILED"}:
            return final_status
        if final_status in {"PASS", "FIXTURE_EXECUTION_SUCCESS", "SIMULATION_COMPLETE", "SUCCESS"}:
            return "SUCCESS"
    if artifact.schema == "execution_failure_report":
        return "FAILED"
    if artifact.schema == "recovery_plan":
        return "FAILED_HUMAN_REQUIRED"
    return _status_for(event_type)


def _stage_label(stage: str) -> str:
    return STAGE_LABELS.get(stage, stage.replace("_", " ").title() if stage else "Workflow")


def _timeline_summary(events: list[dict[str, Any]]) -> str:
    if not events:
        return "No lifecycle events are available."
    return f"{len(events)} lifecycle events from {events[0]['event_type']} to {events[-1]['event_type']}."


def _stage_history(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    history = []
    for index, event in enumerate(events):
        start = str(event.get("timestamp") or "")
        end = str(events[index + 1].get("timestamp") or "") if index + 1 < len(events) else start
        history.append(
            {
                "stage": event.get("stage", ""),
                "status": event.get("status", ""),
                "started_at": start,
                "ended_at": end,
                "duration": _duration_summary(start, end)["human"],
            }
        )
    return history


def _duration_summary(start: str, end: str) -> dict[str, Any]:
    start_dt = _parse_time(start)
    end_dt = _parse_time(end)
    if start_dt == datetime.max.replace(tzinfo=UTC) or end_dt == datetime.max.replace(tzinfo=UTC):
        return {"seconds": None, "human": "unknown"}
    seconds = max(0, int((end_dt - start_dt).total_seconds()))
    return {"seconds": seconds, "human": _human_duration(seconds)}


def _human_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    minutes, rem = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {rem}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def _display_time(timestamp: str) -> str:
    parsed = _parse_time(timestamp)
    if parsed == datetime.max.replace(tzinfo=UTC):
        return timestamp or "unknown"
    return parsed.strftime("%H:%M:%S")


def _parse_time(value: str) -> datetime:
    if not value:
        return datetime.max.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.max.replace(tzinfo=UTC)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed
