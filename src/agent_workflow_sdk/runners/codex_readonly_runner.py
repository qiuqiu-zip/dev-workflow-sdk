from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from agent_workflow_sdk.core.errors import RunnerExecutionError
from agent_workflow_sdk.core.enums import FailureType, StageResultStatus
from agent_workflow_sdk.core.models import (
    Artifact,
    ContextPackage,
    RunnerCapabilities,
    RunnerError,
    StageResult,
)
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.codex_error_classifier import (
    classify_codex_runtime_error,
    summarize_codex_error,
)
from agent_workflow_sdk.runners.codex_python_executor import CodexPythonSdkExecutor
from agent_workflow_sdk.runners.registry import RunnerRegistry
from agent_workflow_sdk.validation.artifact_schema import (
    ArtifactSchemaValidationError,
    default_artifact_schema_registry,
)


CodexReadOnlyExecutor = Callable[[str, ContextPackage], str]
_SCHEMA_REGISTRY = default_artifact_schema_registry()


class CodexReadOnlyRunner(BaseRunner):
    """Read-only investigation handoff adapter.

    Without an injected executor this runner fails closed. With a fake executor
    it is a local artifact-contract harness; real repository reading belongs to
    explicitly authorized Codex-native execution.
    """

    name = "codex_readonly"

    def __init__(
        self,
        executor: CodexReadOnlyExecutor | None = None,
        *,
        can_call_external_api: bool = False,
        runner_name: str | None = None,
    ) -> None:
        self.executor = executor
        self.runner_name = runner_name or self.name
        self._capabilities = RunnerCapabilities(
            runner_name=self.runner_name,
            supported_roles=["investigator", "developer_consultant"],
            supported_sandboxes=["read_only"],
            can_read_workspace=True,
            can_write_workspace=False,
            can_use_browser=False,
            can_call_external_api=can_call_external_api,
            supports_streaming=False,
            supports_resume=False,
        )

    @property
    def capabilities(self) -> RunnerCapabilities:
        return self._capabilities

    def run(self, context: ContextPackage) -> StageResult:
        if self.executor is None:
            return self._failed(
                context,
                FailureType.RUNNER_ERROR,
                "Codex read-only executor is not configured.",
            )

        prompt = self.build_prompt(context)
        try:
            raw_output = self.executor(prompt, context)
        except (RuntimeError, RunnerExecutionError) as exc:
            return self._failed_with_blocker(
                context,
                FailureType.RUNNER_ERROR,
                f"Codex read-only executor failed: {exc}",
            )
        except Exception as exc:
            return self._failed_with_blocker(
                context,
                FailureType.RUNNER_ERROR,
                f"Codex read-only executor failed: {exc}",
            )

        parsed = self.parse_output(raw_output)
        if isinstance(parsed, str):
            return self._failed_with_incomplete(
                context,
                FailureType.VALIDATION_ERROR,
                parsed,
                missing_artifacts=[],
            )
        self._attach_executor_diagnostics(parsed)
        self._attach_scheduler_claim(parsed, context)

        missing = [
            field
            for field in ("files", "findings")
            if field not in parsed or parsed[field] in (None, "")
        ]
        if missing:
            return self._failed_with_incomplete(
                context,
                FailureType.VALIDATION_ERROR,
                "Codex investigation output missing required fields: "
                + ", ".join(missing),
                missing_artifacts=missing,
            )
        quality_issue = self._investigation_quality_issue(parsed, context)
        if quality_issue is not None:
            return self._failed_with_incomplete(
                context,
                FailureType.VALIDATION_ERROR,
                quality_issue,
                missing_artifacts=["code_investigation"],
            )

        artifact_name = (
            context.expected_outputs[0]
            if context.expected_outputs
            else "code_investigation"
        )
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-{artifact_name}",
            stage_id=context.stage_id,
            name=artifact_name,
            kind="code_investigation",
            schema="code_investigation",
            content=parsed,
        )
        try:
            _SCHEMA_REGISTRY.validate_artifact(artifact)
        except ArtifactSchemaValidationError as exc:
            return self._failed_with_incomplete(
                context,
                FailureType.VALIDATION_ERROR,
                f"Codex investigation output schema validation failed: {exc}",
                missing_artifacts=[],
            )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="codex read-only investigation completed",
        )

    def build_prompt(self, context: ContextPackage) -> str:
        investigation_plans = [
            artifact
            for artifact in context.input_artifacts
            if artifact.schema == "investigation_plan"
            or artifact.name == "investigation_plan"
        ]
        payload = {
            "task_id": context.task_id,
            "stage_id": context.stage_id,
            "role": context.role,
            "runner": context.runner,
            "sandbox": context.sandbox,
            "context_memory": (
                context.context_memory.to_dict()
                if context.context_memory is not None
                else None
            ),
            "expected_outputs": context.expected_outputs,
            "allowed_artifact_schemas": context.allowed_artifact_schemas,
            "allowed_actions": context.role_allowed_actions,
            "forbidden_actions": context.role_forbidden_actions,
            "input_artifacts": [
                {
                    "artifact_id": artifact.artifact_id,
                    "stage_id": artifact.stage_id,
                    "name": artifact.name,
                    "kind": artifact.kind,
                    "schema": artifact.schema,
                    "content": artifact.content,
                }
                for artifact in context.input_artifacts
            ],
            "investigation_plan_artifacts": [
                {
                    "artifact_id": artifact.artifact_id,
                    "content": artifact.content,
                }
                for artifact in investigation_plans
            ],
            "target_files": self._context_values(context, "target_files"),
            "must_inspect_paths": self._context_values(context, "must_inspect_paths"),
            "feature_keywords": self._context_values(context, "feature_keywords"),
        }
        return "\n".join(
            [
                "You are the read-only investigator for one Agent Workflow Control Plane stage.",
                "Prioritize any investigation_plan artifact when choosing files, "
                "entry points, and plan_mapping.",
                "Obey these boundaries:",
                "- Do not modify files.",
                "- Do not use browser automation.",
                "- Do not call external APIs.",
                "- Do not read or output API keys, tokens, cookies, or credential files.",
                "- Do not read data from another task_id.",
                "- Treat the ContextPackage below as background context and upstream artifacts, not as the only allowed evidence source.",
                "- If the current readable workspace/cwd is available inside the sandbox, inspect relevant source, config, test, and example files in read-only mode before finalizing findings.",
                "- When direct workspace tools are available, use bounded read-only inspection commands to probe the workspace before finalizing findings.",
                "- If target_files, must_inspect_paths, or feature_keywords are present, inspect those feature targets before generic repository entry points.",
                "- When must_inspect_paths are present, every must_inspect_paths entry is a required target. You must inspect each required target before finalizing code_investigation.",
                "- When must_inspect_paths are present, code_investigation.files must include every required target path that was inspected.",
                "- If any required target cannot be inspected, return structured incomplete_report-style JSON with files: [], findings explaining the blocker, target_preflight_status or uninspected_required_targets, and do not return a generic investigation.",
                "- Prioritize pyproject.toml, src/agent_workflow_sdk, tests, and examples only as fallback probe targets when no target_files or must_inspect_paths are present.",
                "- List the actual inspected workspace files in code_investigation.files.",
                "- If workspace files are unavailable, say why explicitly in findings or unknowns instead of only saying the ContextPackage lacked source.",
                "Return JSON with at least: files, findings.",
                "Optional JSON fields: logic_summary, entry_points, call_chain, "
                "plan_mapping, unknowns, risks, confidence.",
                "",
                "ContextPackage:",
                json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2),
            ]
        )

    @staticmethod
    def parse_output(raw_output: str) -> dict[str, Any] | str:
        try:
            parsed = json.loads(raw_output)
        except json.JSONDecodeError as exc:
            return f"Codex investigation output is not valid JSON: {exc.msg}"
        if not isinstance(parsed, dict):
            return "Codex investigation output must be a JSON object."
        nested = parsed.get("code_investigation")
        if isinstance(nested, dict):
            return nested
        return parsed

    def _failed(
        self,
        context: ContextPackage,
        failure_type: FailureType,
        message: str,
        artifacts: list[Artifact] | None = None,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> StageResult:
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.FAILED,
            artifacts=artifacts or [],
            message=message,
            failure_type=failure_type,
            runner_error=RunnerError(
                failure_type=failure_type,
                message=message,
                runner_name=self.runner_name,
                stage_id=context.stage_id,
                retryable=retryable,
                details=details or {},
            ),
        )

    def _failed_with_incomplete(
        self,
        context: ContextPackage,
        failure_type: FailureType,
        message: str,
        *,
        missing_artifacts: list[str],
    ) -> StageResult:
        artifacts = []
        if self._declares_schema(context, "incomplete_report"):
            artifact_name = self._artifact_name(context, "incomplete_report")
            artifacts.append(
                self._closure_artifact(
                    context,
                    schema="incomplete_report",
                    name=artifact_name,
                    reason=message,
                    missing_artifacts=missing_artifacts,
                    next_action=(
                        "Return valid code_investigation JSON with required "
                        "files and findings fields."
                    ),
                    retryable=False,
                )
            )
        return self._failed(context, failure_type, message, artifacts=artifacts)

    def _failed_with_blocker(
        self,
        context: ContextPackage,
        failure_type: FailureType,
        message: str,
    ) -> StageResult:
        classification = classify_codex_runtime_error(message)
        artifact = None
        if self._declares_schema(context, "blocked_report"):
            artifact_name = self._artifact_name(context, "blocked_report")
            artifact = self._closure_artifact(
                context,
                schema="blocked_report",
                name=artifact_name,
                reason=classification.safe_summary,
                missing_artifacts=["code_investigation"],
                next_action=classification.next_action,
                retryable=classification.retryable,
                diagnostics=self._executor_diagnostics(),
            )
        elif self._declares_schema(context, "incomplete_report"):
            artifact_name = self._artifact_name(context, "incomplete_report")
            artifact = self._closure_artifact(
                context,
                schema="incomplete_report",
                name=artifact_name,
                reason=classification.safe_summary,
                missing_artifacts=["code_investigation"],
                next_action=classification.next_action,
                retryable=classification.retryable,
                diagnostics=self._executor_diagnostics(),
            )
        return self._failed(
            context,
            failure_type,
            message,
            artifacts=[artifact] if artifact is not None else [],
            retryable=classification.retryable,
            details=classification.details(),
        )

    @staticmethod
    def _closure_artifact(
        context: ContextPackage,
        *,
        schema: str,
        name: str,
        reason: str,
        missing_artifacts: list[str],
        next_action: str,
        retryable: bool,
        diagnostics: dict[str, Any] | None = None,
    ) -> Artifact:
        content: dict[str, Any] = {
            "blocked_at": context.stage_id,
            "reason": reason,
            "missing_artifacts": missing_artifacts,
            "next_action": next_action,
            "retryable": retryable,
        }
        if diagnostics:
            content["codex_sdk_diagnostics"] = diagnostics
        return Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-{name}",
            stage_id=context.stage_id,
            name=name,
            kind=schema,
            schema=schema,
            content=content,
        )

    def _executor_diagnostics(self) -> dict[str, Any]:
        diagnostics = getattr(self.executor, "last_diagnostics", None)
        if isinstance(diagnostics, dict):
            return dict(diagnostics)
        return {}

    def _attach_executor_diagnostics(self, parsed: dict[str, Any]) -> None:
        diagnostics = self._executor_diagnostics()
        if diagnostics:
            parsed["codex_sdk_diagnostics"] = diagnostics

    @staticmethod
    def _attach_scheduler_claim(parsed: dict[str, Any], context: ContextPackage) -> None:
        scheduler_claim = context.metadata.get("task", {}).get("scheduler_claim")
        if isinstance(scheduler_claim, dict):
            parsed["scheduler_claim"] = dict(scheduler_claim)

    @staticmethod
    def _summarize_error(message: str, *, max_length: int = 500) -> str:
        return summarize_codex_error(message, max_length=max_length)

    @classmethod
    def _investigation_quality_issue(
        cls, parsed: dict[str, Any], context: ContextPackage
    ) -> str | None:
        if parsed.get("target_preflight_status") == "failed":
            return (
                "Required target preflight failed before Codex handoff; "
                "one or more must_inspect_paths were missing or unreadable."
            )
        files = parsed.get("files")
        if isinstance(files, list) and files:
            must_inspect_paths = cls._context_values(context, "must_inspect_paths")
            missing_targets = cls._missing_required_targets(
                files, must_inspect_paths
            )
            if missing_targets:
                return (
                    "Codex investigation did not inspect every required target "
                    "from must_inspect_paths: "
                    + ", ".join(missing_targets)
                )
            return None
        findings_blob = json.dumps(
            {
                "findings": parsed.get("findings"),
                "logic_summary": parsed.get("logic_summary"),
                "plan_mapping": parsed.get("plan_mapping"),
            },
            ensure_ascii=False,
        ).lower()
        if "could not inspect workspace" in findings_blob or "artifact-only" in findings_blob:
            return (
                "Codex investigation completed without any inspected workspace "
                "files; workspace inspection remained blocked."
            )
        return (
            "Codex investigation output must list at least one inspected "
            "workspace file in code_investigation.files."
        )

    @staticmethod
    def _context_values(context: ContextPackage, key: str) -> list[str]:
        values: list[str] = []
        for artifact in context.input_artifacts:
            content = artifact.content if isinstance(artifact.content, dict) else {}
            value = content.get(key)
            if not isinstance(value, list):
                continue
            values.extend(
                item.replace("\\", "/")
                for item in value
                if isinstance(item, str) and item.strip()
            )
        return list(dict.fromkeys(values))

    @staticmethod
    def _missing_required_targets(files: list[Any], targets: list[str]) -> list[str]:
        normalized_files = [
            item.replace("\\", "/").lower()
            for item in files
            if isinstance(item, str) and item.strip()
        ]
        missing: list[str] = []
        for target in targets:
            normalized_target = target.replace("\\", "/").lower()
            if not any(
                file_path == normalized_target
                or file_path.endswith("/" + normalized_target)
                for file_path in normalized_files
            ):
                missing.append(target)
        return missing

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


