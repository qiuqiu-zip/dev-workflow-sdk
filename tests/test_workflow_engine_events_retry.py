import pytest

from agent_workflow_sdk import (
    Artifact,
    FailureType,
    FileArtifactStore,
    FileEventStore,
    MockRunner,
    StageResult,
    StageResultStatus,
    TaskSession,
    TaskStatus,
    WorkflowEngine,
)
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.validation.boundary_validator import BoundaryValidationError
from agent_workflow_sdk.workflow.engine import WorkflowLimitExceeded
from tests.helpers import workspace_temp_dir


class SequenceRunner(BaseRunner):
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = 0

    def run(self, context):
        self.calls += 1
        status = self.statuses.pop(0) if self.statuses else StageResultStatus.SUCCESS
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=status,
            message=status.value,
        )


class ArtifactRunner(BaseRunner):
    def __init__(self, artifact):
        self.artifact = artifact

    def run(self, context):
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[self.artifact],
        )


def test_workflow_engine_records_success_events():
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
        event_store = FileEventStore(temp_dir)
        engine = WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            {"mock": MockRunner()},
            event_store=event_store,
        )
        task = engine.run(TaskSession(task_id="task-a", current_stage="plan"))

        assert task.status == TaskStatus.COMPLETED
        assert [event.event_type for event in event_store.list("task-a")] == [
            "stage_started",
            "stage_completed",
            "transition",
            "terminal",
        ]
        events = event_store.list("task-a")
        assert events[0].lifecycle_event_type == "PLAN_STARTED"
        assert events[1].lifecycle_event_type == "PLAN_COMPLETED"
        assert events[1].domain_stage == "planning"


def test_workflow_engine_uses_lifecycle_metadata_override():
    with workspace_temp_dir() as temp_dir:
        workflow = {
            "entry": "customer_sync",
            "stages": {
                "customer_sync": {
                    "role": "executor",
                    "runner": "mock",
                    "outputs": ["sync"],
                    "metadata": {
                        "lifecycle_event_start": "CUSTOMER_SYNC_STARTED",
                        "lifecycle_event_complete": "CUSTOMER_SYNC_COMPLETED",
                        "domain_stage": "customer_sync",
                        "summary_template": "Customer sync completed",
                    },
                    "on": {"success": "done"},
                },
                "done": {},
            },
        }
        event_store = FileEventStore(temp_dir)
        WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            {"mock": MockRunner()},
            event_store=event_store,
        ).run(TaskSession(task_id="task-a", current_stage="customer_sync"))

        events = event_store.list("task-a")
        assert events[0].lifecycle_event_type == "CUSTOMER_SYNC_STARTED"
        assert events[0].domain_stage == "customer_sync"
        assert events[0].lifecycle_source == "workflow_metadata"
        assert events[1].lifecycle_event_type == "CUSTOMER_SYNC_COMPLETED"
        assert events[1].metadata["lifecycle_summary"] == "Customer sync completed"


def test_workflow_engine_retries_failed_stage_before_transition():
    with workspace_temp_dir() as temp_dir:
        runner = SequenceRunner(
            [StageResultStatus.FAILED, StageResultStatus.SUCCESS]
        )
        workflow = {
            "entry": "execute",
            "stages": {
                "execute": {
                    "role": "executor",
                    "runner": "sequence",
                    "max_retries": 1,
                    "on": {"success": "done", "failed": "stop"},
                },
                "done": {},
                "stop": {},
            },
        }
        event_store = FileEventStore(temp_dir)
        task = WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            {"sequence": runner},
            event_store=event_store,
        ).run(TaskSession(task_id="task-a", current_stage="execute"))

        assert task.status == TaskStatus.COMPLETED
        assert [run.attempt for run in task.stage_runs] == [1, 2]
        assert "retry" in [event.event_type for event in event_store.list("task-a")]


def test_workflow_engine_failed_stage_transitions_after_retries_exhausted():
    with workspace_temp_dir() as temp_dir:
        runner = SequenceRunner([StageResultStatus.FAILED, StageResultStatus.FAILED])
        workflow = {
            "entry": "execute",
            "stages": {
                "execute": {
                    "role": "executor",
                    "runner": "sequence",
                    "max_retries": 1,
                    "on": {"failed": "stop"},
                },
                "stop": {"terminal": True, "status": "failed"},
            },
        }
        task = WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            {"sequence": runner},
        ).run(TaskSession(task_id="task-a", current_stage="execute"))

        assert task.status == TaskStatus.FAILED
        assert task.current_stage == "stop"
        assert [run.attempt for run in task.stage_runs] == [1, 2]


