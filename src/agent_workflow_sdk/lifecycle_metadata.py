from __future__ import annotations

from typing import Any


EVENT_BY_PHASE_KEY = {
    "stage_started": "lifecycle_event_start",
    "stage_completed": "lifecycle_event_complete",
    "stage_needs_human": "lifecycle_event_needs_human",
    "stage_failed": "lifecycle_event_failed",
    "terminal": "lifecycle_event_terminal",
}


def lifecycle_metadata_override(
    stage_metadata: dict[str, Any] | None,
    event_type: str,
) -> dict[str, str]:
    if not isinstance(stage_metadata, dict):
        return {}
    result: dict[str, str] = {}
    event_key = EVENT_BY_PHASE_KEY.get(event_type)
    event_value = stage_metadata.get(event_key) if event_key else None
    if isinstance(event_value, str) and event_value:
        result["lifecycle_event_type"] = event_value
        result["lifecycle_source"] = "workflow_metadata"
    domain_stage = stage_metadata.get("domain_stage")
    if isinstance(domain_stage, str) and domain_stage:
        result["domain_stage"] = domain_stage
    summary = stage_metadata.get("summary_template")
    if isinstance(summary, str) and summary:
        result["lifecycle_summary"] = summary
    return result


def validate_lifecycle_metadata(stage_id: str, stage_metadata: Any) -> None:
    if stage_metadata is None:
        return
    if not isinstance(stage_metadata, dict):
        raise ValueError(f"stage {stage_id!r} metadata must be a dict")
    for key in [*EVENT_BY_PHASE_KEY.values(), "domain_stage", "summary_template"]:
        value = stage_metadata.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"stage {stage_id!r} metadata {key!r} must be a non-empty string")
