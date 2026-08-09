from __future__ import annotations

import pytest

import agent_workflow_sdk as sdk
from agent_workflow_sdk import (
    AgentWorkflowError,
    Artifact,
    ArtifactSchema,
    ArtifactSchemaRegistry,
    BoundaryValidator,
    ExecutionReplayBuilder,
    FileCheckpointStore,
    FileTaskLockStore,
    GraphCheckpoint,
    GraphEvent,
    GraphState,
    MockRunner,
    NodeContext,
    NodeResult,
    NodeRun,
    RunnerRegistry,
    StateArtifact,
    TaskSummary,
    WorkflowEngine,
)
from agent_workflow_sdk import ConditionalEdgeGate
from agent_workflow_sdk import core
from agent_workflow_sdk.memory.lock_store import TaskLockAlreadyExists
from agent_workflow_sdk.runners.registry import RunnerNotFound
from agent_workflow_sdk.validation.artifact_schema import ArtifactSchemaValidationError
from agent_workflow_sdk.workflow.validator import WorkflowValidationError
from tests.helpers import workspace_temp_dir


def test_version_and_key_public_api_exports_are_importable():
    assert sdk.__version__ == "0.1.1"
    assert AgentWorkflowError
    assert Artifact
    assert ArtifactSchema
    assert ArtifactSchemaRegistry
    assert BoundaryValidator
    assert ExecutionReplayBuilder
    assert FileCheckpointStore
    assert FileTaskLockStore
    assert MockRunner
    assert RunnerRegistry
    assert TaskSummary
    assert WorkflowEngine


def test_langgraph_aliases_are_importable_and_compatible():
    assert GraphState is sdk.TaskSession
    assert NodeRun is sdk.StageRun
    assert NodeContext is sdk.ContextPackage
    assert NodeResult is sdk.StageResult
    assert StateArtifact is sdk.Artifact
    assert GraphCheckpoint is sdk.TaskCheckpoint
    assert ConditionalEdgeGate is sdk.AcceptanceGate
    assert GraphEvent is sdk.RunEvent

    assert core.GraphState is sdk.TaskSession
    assert core.NodeContext is sdk.ContextPackage
    assert core.NodeResult is sdk.StageResult
    assert core.StateArtifact is sdk.Artifact


def test_module_specific_errors_inherit_unified_base_error():
    assert issubclass(RunnerNotFound, AgentWorkflowError)
    assert issubclass(WorkflowValidationError, AgentWorkflowError)
    assert issubclass(ArtifactSchemaValidationError, AgentWorkflowError)
    assert issubclass(TaskLockAlreadyExists, AgentWorkflowError)


def test_runner_missing_error_is_recognizable():
    with pytest.raises(RunnerNotFound, match="not registered"):
        RunnerRegistry().get("missing")


def test_workflow_validation_error_is_recognizable():
    with pytest.raises(WorkflowValidationError, match="entry"):
        sdk.WorkflowValidator().validate({"entry": "missing", "stages": {"plan": {}}})


def test_artifact_schema_error_is_recognizable():
    registry = ArtifactSchemaRegistry()
    registry.register(
        ArtifactSchema(
            schema_name="example_schema",
            required_content_fields=["summary"],
        )
    )
    artifact = Artifact(
        task_id="task-a",
        artifact_id="artifact-a",
        stage_id="plan",
        name="example",
        kind="markdown",
        schema="example_schema",
        content={},
    )

    with pytest.raises(ArtifactSchemaValidationError, match="missing required"):
        registry.validate_artifact(artifact)


def test_lock_exists_error_is_recognizable():
    with workspace_temp_dir() as temp_dir:
        store = FileTaskLockStore(temp_dir)
        store.acquire("task-a", owner="first")

        with pytest.raises(TaskLockAlreadyExists, match="already locked"):
            store.acquire("task-a", owner="second")
