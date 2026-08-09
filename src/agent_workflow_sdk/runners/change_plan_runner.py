from __future__ import annotations

import re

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


class ChangePlanRunner(BaseRunner):
    """Deterministic local planner that turns read-only findings into a review plan."""

    name = "change_planner"

    def __init__(self, *, runner_name: str | None = None) -> None:
        self.runner_name = runner_name or self.name
        self._capabilities = RunnerCapabilities(
            runner_name=self.runner_name,
            supported_roles=["planner", "change_planner"],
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
        requirement = _artifact_by_schema(context, "requirement_snapshot")
        investigation = _artifact_by_schema(context, "code_investigation")
        missing = []
        if requirement is None:
            missing.append("requirement_snapshot")
        if investigation is None:
            missing.append("code_investigation")
        if missing:
            return self._blocked(context, missing)

        assert requirement is not None
        assert investigation is not None
        artifact_name = _artifact_name(context, "change_plan")
        content = self._plan_content(context, requirement, investigation)
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-{artifact_name}",
            stage_id=context.stage_id,
            name=artifact_name,
            kind="change_plan",
            schema="change_plan",
            content=content,
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="change plan generated",
        )

    def _blocked(self, context: ContextPackage, missing_artifacts: list[str]) -> StageResult:
        reason = "Missing artifacts required to produce a change_plan."
        artifacts: list[Artifact] = []
        if _declares_schema(context, "blocked_report"):
            artifact_name = _artifact_name(context, "blocked_report")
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
                        "next_action": (
                            "Provide requirement_snapshot and code_investigation "
                            "artifacts before change planning."
                        ),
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
    def _plan_content(
        context: ContextPackage,
        requirement: Artifact,
        investigation: Artifact,
    ) -> dict:
        target_files = _dedupe(
            [
                *_string_list(requirement.content.get("target_files")),
                *_string_list(requirement.content.get("must_inspect_paths")),
                *_string_list(investigation.content.get("files")),
            ]
        )
        feature_keywords = _dedupe(
            [
                *_string_list(requirement.content.get("feature_keywords")),
                *_string_list(investigation.content.get("feature_keywords")),
            ]
        )
        capabilities = _capability_coverage(feature_keywords)
        summary = requirement.content.get("summary", "Change plan generated from inputs.")
        findings = _string_list(investigation.content.get("findings"))
        acceptance_criteria = _string_list(requirement.content.get("acceptance_criteria"))
        no_write_plan = _is_no_write_plan(acceptance_criteria, requirement.content)
        source_artifacts = [requirement.artifact_id, investigation.artifact_id]
        content = {
            "summary": summary,
            "requirement_link": requirement.content.get("requirement_link", ""),
            "requirement_details": requirement.content.get("requirement_details", ""),
            "acceptance_criteria": acceptance_criteria,
            "scope": {
                "mode": "plan_only",
                "repository_changes": "proposed_only",
                "workspace_write_performed": False,
                "target_files": target_files,
            },
            "target_files": target_files,
            "capability_coverage": capabilities,
            "changes": _changes(target_files, capabilities, findings),
            "validation_plan": _validation_plan(capabilities, acceptance_criteria),
            "rollback_plan": [
                "Keep the existing behavior reachable until the new change set is approved.",
                "If verification fails after implementation, revert the reviewed change set and re-run the focused checks.",
                "Use the explicit cancel or rollback path as an acceptance scenario before release.",
            ],
            "risks": _risks(investigation),
            "approval_required": True,
            "requires_workspace_write": not no_write_plan,
            "next_stage": "HumanApproval before any workspace_write stage",
            "source_artifacts": source_artifacts,
        }
        if context.context_memory is not None:
            content["context_memory"] = context.context_memory.to_dict()
        return content


def _is_no_write_plan(acceptance_criteria: list[str], requirement_content: dict) -> bool:
    text = " ".join(
        [
            *acceptance_criteria,
            str(requirement_content.get("summary", "")),
            str(requirement_content.get("requirement_details", "")),
        ]
    ).lower()
    return bool(
        re.search(
            r"\b(do not modify code|no code changes?|do not execute workspace_write|readonly|read-only)\b|"
            r"\u4e0d\u4fee\u6539\u4ee3\u7801|\u53ea\u8bfb|\u4e0d\u6267\u884c",
            text,
        )
    )