def test_workflow_engine_max_stage_runs_still_prevents_loops():
    with workspace_temp_dir() as temp_dir:
        workflow = {
            "entry": "loop",
            "max_stage_runs": 2,
            "stages": {
                "loop": {
                    "role": "worker",
                    "runner": "mock",
                    "on": {"success": "loop"},
                }
            },
        }
        engine = WorkflowEngine(workflow, FileArtifactStore(temp_dir), {"mock": MockRunner()})

        with pytest.raises(WorkflowLimitExceeded):
            engine.run(TaskSession(task_id="task-a", current_stage="loop"))


def test_workflow_engine_dry_run_does_not_call_runner_or_mutate_task():
    with workspace_temp_dir() as temp_dir:
        runner = SequenceRunner([StageResultStatus.FAILED])
        workflow = {
            "entry": "plan",
            "stages": {
                "plan": {
                    "role": "planner",
                    "runner": "sequence",
                    "on": {"success": "execute"},
                },
                "execute": {
                    "role": "executor",
                    "runner": "sequence",
                    "on": {"success": "done"},
                },
                "done": {},
            },
        }
        store = FileArtifactStore(temp_dir)
        engine = WorkflowEngine(workflow, store, {"sequence": runner})
        task = TaskSession(task_id="task-a", current_stage="plan")

        assert engine.dry_run(task) == ["plan", "execute", "done"]
        assert runner.calls == 0
        assert task.current_stage == "plan"
        assert task.status == TaskStatus.PENDING
        assert store.list_artifacts("task-a") == []


def test_workflow_engine_rejects_undeclared_output_artifact_and_records_event():
    with workspace_temp_dir() as temp_dir:
        event_store = FileEventStore(temp_dir)
        runner = ArtifactRunner(
            Artifact(
                task_id="task-a",
                artifact_id="extra",
                stage_id="plan",
                name="extra",
                kind="json",
                content={},
            )
        )
        workflow = {
            "entry": "plan",
            "stages": {
                "plan": {
                    "role": "planner",
                    "runner": "bad",
                    "outputs": ["plan"],
                    "on": {"success": "done"},
                },
                "done": {},
            },
        }
        engine = WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            {"bad": runner},
            event_store=event_store,
        )

        with pytest.raises(BoundaryValidationError, match="not declared"):
            engine.run(TaskSession(task_id="task-a", current_stage="plan"))

        assert "boundary_violation" in [
            event.event_type for event in event_store.list("task-a")
        ]


def test_workflow_engine_rejects_cross_task_output_artifact():
    with workspace_temp_dir() as temp_dir:
        runner = ArtifactRunner(
            Artifact(
                task_id="task-b",
                artifact_id="plan",
                stage_id="plan",
                name="plan",
                kind="json",
                content={},
            )
        )
        workflow = {
            "entry": "plan",
            "stages": {
                "plan": {
                    "role": "planner",
                    "runner": "bad",
                    "outputs": ["plan"],
                    "on": {"success": "done"},
                },
                "done": {},
            },
        }
        engine = WorkflowEngine(workflow, FileArtifactStore(temp_dir), {"bad": runner})

        with pytest.raises(BoundaryValidationError, match="belongs to"):
            engine.run(TaskSession(task_id="task-a", current_stage="plan"))


def test_mock_runner_failure_results_include_runner_error():
    failed = MockRunner(StageResultStatus.FAILED).run(
        type("Context", (), {"task_id": "task-a", "stage_id": "plan", "expected_outputs": [], "input_artifacts": []})()
    )
    needs_human = MockRunner(StageResultStatus.NEEDS_HUMAN).run(
        type("Context", (), {"task_id": "task-a", "stage_id": "plan", "expected_outputs": [], "input_artifacts": []})()
    )

    assert failed.failure_type == FailureType.RUNNER_ERROR
    assert failed.runner_error is not None
    assert failed.runner_error.message == "mock failure"
    assert needs_human.failure_type == FailureType.NEEDS_HUMAN
    assert needs_human.runner_error is not None