def register_codex_readonly_runner(
    registry: RunnerRegistry,
    executor: CodexReadOnlyExecutor | None = None,
    name: str = CodexReadOnlyRunner.name,
) -> RunnerRegistry:
    registry.register(name, CodexReadOnlyRunner(executor=executor, runner_name=name))
    return registry


class CodexClarificationRunner(BaseRunner):
    """Real Codex-backed PM clarification runner for small scheduler probes."""

    name = "codex_clarification"

    def __init__(
        self,
        executor: CodexReadOnlyExecutor | None = None,
        *,
        can_call_external_api: bool = False,
        runner_name: str | None = None,
    ) -> None:
        self.executor = executor
        self.runner_name = runner_name or self.name
        self._capabilities = RunnerCapabilities(
            runner_name=self.runner_name,
            supported_roles=["investigator", "pm", "product_manager"],
            supported_sandboxes=["read_only"],
            can_read_workspace=False,
            can_write_workspace=False,
            can_use_browser=False,
            can_call_external_api=can_call_external_api,
            supports_streaming=False,
            supports_resume=False,
        )

    @property
    def capabilities(self) -> RunnerCapabilities:
        return self._capabilities

    def run(self, context: ContextPackage) -> StageResult:
        if self.executor is None:
            return StageResult(
                task_id=context.task_id,
                stage_id=context.stage_id,
                status=StageResultStatus.FAILED,
                message="Codex clarification executor is not configured.",
                failure_type=FailureType.RUNNER_ERROR,
                runner_error=RunnerError(
                    failure_type=FailureType.RUNNER_ERROR,
                    message="Codex clarification executor is not configured.",
                    runner_name=self.runner_name,
                    stage_id=context.stage_id,
                    retryable=False,
                ),
            )
        try:
            raw_output = self.executor(self.build_prompt(context), context)
            parsed = json.loads(raw_output)
        except Exception as exc:
            return StageResult(
                task_id=context.task_id,
                stage_id=context.stage_id,
                status=StageResultStatus.FAILED,
                message=f"Codex clarification executor failed: {exc}",
                failure_type=FailureType.RUNNER_ERROR,
                runner_error=RunnerError(
                    failure_type=FailureType.RUNNER_ERROR,
                    message=f"Codex clarification executor failed: {exc}",
                    runner_name=self.runner_name,
                    stage_id=context.stage_id,
                    retryable=False,
                ),
            )
        questions = parsed.get("open_questions")
        if not isinstance(questions, list) or not questions:
            questions = parsed.get("questions")
        if not isinstance(questions, list) or not questions:
            return StageResult(
                task_id=context.task_id,
                stage_id=context.stage_id,
                status=StageResultStatus.FAILED,
                message="Codex clarification output missing open_questions.",
                failure_type=FailureType.VALIDATION_ERROR,
            )
        content = {
            "stage": "clarification",
            "requires_user_confirmation": True,
            "open_questions": [str(item) for item in questions[:2]],
        }
        diagnostics = getattr(self.executor, "last_diagnostics", None)
        if isinstance(diagnostics, dict):
            content["model_invocation"] = dict(diagnostics)
        scheduler_claim = context.metadata.get("task", {}).get("scheduler_claim")
        if isinstance(scheduler_claim, dict):
            content["scheduler_claim"] = dict(scheduler_claim)
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-pm_intake",
            stage_id=context.stage_id,
            name="pm_intake",
            kind="pm_intake",
            schema="pm_intake",
            content=content,
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="codex clarification completed",
        )

    def build_prompt(self, context: ContextPackage) -> str:
        requirements = [
            artifact.content
            for artifact in context.input_artifacts
            if artifact.schema == "requirement_snapshot"
        ]
        payload = {
            "task_id": context.task_id,
            "stage_id": context.stage_id,
            "requirements": requirements,
        }
        return "\n".join(
            [
                "Read the brief requirement and return exactly 1-2 clarification questions.",
                "Do not inspect the repository, do not use network, and do not write files.",
                "Return JSON only: {\"open_questions\": [\"...\"]}.",
                "",
                json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2),
            ]
        )


