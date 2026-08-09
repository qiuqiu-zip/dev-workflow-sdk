from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from agent_workflow_sdk.core.enums import FailureType, StageResultStatus
from agent_workflow_sdk.core.models import (
    Artifact,
    ContextPackage,
    RunnerCapabilities,
    RunnerError,
    StageResult,
)
from agent_workflow_sdk.execution_policy import (
    SafeProjectPolicy,
    default_policy_for_profile,
    evaluate_workspace_write_policy,
)
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.registry import RunnerRegistry


FORBIDDEN_SAFE_TEXT_MARKERS = (
    "\\",
    "C:",
    "BEGIN PATCH",
    "diff --git",
    "token",
    "cookie",
    "localStorage",
    "Authorization",
)


class FullClosureRunner(BaseRunner):
    """Deterministic local runners for the SDK full-closure stages."""

    def __init__(self, runner_name: str) -> None:
        self.runner_name = runner_name
        self._capabilities = RunnerCapabilities(
            runner_name=runner_name,
            supported_roles=[
                "approver",
                "workspace_writer",
                "validator",
                "flow_validator",
                "reviewer",
                "reporter",
            ],
            supported_sandboxes=["read_only", "workspace_write", "none"],
            can_read_workspace=False,
            can_write_workspace=runner_name == "workspace_write",
            can_use_browser=False,
            can_call_external_api=False,
            supports_streaming=False,
            supports_resume=True,
        )

    @property
    def name(self) -> str:
        return self.runner_name

    @property
    def capabilities(self) -> RunnerCapabilities:
        return self._capabilities

    def run(self, context: ContextPackage) -> StageResult:
        if self.runner_name == "human_approval":
            return self._human_approval(context)
        if self.runner_name == "workspace_write":
            return self._workspace_write(context)
        if self.runner_name == "local_validation":
            return self._local_validation(context)
        if self.runner_name == "browser_or_flow_validation":
            return self._flow_validation(context)
        if self.runner_name == "reviewer_gate":
            return self._reviewer_gate(context)
        if self.runner_name == "final_safe_conclusion":
            return self._final_safe_conclusion(context)
        return _blocked(
            context,
            reason=f"Unsupported full closure runner {self.runner_name!r}.",
            missing_artifacts=[],
            failure_code="runner_not_supported",
        )

    def _human_approval(self, context: ContextPackage) -> StageResult:
        approved = bool(context.metadata.get("approved", True))
        artifact = _artifact(
            context,
            "human_approval_record",
            {
                "approved": approved,
                "approved_scope": context.metadata.get("approved_scope", "sdk_fixture"),
                "approved_operations": (
                    ["workspace_write", "local_validation", "flow_validation"]
                    if approved
                    else []
                ),
                "denied_operations": [] if approved else ["workspace_write"],
                "safety_boundaries": _safety_boundaries(),
                "approver": "local_fixture",
                "approval_id": context.metadata.get("approval_id", "approval-local"),
            },
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="human approval recorded",
        )

    def _workspace_write(self, context: ContextPackage) -> StageResult:
        approval = _by_schema(context, "human_approval_record")
        change_plan = _by_schema(context, "change_plan")
        if approval is None or not approval.content.get("approved"):
            return _blocked(
                context,
                reason="Human approval is required before workspace_write.",
                missing_artifacts=(
                    ["human_approval_record"]
                    if approval is None
                    else []
                ),
                failure_code="missing_human_approval",
                resume_point="human_approval",
            )
        if change_plan is None:
            return _blocked(
                context,
                reason="change_plan is required before workspace_write.",
                missing_artifacts=["change_plan"],
                failure_code="workspace_write_missing_plan",
                resume_point="change_plan",
            )
        mode = str(context.metadata.get("mode", "fake"))
        stage_metadata = context.metadata.get("stage", {}).get("metadata", {})
        if isinstance(stage_metadata, dict) and "mode" in stage_metadata:
            mode = str(stage_metadata.get("mode", mode))
        if mode not in {"dry_run", "fake", "sandbox"}:
            return _blocked(
                context,
                reason="workspace_write mode is outside the approved local modes.",
                missing_artifacts=[],
                failure_code="workspace_write_scope_violation",
                resume_point="workspace_write",
            )
        target_files = _safe_rel_paths(change_plan.content.get("target_files", []))
        if not target_files:
            target_files = ["sandbox/full_closure_fixture.txt"]
        policy = _safe_project_policy(context)
        policy_decision = evaluate_workspace_write_policy(
            policy,
            target_files=target_files,
            approved=bool(approval.content.get("approved")),
            mode=mode,
        )
        if not policy_decision.allowed:
            return _blocked(
                context,
                reason=policy_decision.reason,
                missing_artifacts=[],
                failure_code=policy_decision.blocker,
                resume_point=policy_decision.resume_point,
                extra_artifacts=[
                    _artifact(
                        context,
                        "safe_project_policy",
                        {
                            **policy.to_dict(),
                            "policy_decision": policy_decision.to_dict(),
                        },
                    )
                ],
            )
        write_performed = mode == "sandbox"
        policy_artifact = _artifact(
            context,
            "safe_project_policy",
            {
                **policy.to_dict(),
                "policy_decision": policy_decision.to_dict(),
            },
        )
        result = _artifact(
            context,
            "workspace_write_result",
            {
                "status": "pass",
                "mode": mode,
                "files_changed": target_files,
                "change_categories": ["stage_contract", "artifact_schema", "fixture"],
                "workspace_write_performed": write_performed,
                "safe_summary": (
                    "Workspace write gate accepted an approved local "
                    f"{mode} run and recorded sanitized file summaries."
                ),
                "rollback_plan": [
                    "Limit rollback to SDK sandbox or fixture files.",
                    "Restore generated fixture files from the previous artifact set.",
                ],
                "validation_status": "pending",
                "policy_decision": policy_decision.to_dict(),
            },
        )
        plan = _artifact(
            context,
            "workspace_write_plan",
            {
                "mode": mode,
                "target_workspace": "sdk_fixture",
                "operations": ["write_sanitized_fixture"],
                "requires_human_approval": True,
                "safety_boundaries": _safety_boundaries(),
                "dry_run": mode != "sandbox",
                "rollback_strategy": "fixture_only",
                "policy": policy.to_dict(),
            },
        )
        rollback = _artifact(
            context,
            "rollback_plan",
            {
                "scope": "sdk_fixture_only",
                "allowed_targets": target_files,
                "steps": [
                    "Discard generated fixture files.",
                    "Re-run local validation after rollback.",
                ],
                "requires_approval": False,
                "blocked_targets": ["business_repositories", "production"],
            },
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[policy_artifact, plan, result, rollback],
            message="workspace_write completed in local safe mode",
        )

    def _local_validation(self, context: ContextPackage) -> StageResult:
        write_result = _by_schema(context, "workspace_write_result")
        if write_result is None:
            return _blocked(
                context,
                reason="workspace_write_result is required before validation.",
                missing_artifacts=["workspace_write_result"],
                failure_code="validation_not_configured",
                resume_point="workspace_write",
            )
        checks = context.metadata.get("checks") or [
            {"name": "schema_validation", "status": "pass"},
            {"name": "workspace_write_gate", "status": "pass"},
        ]
        status = _combined_status(checks)
        artifact = _artifact(
            context,
            "local_validation_result",
            {
                "status": status,
                "checks": checks,
                "safe_summary": "Local validation recorded sanitized check outcomes.",
                "log_excerpt_redacted": True,
                "resume_point": "" if status == "pass" else "local_validation",
                "blocked_reason": "" if status == "pass" else "validation_command_failed",
            },
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS if status != "fail" else StageResultStatus.FAILED,
            artifacts=[artifact],
            message=f"local validation {status}",
            failure_type=None if status != "fail" else FailureType.VALIDATION_ERROR,
        )

    def _flow_validation(self, context: ContextPackage) -> StageResult:
        artifact = _artifact(
            context,
            "flow_validation_result",
            {
                "status": "pass",
                "covered_flows": [
                    "lock_plan",
                    "transfer_task_order",
                    "cancel",
                    "rollback",
                ],
                "illegal_order_guards": [
                    "transfer_before_lock_rejected",
                    "confirm_before_generation_rejected",
                ],
                "confirmation_states": ["requires_confirmation", "confirmed"],
                "disabled_states": ["transfer_disabled_until_locked"],
                "error_recovery": ["rollback_after_failure"],
                "safe_summary": "Fixture flow validation covered state transitions and guards.",
            },
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="flow validation completed",
        )

    def _reviewer_gate(self, context: ContextPackage) -> StageResult:
        local = _by_schema(context, "local_validation_result")
        flow = _by_schema(context, "flow_validation_result")
        missing = [
            schema
            for schema, artifact in (
                ("local_validation_result", local),
                ("flow_validation_result", flow),
            )
            if artifact is None
        ]
        must_fix = list(context.metadata.get("must_fix_before_pass", []))
        if missing:
            must_fix.append("Missing validation artifacts: " + ", ".join(missing))
        if local is not None and local.content.get("status") not in {"pass", "skip"}:
            must_fix.append("Local validation is not passing or explicitly skipped.")
        if flow is not None and flow.content.get("status") != "pass":
            must_fix.append("Flow validation did not pass.")
        artifact = _artifact(
            context,
            "review_findings",
            {
                "requirement_alignment": "acceptable" if not must_fix else "issue found",
                "ui_quality": "acceptable",
                "evidence_quality": "acceptable" if not must_fix else "insufficient",
                "missing_or_weak_points": must_fix,
                "must_fix_before_pass": must_fix,
                "recommended_verdict": "PASS" if not must_fix else "CONTINUE_REQUIRED",
                "reviewed_artifacts": [a.artifact_id for a in context.input_artifacts],
            },
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="reviewer gate completed",
        )

    def _final_safe_conclusion(self, context: ContextPackage) -> StageResult:
        findings = _by_schema(context, "review_findings")
        must_fix = []
        if findings is None:
            must_fix.append("review_findings missing")
        else:
            must_fix.extend(_string_list(findings.content.get("must_fix_before_pass")))
        verdict = "PASS" if not must_fix else "CONTINUE_REQUIRED"
        content = {
            "objective": "Harden the SDK full-closure workflow stages.",
            "what_was_done": [
                "Recorded stage contracts and safe artifact outputs.",
                "Ran local closure stages through deterministic fixture runners.",
            ],
            "validation_performed": [
                "schema_validation",
                "workspace_write_gate",
                "local_validation",
                "flow_validation",
                "reviewer_gate",
            ],
            "validation_result": "pass" if not must_fix else "blocked",
            "remaining_blockers": must_fix,
            "resume_point": "" if not must_fix else "reviewer_gate",
            "recommended_verdict": verdict,
            "safety_summary": {
                "raw_source_sent": False,
                "raw_diff_sent": False,
                "raw_logs_sent": False,
                "auth_material_read": False,
                "business_repository_modified": False,
            },
            "artifact_refs": [a.artifact_id for a in context.input_artifacts],
        }
        violations = _safe_text_violations(content)
        if violations:
            return _blocked(
                context,
                reason="final_safe_conclusion contains forbidden content.",
                missing_artifacts=[],
                failure_code="safe_payload_violation",
                resume_point="final_safe_conclusion",
            )
        artifact = _artifact(context, "final_safe_conclusion", content)
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="final safe conclusion generated",
        )


