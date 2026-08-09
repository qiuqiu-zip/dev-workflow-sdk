from __future__ import annotations

from agent_workflow_sdk.core.enums import FailureType, StageResultStatus
from agent_workflow_sdk.core.artifact_schemas import DEFAULT_ARTIFACT_SCHEMAS
from agent_workflow_sdk.core.models import (
    Artifact,
    ContextPackage,
    RunnerCapabilities,
    RunnerError,
    StageResult,
)
from agent_workflow_sdk.runners.base import BaseRunner


class MockRunner(BaseRunner):
    name = "mock"
    capabilities = RunnerCapabilities(
        runner_name="mock",
        supported_roles=[
            "agent",
            "browser_tester",
            "executor",
            "human",
            "investigator",
            "planner",
            "reviewer",
            "tester",
            "worker",
        ],
        supported_sandboxes=["none", "read_only", "workspace_write"],
        can_read_workspace=True,
        can_write_workspace=True,
        can_use_browser=False,
        can_call_external_api=False,
        supports_streaming=False,
        supports_resume=False,
    )

    def __init__(self, mode: StageResultStatus | str = StageResultStatus.SUCCESS) -> None:
        self.mode = StageResultStatus(mode)

    def run(self, context: ContextPackage) -> StageResult:
        if self.mode is StageResultStatus.FAILED:
            return StageResult(
                task_id=context.task_id,
                stage_id=context.stage_id,
                status=StageResultStatus.FAILED,
                message="mock failure",
                failure_type=FailureType.RUNNER_ERROR,
                runner_error=RunnerError(
                    failure_type=FailureType.RUNNER_ERROR,
                    message="mock failure",
                    runner_name=self.name,
                    stage_id=context.stage_id,
                    retryable=True,
                ),
            )
        if self.mode is StageResultStatus.NEEDS_HUMAN:
            return StageResult(
                task_id=context.task_id,
                stage_id=context.stage_id,
                status=StageResultStatus.NEEDS_HUMAN,
                message="mock needs human",
                failure_type=FailureType.NEEDS_HUMAN,
                runner_error=RunnerError(
                    failure_type=FailureType.NEEDS_HUMAN,
                    message="mock needs human",
                    runner_name=self.name,
                    stage_id=context.stage_id,
                    retryable=False,
                ),
            )

        artifacts = [self._artifact_for_output(context, name) for name in context.expected_outputs]
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=artifacts,
            message="mock success",
        )

    def _artifact_for_output(self, context: ContextPackage, name: str) -> Artifact:
        schema = self._schema_for_output(context, name)
        return Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-{name}",
            stage_id=context.stage_id,
            name=name,
            kind=schema or "mock",
            schema=schema,
            content=self._content_for_output(context, name, schema),
        )

    @staticmethod
    def _schema_for_output(context: ContextPackage, name: str) -> str | None:
        if name in DEFAULT_ARTIFACT_SCHEMAS:
            return name
        if name in context.allowed_artifact_schemas:
            return name
        if len(context.expected_outputs) == 1 and len(context.allowed_artifact_schemas) == 1:
            return context.allowed_artifact_schemas[0]
        return None

    def _content_for_output(
        self,
        context: ContextPackage,
        name: str,
        schema: str | None,
    ) -> dict:
        input_ids = [artifact.artifact_id for artifact in context.input_artifacts]
        if schema == "acceptance_result" or name == "acceptance_result":
            stage_metadata = context.metadata.get("stage", {}).get("metadata", {})
            contract_id = self._contract_id_for_context(context)
            status = stage_metadata.get("mock_acceptance_status", "accepted")
            requested_changes = []
            issues = []
            if status == "needs_revision":
                requested_changes = ["Revise the delivered artifact."]
                issues = ["Delivery requires revision."]
            elif status == "rejected":
                issues = ["Delivery was rejected."]
            elif status == "needs_human":
                issues = ["Acceptance needs human decision."]
            return {
                "task_id": context.task_id,
                "contract_id": contract_id,
                "status": status,
                "summary": f"mock acceptance {status}",
                "issues": issues,
                "requested_changes": requested_changes,
                "blocking_questions": [],
                "accepted_artifacts": input_ids if status == "accepted" else [],
            }
        if schema == "revision_request" or name == "revision_request":
            return {
                "task_id": context.task_id,
                "contract_id": self._contract_id_for_context(context),
                "from_role": context.role,
                "to_role": "executor",
                "source_artifacts": input_ids,
                "requested_changes": ["Revise the delivered artifact."],
                "reason": "mock revision request",
                "severity": "normal",
            }
        if schema == "implementation_result":
            return {
                "task_id": context.task_id,
                "stage_id": context.stage_id,
                "status": "completed",
                "summary": f"mock output {name}",
                "input_artifact_ids": input_ids,
            }
        return {
            "task_id": context.task_id,
            "stage_id": context.stage_id,
            "output": name,
            "input_artifact_ids": input_ids,
        }

    @staticmethod
    def _contract_id_for_context(context: ContextPackage) -> str:
        stage_config = context.metadata.get("stage", {})
        stage_metadata = stage_config.get("metadata", {})
        mock_contract_id = stage_metadata.get("mock_contract_id")
        if isinstance(mock_contract_id, str) and mock_contract_id:
            return mock_contract_id
        acceptance = stage_config.get("acceptance", {})
        if isinstance(acceptance, dict):
            for key in ("contract", "delivery_contract"):
                contract = acceptance.get(key)
                if isinstance(contract, dict):
                    contract_id = contract.get("contract_id")
                    if isinstance(contract_id, str) and contract_id:
                        return contract_id
        return f"{context.stage_id}-contract"
