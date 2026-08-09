from __future__ import annotations

from agent_workflow_sdk.core.enums import StageResultStatus
from agent_workflow_sdk.core.models import (
    Artifact,
    ContextPackage,
    RunnerCapabilities,
    StageResult,
)
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.registry import RunnerRegistry


class CodexBrowserCheckFakeRunner(BaseRunner):
    """Local contract harness for browser-test result handoff.

    This fake adapter validates the `browser_test_result` artifact shape without
    acting as a browser execution plane. Real navigation, clicks, screenshots,
    and page assertions belong to Codex-native browser capability.
    """

    name = "codex_browser_fake"

    def __init__(self, *, runner_name: str | None = None) -> None:
        self.runner_name = runner_name or self.name
        self._capabilities = RunnerCapabilities(
            runner_name=self.runner_name,
            supported_roles=["browser_tester"],
            supported_sandboxes=["none", "read_only"],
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
        artifact_name = (
            context.expected_outputs[0]
            if context.expected_outputs
            else "browser_test_result"
        )
        input_ids = [artifact.artifact_id for artifact in context.input_artifacts]
        stage_metadata = context.metadata.get("stage", {}).get("metadata", {})
        tested_url = stage_metadata.get("tested_url", "about:blank")
        summary = (
            "Fake Codex browser contract smoke check completed without opening "
            "a browser, calling browser plugins, or using external systems."
        )
        artifact = Artifact(
            task_id=context.task_id,
            artifact_id=f"{context.stage_id}-{artifact_name}",
            stage_id=context.stage_id,
            name=artifact_name,
            kind="browser_test_result",
            schema="browser_test_result",
            content={
                "status": "passed",
                "observations": [summary],
                "tested_url": tested_url,
                "steps": [
                    "Review the provided browser test plan artifacts.",
                    "Return a deterministic local browser result contract.",
                ],
                "actual_results": [
                    "No browser was opened and no browser automation was executed."
                ],
                "issues": [],
                "screenshots": [],
                "console_errors": [],
                "network_errors": [],
                "summary": summary,
                "input_artifact_ids": input_ids,
            },
        )
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[artifact],
            message="codex browser fake check completed",
        )


def register_codex_browser_fake_runner(
    registry: RunnerRegistry,
    name: str = CodexBrowserCheckFakeRunner.name,
) -> RunnerRegistry:
    registry.register(name, CodexBrowserCheckFakeRunner(runner_name=name))
    return registry
