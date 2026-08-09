from agent_workflow_sdk import Artifact
from agent_workflow_sdk.core.models import RunEvent
from agent_workflow_sdk.lifecycle_timeline import (
    format_lifecycle_timeline,
    generate_lifecycle_timeline,
)
from agent_workflow_sdk.task_report import generate_task_lifecycle_report


def _event(event_id: str, stage_id: str, event_type: str, created_at: str) -> RunEvent:
    return RunEvent(
        task_id="task",
        stage_id=stage_id,
        stage_run_id=f"{stage_id}-run",
        event_type=event_type,
        message=f"{stage_id} {event_type}",
        event_id=event_id,
        created_at=created_at,
    )


def _artifact(schema: str, content: dict | None = None) -> Artifact:
    return Artifact(
        task_id="task",
        artifact_id=f"{schema}-{schema}",
        stage_id=schema,
        name=schema,
        kind=schema,
        schema=schema,
        content=content or {"task_id": "task"},
    )


def test_success_flow_lifecycle_timeline():
    timeline = generate_lifecycle_timeline(
        task_id="task",
        events=[
            _event("1", "requirement_snapshot", "stage_completed", "2026-07-11T01:00:00+00:00"),
            _event("2", "safe_execution_run", "stage_started", "2026-07-11T01:02:00+00:00"),
            _event("3", "reviewer_report", "stage_completed", "2026-07-11T01:04:00+00:00"),
            _event("4", "final_conclusion", "stage_completed", "2026-07-11T01:05:00+00:00"),
        ],
    )

    assert timeline.content["events"][0]["event_type"] == "REQUIREMENT_CAPTURED"
    assert timeline.content["current_stage"] == "Final Conclusion"
    assert timeline.content["current_status"] == "SUCCESS"
    assert timeline.content["duration"]["seconds"] == 300
    assert "FINAL_CONCLUSION_CREATED" in format_lifecycle_timeline(timeline)


def test_failure_recovery_flow_lifecycle_timeline():
    timeline = generate_lifecycle_timeline(
        task_id="task",
        events=[
            _event("1", "safe_execution_run", "stage_started", "2026-07-11T01:00:00+00:00"),
            _event("2", "execution_failure_report", "stage_failed", "2026-07-11T01:00:30+00:00"),
            _event("3", "recovery_plan", "stage_completed", "2026-07-11T01:01:00+00:00"),
        ],
    )

    assert [event["event_type"] for event in timeline.content["events"]] == [
        "EXECUTION_STARTED",
        "EXECUTION_FAILED",
        "RECOVERY_CREATED",
    ]
    assert timeline.content["current_status"] == "FAILED_HUMAN_REQUIRED"


def test_missing_events_fallbacks_to_artifacts():
    timeline = generate_lifecycle_timeline(
        task_id="task",
        artifacts=[
            _artifact("approval_request"),
            _artifact("final_conclusion", {"final_status": "SUCCESS"}),
        ],
    )

    assert len(timeline.content["events"]) == 2
    assert timeline.content["events"][0]["metadata"]["source"] == "artifact_fallback"
    report = generate_task_lifecycle_report(
        task_id="task",
        artifacts=[_artifact("final_conclusion", {"final_status": "SUCCESS"}), timeline],
        lifecycle_timeline=timeline,
    )
    assert report.content["timeline_summary"]
    assert report.content["lifecycle_status"] == "SUCCESS"


def test_out_of_order_events_are_sorted():
    timeline = generate_lifecycle_timeline(
        task_id="task",
        events=[
            _event("late", "final_conclusion", "stage_completed", "2026-07-11T01:02:00+00:00"),
            _event("early", "requirement_snapshot", "stage_completed", "2026-07-11T01:00:00+00:00"),
        ],
    )

    assert [event["event_id"] for event in timeline.content["events"]] == ["early", "late"]


def test_duplicate_events_are_deduped():
    duplicated = _event("same", "validation_report", "stage_completed", "2026-07-11T01:00:00+00:00")
    timeline = generate_lifecycle_timeline(
        task_id="task",
        events=[duplicated, duplicated],
    )

    assert len(timeline.content["events"]) == 1


def test_native_lifecycle_event_type_wins_over_mapping():
    timeline = generate_lifecycle_timeline(
        task_id="task",
        events=[
            {
                "event_id": "native",
                "task_id": "task",
                "stage_id": "validation_report",
                "event_type": "stage_completed",
                "lifecycle_event_type": "VALIDATION_FAILED",
                "domain_stage": "validation",
                "created_at": "2026-07-11T01:00:00+00:00",
                "message": "validation failed",
            }
        ],
    )

    assert timeline.content["events"][0]["event_type"] == "VALIDATION_FAILED"
    assert timeline.content["events"][0]["metadata"]["domain_stage"] == "validation"
