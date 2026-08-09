from __future__ import annotations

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


class DeterministicPlannerRunner(BaseRunner):
    """Local read-only planner for the smallest investigation workflow."""

    name = "deterministic_planner"

    def __init__(self, *, runner_name: str | None = None) -> None:
        self.runner_name = runner_name or self.name
        self._capabilities = RunnerCapabilities(
            runner_name=self.runner_name,
            supported_roles=["planner"],
            supported_sandboxes=["read_only"],
            can_read_workspace=False,
            can_write_workspace=False,
            can_use_browser=False,
            can_call_external_api=False,
            supports_streaming=False,
            supports_resume=False,
        )

    @property
    def capabilities(self) -> RunnerCapabilities:
        return self._capabilities

    def run(self, context: ContextPackage) -> StageResult:
        requirement = self._requirement_snapshot(context)
        if requirement is None:
            return self._blocked(
                context,
                "Missing required requirement_snapshot artifact.",
                ["requirement_snapshot"],
            )

        artifact_name = self._artifact_name(context, "investigation_plan")
        content = self._plan_content(requirement)
        if context.context_memory is not None:
            content["context_memory"] = context.context_memory.to_dict()
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-{artifact_name}",
            stage_id=context.stage_id,
            name=artifact_name,
            kind="investigation_plan",
            schema="investigation_plan",
            content=content,
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="deterministic investigation plan generated",
        )

    @staticmethod
    def _requirement_snapshot(context: ContextPackage) -> Artifact | None:
        for artifact in context.input_artifacts:
            if artifact.schema == "requirement_snapshot" or artifact.name == "requirement_snapshot":
                return artifact
        return None

    def _blocked(
        self,
        context: ContextPackage,
        reason: str,
        missing_artifacts: list[str],
    ) -> StageResult:
        artifacts: list[Artifact] = []
        if self._declares_schema(context, "blocked_report"):
            artifact_name = self._artifact_name(context, "blocked_report")
            artifacts.append(
                Artifact(
                    task_id=context.task_id,
                    artifact_id=f"{context.stage_id}-{artifact_name}",
                    stage_id=context.stage_id,
                    name=artifact_name,
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": context.stage_id,
                        "reason": reason,
                        "missing_artifacts": missing_artifacts,
                        "next_action": "Provide a requirement_snapshot artifact before planning.",
                        "retryable": True,
                    },
                )
            )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.FAILED,
            artifacts=artifacts,
            message=reason,
            failure_type=FailureType.VALIDATION_ERROR,
            runner_error=RunnerError(
                failure_type=FailureType.VALIDATION_ERROR,
                message=reason,
                runner_name=self.runner_name,
                stage_id=context.stage_id,
                retryable=True,
            ),
        )

    @staticmethod
    def _plan_content(requirement: Artifact) -> dict:
        summary = requirement.content.get("summary", "")
        source = requirement.content.get("source", "")
        target_files = _string_list(requirement.content.get("target_files"))
        must_inspect_paths = _string_list(
            requirement.content.get("must_inspect_paths")
        )
        feature_keywords = _string_list(requirement.content.get("feature_keywords"))
        target_paths = list(dict.fromkeys([*target_files, *must_inspect_paths]))
        entry_description = "Identify the minimal local SDK entry points related to the requirement."
        contract_description = "Inspect runner, artifact, and workflow contracts before proposing changes."
        if target_paths or feature_keywords:
            entry_description = (
                "Inspect the feature-targeted entry points and must-inspect paths "
                "declared by the requirement."
            )
            contract_description = (
                "Inspect the related source, API, routing, and workflow contracts "
                "for the declared feature target."
            )
        return {
            "steps": [
                {
                    "id": "inspect_entry_points",
                    "description": entry_description,
                    "requirement_summary": summary,
                    "target_files": target_files,
                    "must_inspect_paths": must_inspect_paths,
                    "feature_keywords": feature_keywords,
                },
                {
                    "id": "inspect_contracts",
                    "description": contract_description,
                    "target_files": target_files,
                    "must_inspect_paths": must_inspect_paths,
                    "feature_keywords": feature_keywords,
                },
                {
                    "id": "report_findings",
                    "description": "Return read-only findings, risks, and next actions without modifying files.",
                },
            ],
            "source": source,
            "requirement_artifact_id": requirement.artifact_id,
            "target_files": target_files,
            "must_inspect_paths": must_inspect_paths,
            "feature_keywords": feature_keywords,
        }

    @staticmethod
    def _declares_schema(context: ContextPackage, schema: str) -> bool:
        return schema in context.allowed_artifact_schemas or schema in context.expected_outputs

    @staticmethod
    def _artifact_name(context: ContextPackage, schema: str) -> str:
        if schema in context.expected_outputs:
            return schema
        for name in context.expected_outputs:
            if name.endswith(schema):
                return name
        return schema


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item.strip()]


def register_deterministic_planner_runner(
    registry: RunnerRegistry,
    name: str = DeterministicPlannerRunner.name,
) -> RunnerRegistry:
    registry.register(name, DeterministicPlannerRunner(runner_name=name))
    return registry