def register_codex_python_readonly_runner(
    registry: RunnerRegistry,
    executor: CodexReadOnlyExecutor | None = None,
    *,
    name: str = "codex_python_readonly",
    model: str | None = None,
    reasoning_effort: str | None = None,
    thread_config: dict[str, object] | None = None,
    codex_config_overrides: dict[str, object] | None = None,
    codex_env: dict[str, str] | None = None,
    codex_process_cwd: str | None = None,
    use_python_sdk_executor: bool = False,
) -> RunnerRegistry:
    if executor is None:
        if not use_python_sdk_executor:
            raise ValueError(
                "register_codex_python_readonly_runner requires an explicit "
                "executor or use_python_sdk_executor=True"
            )
        executor_kwargs = {}
        if codex_config_overrides:
            executor_kwargs["codex_config_overrides"] = codex_config_overrides
        if reasoning_effort:
            executor_kwargs["reasoning_effort"] = reasoning_effort
        if thread_config:
            executor_kwargs["thread_config"] = thread_config
        if codex_env:
            executor_kwargs["codex_env"] = codex_env
        if codex_process_cwd:
            executor_kwargs["codex_process_cwd"] = codex_process_cwd
        executor = CodexPythonSdkExecutor(model=model, **executor_kwargs)
    registry.register(
        name,
        CodexReadOnlyRunner(
            executor=executor,
            can_call_external_api=True,
            runner_name=name,
        ),
    )
    return registry