def _changes(
    target_files: list[str],
    capabilities: list[dict],
    findings: list[str],
) -> list[dict]:
    changes: list[dict] = []
    for index, target_file in enumerate(target_files, start=1):
        focus = "UI flow" if target_file.endswith(".vue") else "API contract"
        changes.append(
            {
                "id": f"change_{index}",
                "target": target_file,
                "focus": focus,
                "intent": (
                    "Wire the planned capability points into this target while "
                    "preserving existing read-only behavior until approval."
                ),
                "capabilities": [item["name"] for item in capabilities],
            }
        )
    if not changes:
        changes.append(
            {
                "id": "change_1",
                "target": "to_be_selected_after_approval",
                "focus": "implementation scope",
                "intent": "Select concrete files from the investigation before writing.",
                "capabilities": [item["name"] for item in capabilities],
            }
        )
    if findings:
        changes.append(
            {
                "id": "change_findings",
                "target": "investigation_followup",
                "focus": "risk reduction",
                "intent": "Resolve the read-only findings before implementation.",
                "findings_considered": findings,
            }
        )
    return changes


def _capability_coverage(feature_keywords: list[str]) -> list[dict]:
    required = [
        ("plan_lock", "Lock a candidate plan before downstream publication."),
        ("rollback", "Cancel or roll back an already locked local plan safely."),
        ("publish_flow", "Transfer an accepted local plan into the release workflow."),
        ("crawler config", "Expose the crawler configuration decision in the planned flow."),
        ("scheduler handoff", "Move the approved plan into the scheduler or worker path."),
        ("cancel path", "Provide an explicit abort path with visible state recovery."),
        ("scheduler/worker split", "Keep scheduling orchestration separate from worker execution actions."),
    ]
    lowered = " ".join(feature_keywords).lower()
    coverage = []
    matched_keywords: set[str] = set()
    for name, acceptance in required:
        tokens = [name, name.replace("_", " ")]
        tokens.extend(name.split("/"))
        tokens.extend(name.replace("_", " ").split("/"))
        covered = not lowered or any(part.lower() in lowered for part in tokens)
        if covered:
            matched_keywords.update(
                keyword
                for keyword in feature_keywords
                if any(part.lower() in keyword.lower() for part in tokens)
            )
        coverage.append(
            {
                "name": name,
                "covered": covered,
                "acceptance": acceptance,
            }
        )
    for keyword in feature_keywords:
        if keyword not in matched_keywords and keyword.strip():
            coverage.append(
                {
                    "name": keyword,
                    "covered": True,
                    "acceptance": f"Verify requirement keyword or capability: {keyword}.",
                }
            )
    return coverage


def _validation_plan(capabilities: list[dict], acceptance_criteria: list[str]) -> list[str]:
    items = [
        "Review the generated plan with a human before enabling workspace_write.",
        "Run focused unit or component checks for each touched target.",
        "Run an end-to-end dry scenario for lock, publish, cancel, and rollback paths.",
    ]
    for criterion in acceptance_criteria:
        items.append(f"Verify acceptance criterion: {criterion}")
    for capability in capabilities:
        items.append(f"Verify capability: {capability['name']}.")
    return items


def _risks(investigation: Artifact) -> list[str]:
    risks = _string_list(investigation.content.get("risks"))
    unknowns = _string_list(investigation.content.get("unknowns"))
    combined = _dedupe([*risks, *unknowns])
    if combined:
        return combined
    return [
        "The plan is generated from read-only findings and still requires human approval.",
        "Integration behavior may differ after real implementation touches workspace files.",
    ]


def _artifact_by_schema(context: ContextPackage, schema: str) -> Artifact | None:
    for artifact in context.input_artifacts:
        if artifact.schema == schema or artifact.name == schema:
            return artifact
    return None


def _declares_schema(context: ContextPackage, schema: str) -> bool:
    return schema in context.allowed_artifact_schemas or schema in context.expected_outputs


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


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def register_change_plan_runner(
    registry: RunnerRegistry,
    name: str = ChangePlanRunner.name,
) -> RunnerRegistry:
    registry.register(name, ChangePlanRunner(runner_name=name))
    return registry
