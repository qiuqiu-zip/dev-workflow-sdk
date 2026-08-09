from __future__ import annotations

from agent_workflow_sdk.core.models import (
    Artifact,
    RunEvent,
    TaskCheckpoint,
    TaskSession,
)


class ExecutionReplayBuilder:
    def build_dict(
        self,
        task: TaskSession,
        events: list[RunEvent] | None = None,
        artifacts: list[Artifact] | None = None,
        checkpoint: TaskCheckpoint | None = None,
    ) -> dict:
        events = events or []
        artifacts = artifacts or []
        acceptance_events = [
            event.to_dict()
            for event in events
            if event.event_type.startswith("acceptance_")
        ]
        return {
            "task_id": task.task_id,
            "status": task.status.value,
            "current_stage": task.current_stage,
            "ordering": "event read order; created_at is included when present",
            "checkpoint": checkpoint.to_dict() if checkpoint else None,
            "stage_runs": [run.to_dict() for run in task.stage_runs],
            "artifacts": [artifact.to_dict() for artifact in artifacts],
            "acceptance_events": acceptance_events,
            "timeline": [
                {
                    "order": index + 1,
                    "created_at": event.created_at,
                    "event_type": event.event_type,
                    "stage_id": event.stage_id,
                    "stage_run_id": event.stage_run_id,
                    "message": event.message,
                    "metadata": event.metadata,
                }
                for index, event in enumerate(events)
            ],
        }

    def build_markdown(
        self,
        task: TaskSession,
        events: list[RunEvent] | None = None,
        artifacts: list[Artifact] | None = None,
        checkpoint: TaskCheckpoint | None = None,
    ) -> str:
        replay = self.build_dict(
            task,
            events=events,
            artifacts=artifacts,
            checkpoint=checkpoint,
        )
        lines = [
            f"# Replay {replay['task_id']}",
            "",
            f"- Status: {replay['status']}",
            f"- Current stage: {replay['current_stage']}",
            f"- Ordering: {replay['ordering']}",
        ]
        if replay["checkpoint"]:
            checkpoint_info = replay["checkpoint"]
            lines.extend(
                [
                    "",
                    "## Checkpoint",
                    f"- Current stage: {checkpoint_info['current_stage']}",
                    f"- Status: {checkpoint_info['status']}",
                    f"- Stage run count: {checkpoint_info['stage_run_count']}",
                ]
            )
        if replay["acceptance_events"]:
            lines.extend(["", "## Acceptance Events"])
            for event in replay["acceptance_events"]:
                status = event["metadata"].get("status", "")
                revision_round = event["metadata"].get("revision_round")
                max_revision_rounds = event["metadata"].get("max_revision_rounds")
                limit_exceeded = event["metadata"].get("revision_limit_exceeded")
                contract_id = event["metadata"].get("contract_id")
                details = []
                if contract_id:
                    details.append(f"contract={contract_id}")
                if revision_round is not None:
                    limit = (
                        "unlimited"
                        if max_revision_rounds is None
                        else str(max_revision_rounds)
                    )
                    details.append(f"round={revision_round}/{limit}")
                if limit_exceeded:
                    details.append("limit_exceeded=true")
                suffix = f" ({', '.join(details)})" if details else ""
                lines.append(
                    f"- {event['event_type']} {event['stage_id']} {status}{suffix}".rstrip()
                )
        lines.extend(["", "## Timeline"])
        if not replay["timeline"]:
            lines.append("- No events recorded")
        for item in replay["timeline"]:
            lines.append(
                f"- {item['order']}. {item['event_type']} "
                f"{item['stage_id']} ({item['message']})"
            )
        return "\n".join(lines)
