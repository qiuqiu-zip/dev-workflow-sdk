from __future__ import annotations

from agent_workflow_sdk.core.models import (
    Artifact,
    RunEvent,
    TaskCheckpoint,
    TaskSession,
)


class RunReportBuilder:
    def build_dict(
        self,
        task: TaskSession,
        artifacts: list[Artifact] | None = None,
        events: list[RunEvent] | None = None,
        checkpoint: TaskCheckpoint | None = None,
        title: str | None = None,
    ) -> dict:
        artifacts = artifacts or []
        events = events or []
        failed_stage_runs = [
            run.to_dict() for run in task.stage_runs if run.status.value != "success"
        ]
        stage_status_counts = {
            "success": sum(1 for run in task.stage_runs if run.status.value == "success"),
            "failed": sum(1 for run in task.stage_runs if run.status.value == "failed"),
            "needs_human": sum(
                1 for run in task.stage_runs if run.status.value == "needs_human"
            ),
        }
        artifact_schema_counts: dict[str, int] = {}
        for artifact in artifacts:
            if artifact.schema:
                artifact_schema_counts[artifact.schema] = (
                    artifact_schema_counts.get(artifact.schema, 0) + 1
                )
        acceptance_results = [
            artifact
            for artifact in artifacts
            if artifact.schema == "acceptance_result"
            or artifact.name == "acceptance_result"
        ]
        acceptance_status_counts = {
            "accepted": 0,
            "needs_revision": 0,
            "rejected": 0,
            "needs_human": 0,
        }
        for artifact in acceptance_results:
            status = artifact.content.get("status")
            if status in acceptance_status_counts:
                acceptance_status_counts[status] += 1
        revision_requests = [
            artifact
            for artifact in artifacts
            if artifact.schema == "revision_request"
            or artifact.name == "revision_request"
        ]
        acceptance_events = [
            event
            for event in events
            if event.event_type.startswith("acceptance_")
        ]
        revision_rounds = [
            {
                "stage_id": event.stage_id,
                "event_type": event.event_type,
                "contract_id": event.metadata.get("contract_id"),
                "revision_round": event.metadata.get("revision_round"),
                "max_revision_rounds": event.metadata.get("max_revision_rounds"),
                "revision_limit_exceeded": bool(
                    event.metadata.get("revision_limit_exceeded")
                ),
                "next_stage": event.metadata.get("next_stage"),
            }
            for event in acceptance_events
            if "revision_round" in event.metadata
        ]
        contract_summaries: dict[str, dict] = {}
        for artifact in acceptance_results + revision_requests:
            contract_id = artifact.content.get("contract_id")
            if isinstance(contract_id, str) and contract_id:
                contract_summaries.setdefault(contract_id, {"contract_id": contract_id})
        for event in acceptance_events:
            contract_id = event.metadata.get("contract_id")
            if not isinstance(contract_id, str) or not contract_id:
                continue
            summary = contract_summaries.setdefault(
                contract_id,
                {"contract_id": contract_id},
            )
            for field in ("requester_role", "supplier_role", "acceptor_role"):
                if field in event.metadata:
                    summary[field] = event.metadata[field]
            if "revision_round" in event.metadata:
                summary["latest_revision_round"] = event.metadata["revision_round"]
        return {
            "task_id": task.task_id,
            "title": title or task.metadata.get("title") or task.task_id,
            "status": task.status.value,
            "current_stage": task.current_stage,
            "checkpoint": checkpoint.to_dict() if checkpoint is not None else None,
            "stage_runs": [run.to_dict() for run in task.stage_runs],
            "stage_status_counts": stage_status_counts,
            "failed_stage_runs": failed_stage_runs,
            "artifacts": [artifact.to_dict() for artifact in artifacts],
            "artifact_schemas": [
                {
                    "artifact_id": artifact.artifact_id,
                    "name": artifact.name,
                    "schema": artifact.schema,
                }
                for artifact in artifacts
            ],
            "artifact_schema_counts": artifact_schema_counts,
            "acceptance": {
                "results": [artifact.to_dict() for artifact in acceptance_results],
                "status_counts": acceptance_status_counts,
                "revision_requests": [
                    artifact.to_dict() for artifact in revision_requests
                ],
                "revision_rounds": revision_rounds,
                "revision_limit_exceeded": sum(
                    1 for item in revision_rounds if item["revision_limit_exceeded"]
                ),
                "contracts": list(contract_summaries.values()),
            },
            "event_count": len(events),
            "events": [event.to_dict() for event in events],
            "key_events": [event.to_dict() for event in events[-10:]],
        }

    def build_markdown(
        self,
        task: TaskSession,
        artifacts: list[Artifact] | None = None,
        events: list[RunEvent] | None = None,
        checkpoint: TaskCheckpoint | None = None,
        title: str | None = None,
    ) -> str:
        report = self.build_dict(
            task,
            artifacts=artifacts,
            events=events,
            checkpoint=checkpoint,
            title=title,
        )
        lines = [
            f"# {report['title']}",
            "",
            f"- Task: {report['task_id']}",
            f"- Status: {report['status']}",
            f"- Current stage: {report['current_stage']}",
            f"- Stage runs: {len(report['stage_runs'])}",
            f"- Stage successes: {report['stage_status_counts']['success']}",
            f"- Stage failures: {report['stage_status_counts']['failed']}",
            f"- Stage needs human: {report['stage_status_counts']['needs_human']}",
            f"- Artifacts: {len(report['artifacts'])}",
            f"- Events: {report['event_count']}",
        ]
        if report["checkpoint"]:
            checkpoint_info = report["checkpoint"]
            lines.extend(
                [
                    "",
                    "## Checkpoint",
                    f"- Current stage: {checkpoint_info['current_stage']}",
                    f"- Status: {checkpoint_info['status']}",
                    f"- Stage run count: {checkpoint_info['stage_run_count']}",
                    f"- Last stage run: {checkpoint_info['last_stage_run_id']}",
                ]
            )
        if report["failed_stage_runs"]:
            lines.extend(["", "## Failed Stages"])
            for run in report["failed_stage_runs"]:
                message = run["metadata"].get("message", "")
                failure_type = run["metadata"].get("failure_type", "")
                suffix = f" ({failure_type})" if failure_type else ""
                lines.append(f"- {run['stage_id']}: {run['status']}{suffix} {message}".rstrip())
                runner_error = run["metadata"].get("runner_error")
                if runner_error:
                    lines.append(f"  - Runner error: {runner_error.get('message', '')}")
        artifact_schemas = [
            item for item in report["artifact_schemas"] if item.get("schema")
        ]
        if artifact_schemas:
            lines.extend(["", "## Artifact Schemas"])
            for item in artifact_schemas:
                lines.append(f"- {item['artifact_id']}: {item['schema']}")
        acceptance = report["acceptance"]
        if acceptance["results"] or acceptance["revision_requests"]:
            lines.extend(["", "## Acceptance"])
            counts = acceptance["status_counts"]
            lines.append(
                "- Results: "
                f"accepted={counts['accepted']}, "
                f"needs_revision={counts['needs_revision']}, "
                f"rejected={counts['rejected']}, "
                f"needs_human={counts['needs_human']}"
            )
            for item in acceptance["results"]:
                status = item["content"].get("status", "")
                summary = item["content"].get("summary", "")
                lines.append(f"- {item['artifact_id']}: {status} {summary}".rstrip())
            for item in acceptance["revision_requests"]:
                reason = item["content"].get("reason", "")
                lines.append(f"- Revision {item['artifact_id']}: {reason}".rstrip())
            if acceptance["revision_rounds"]:
                lines.append(
                    f"- Revision rounds: {len(acceptance['revision_rounds'])}"
                )
                lines.append(
                    "- Revision limit exceeded: "
                    f"{acceptance['revision_limit_exceeded']}"
                )
                for item in acceptance["revision_rounds"]:
                    limit = item.get("max_revision_rounds")
                    limit_text = "unlimited" if limit is None else str(limit)
                    lines.append(
                        "- Round "
                        f"{item.get('revision_round')} for "
                        f"{item.get('contract_id')} "
                        f"(max={limit_text}, next={item.get('next_stage')})"
                    )
            if acceptance["contracts"]:
                lines.append(f"- Contracts: {len(acceptance['contracts'])}")
                for contract in acceptance["contracts"]:
                    roles = [
                        contract.get("requester_role"),
                        contract.get("supplier_role"),
                        contract.get("acceptor_role"),
                    ]
                    role_text = " -> ".join(role for role in roles if role)
                    suffix = f" {role_text}" if role_text else ""
                    lines.append(f"- Contract {contract['contract_id']}:{suffix}")
        if events:
            lines.extend(["", "## Event Summary"])
            for event in events[-10:]:
                lines.append(
                    f"- {event.event_type}: {event.stage_id} ({event.message})"
                )
        return "\n".join(lines)
