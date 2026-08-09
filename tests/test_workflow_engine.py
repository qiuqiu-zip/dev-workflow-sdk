from agent_workflow_sdk import (
    BaseRunner,
    ContextPackage,
    FileArtifactStore,
    MockRunner,
    StageResult,
    StageResultStatus,
    TaskSession,
    TaskStatus,
    WorkflowEngine,
)
from tests.helpers import workspace_temp_dir


class MetadataRunner(BaseRunner):
    def run(self, context: ContextPackage) -> StageResult:
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.NEEDS_HUMAN,
            metadata={"approval_id": "approval-1"},
        )


def test_workflow_engine_runs_mock_workflow_to_done():
    with workspace_temp_dir() as temp_dir:
        workflow = {
            "entry": "plan",
            "stages": {
                "plan": {
                    "role": "planner",
                    "runner": "mock",
                    "outputs": ["plan"],
                    "on": {"success": "execute"},
                },
                "execute": {
                    "role": "executor",
                    "runner": "mock",
                    "inputs": ["plan-plan"],
                    "outputs": ["implementation"],
                    "on": {"success": "done"},
                },
                "done": {"terminal": True},
            },
        }
        store = FileArtifactStore(temp_dir)
        engine = WorkflowEngine(workflow, store, {"mock": MockRunner()})
        task = TaskSession(task_id="task-a", current_stage="plan")

        result = engine.run(task)

        assert result.status == TaskStatus.COMPLETED
        assert result.current_stage == "done"
        assert [run.stage_id for run in result.stage_runs] == ["plan", "execute"]
        assert [
            artifact.artifact_id for artifact in store.list_artifacts("task-a")
        ] == [
            "execute-implementation",
            "plan-plan",
        ]


def test_workflow_engine_persists_stage_result_metadata_and_needs_human_route():
    with workspace_temp_dir() as temp_dir:
        workflow = {
            "entry": "propose",
            "stages": {
                "propose": {
                    "role": "executor",
                    "runner": "metadata",
                    "on": {"needs_human": "approval"},
                },
                "approval": {"terminal": True, "status": "needs_human"},
            },
        }
        task = WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            {"metadata": MetadataRunner()},
        ).run(TaskSession(task_id="task-metadata", current_stage="propose"))

        assert task.status == TaskStatus.NEEDS_HUMAN
        assert task.current_stage == "approval"
        assert task.metadata["approval_id"] == "approval-1"