def register_codex_clarification_runner(
    registry: RunnerRegistry,
    executor: CodexReadOnlyExecutor | None = None,
    *,
    name: str = CodexClarificationRunner.name,
    model: str | None = None,
    reasoning_effort: str | None = None,
    thread_config: dict[str, object] | None = None,
    codex_config_overrides: dict[str, object] | None = None,
    codex_env: dict[str, str] | None = None,
    codex_process_cwd: str | None = None,
    use_python_sdk_executor: bool = False,
) -> RunnerRegistry:
    if executor is None:
        if not use_python_sdk_executor:
            raise ValueError(
                "register_codex_clarification_runner requires an explicit "
                "executor or use_python_sdk_executor=True"
            )
        executor = CodexPythonSdkExecutor(
            model=model,
            reasoning_effort=reasoning_effort,
            base_instructions=(
                "Answer as a product manager in read-only clarification mode. "
                "Do not inspect files, use web search, run tools, modify files, or "
                "request workspace-write access. Return only the requested JSON."
            ),
            thread_config=thread_config,
            codex_config_overrides=codex_config_overrides,
            codex_env=codex_env,
            codex_process_cwd=codex_process_cwd,
        )
    registry.register(
        name,
        CodexClarificationRunner(
            executor=executor,
            can_call_external_api=True,
            runner_name=name,
        ),
    )
    return registry