def register_full_closure_runners(registry: RunnerRegistry) -> RunnerRegistry:
    for name in (
        "human_approval",
        "workspace_write",
        "local_validation",
        "browser_or_flow_validation",
        "reviewer_gate",
        "final_safe_conclusion",
    ):
        registry.register(name, FullClosureRunner(name))
    return registry


def _artifact(context: ContextPackage, schema: str, content: dict[str, Any]) -> Artifact:
    return Artifact(
        task_id=context.task_id,
        artifact_id=f"{context.stage_id}-{schema}",
        stage_id=context.stage_id,
        name=schema,
        kind=schema,
        schema=schema,
        content=content,
    )


def _blocked(
    context: ContextPackage,
    *,
    reason: str,
    missing_artifacts: list[str],
    failure_code: str,
    resume_point: str | None = None,
    extra_artifacts: list[Artifact] | None = None,
) -> StageResult:
    content = {
        "blocked_at": context.stage_id,
        "reason": reason,
        "missing_artifacts": missing_artifacts,
        "next_action": resume_point or context.stage_id,
        "retryable": True,
    }
    if "blocked_report" in context.allowed_artifact_schemas:
        artifact_schema = "blocked_report"
    else:
        artifact_schema = "incomplete_report"
    artifact = _artifact(context, artifact_schema, content)
    resume = _artifact(
        context,
        "resume_state",
        {
            "current_stage": context.stage_id,
            "blocker": failure_code,
            "next_action": resume_point or context.stage_id,
            "resume_point": resume_point or context.stage_id,
            "retryable": True,
            "source_artifacts": [a.artifact_id for a in context.input_artifacts],
        },
    )
    artifacts = list(extra_artifacts or [])
    artifacts.append(artifact)
    if _declares(context, "resume_state"):
        artifacts.append(resume)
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
            runner_name=context.runner,
            stage_id=context.stage_id,
            retryable=True,
            details={"failure_code": failure_code},
        ),
    )


