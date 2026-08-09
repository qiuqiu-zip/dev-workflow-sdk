import pytest

from agent_workflow_sdk import FileArtifactStore, MockRunner, RunnerRegistry, TaskSession
from agent_workflow_sdk.runners.registry import RunnerNotFound
from agent_workflow_sdk.workflow.engine import WorkflowEngine
from tests.helpers import workspace_temp_dir


def test_runner_registry_registers_and_gets_mock_runner():
    registry = RunnerRegistry()
    runner = MockRunner()

    registry.register("mock", runner)

    assert registry.get("mock") is runner


def test_runner_registry_defaults_include_mock_aliases():
    registry = RunnerRegistry.with_defaults()

    assert isinstance(registry.get("mock"), MockRunner)
    assert isinstance(registry.get("mock_runner"), MockRunner)
    assert registry.has("codex_browser_fake") is False


def test_runner_registry_returns_mock_capabilities():
    capabilities = RunnerRegistry.with_defaults().get_capabilities("mock")

    assert capabilities.runner_name == "mock"
    assert "planner" in capabilities.supported_roles
    assert "workspace_write" in capabilities.supported_sandboxes
    assert capabilities.can_use_browser is False
    assert capabilities.can_call_external_api is False


def test_runner_registry_missing_runner_has_clear_error():
    with pytest.raises(RunnerNotFound, match="not registered"):
        RunnerRegistry().get("missing")


def test_workflow_engine_runs_with_runner_registry():
    with workspace_temp_dir() as temp_dir:
        workflow = {
            "entry": "plan",
            "stages": {
                "plan": {
                    "role": "planner",
                    "runner": "mock",
                    "outputs": ["plan"],
                    "on": {"success": "done"},
                },
                "done": {},
            },
        }
        task = WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            RunnerRegistry.with_defaults(),
        ).run(TaskSession(task_id="task-a", current_stage="plan"))

        assert task.current_stage == "done"


def test_workflow_engine_unknown_runner_fails_clearly():
    with workspace_temp_dir() as temp_dir:
        workflow = {
            "entry": "plan",
            "stages": {
                "plan": {
                    "role": "planner",
                    "runner": "missing",
                    "on": {"success": "done"},
                },
                "done": {},
            },
        }
        engine = WorkflowEngine(workflow, FileArtifactStore(temp_dir), RunnerRegistry())

        with pytest.raises(RunnerNotFound, match="missing"):
            engine.run(TaskSession(task_id="task-a", current_stage="plan"))