def _by_schema(context: ContextPackage, schema: str) -> Artifact | None:
    for artifact in context.input_artifacts:
        if artifact.schema == schema or artifact.name == schema:
            return artifact
    return None


def _declares(context: ContextPackage, schema: str) -> bool:
    return schema in context.allowed_artifact_schemas or schema in context.expected_outputs


def _safe_project_policy(context: ContextPackage) -> SafeProjectPolicy:
    stage_metadata = context.metadata.get("stage", {}).get("metadata", {})
    if isinstance(stage_metadata, dict) and isinstance(stage_metadata.get("safe_project_policy"), dict):
        return SafeProjectPolicy.from_dict(stage_metadata["safe_project_policy"])
    task_policy = context.metadata.get("safe_project_policy")
    if isinstance(task_policy, dict):
        return SafeProjectPolicy.from_dict(task_policy)
    return default_policy_for_profile("common-park", workspace_profile="common-park")


def _safe_rel_paths(value: object) -> list[str]:
    paths = _string_list(value)
    safe = []
    for item in paths:
        item = item.replace("\\", "/")
        if item.startswith("/") or ":" in item or ".." in PurePosixPath(item).parts:
            continue
        safe.append(item)
    return list(dict.fromkeys(safe))


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item.strip()]


def _combined_status(checks: object) -> str:
    if not isinstance(checks, list) or not checks:
        return "skip"
    statuses = [
        item.get("status")
        for item in checks
        if isinstance(item, dict) and isinstance(item.get("status"), str)
    ]
    if any(status == "fail" for status in statuses):
        return "fail"
    if any(status == "blocked" for status in statuses):
        return "blocked"
    if all(status == "skip" for status in statuses):
        return "skip"
    return "pass"


def _safety_boundaries() -> list[str]:
    return [
        "sdk_fixture_only",
        "no_business_repository_write",
        "no_database_write",
        "no_git_commit_or_push",
        "no_auth_material",
        "no_external_model_call",
    ]


def _safe_text_violations(value: object) -> list[str]:
    text = repr(value)
    return [marker for marker in FORBIDDEN_SAFE_TEXT_MARKERS if marker in text]
