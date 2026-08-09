import pytest

from agent_workflow_sdk import (
    AcceptanceGate,
    AcceptanceResult,
    AcceptanceStatus,
    Artifact,
    DeliveryContract,
    ExecutionReplayBuilder,
    FileArtifactStore,
    MockRunner,
    RevisionRequest,
    RunEvent,
    RunReportBuilder,
    RunnerRegistry,
    TaskSession,
    TaskStatus,
    WorkflowEngine,
)
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.workflow.engine import WorkflowEngineError
from tests.helpers import workspace_temp_dir


def test_acceptance_models_serialize_round_trip():
    delivery = DeliveryContract(
        contract_id="contract-a",
        task_id="task-a",
        requester_role="planner",
        supplier_role="executor",
        acceptor_role="reviewer",
        deliverable_artifacts=["execute-implementation_result"],
        deliverable_schemas=["implementation_result"],
        acceptance_criteria=["meets spec"],
        max_revision_rounds=2,
    )
    result = AcceptanceResult(
        task_id="task-a",
        contract_id="contract-a",
        status=AcceptanceStatus.NEEDS_REVISION,
        summary="needs changes",
        issues=["missing test"],
        requested_changes=["add test"],
    )
    revision = RevisionRequest(
        task_id="task-a",
        contract_id="contract-a",
        from_role="reviewer",
        to_role="executor",
        source_artifacts=["execute-implementation_result"],
        requested_changes=["add test"],
        reason="acceptance failed",
    )
    gate = AcceptanceGate(
        stage_id="accept",
        result_artifact="acceptance_result",
        on_accepted="done",
        on_needs_revision="repair_loop",
        max_revision_rounds=2,
    )

    assert DeliveryContract.from_dict(delivery.to_dict()).to_dict() == delivery.to_dict()
    assert AcceptanceResult.from_dict(result.to_dict()).to_dict() == result.to_dict()
    assert RevisionRequest.from_dict(revision.to_dict()).to_dict() == revision.to_dict()
    assert AcceptanceGate.from_dict(gate.to_dict()).to_dict() == gate.to_dict()


def test_acceptance_status_enum_values_are_separate_from_stage_status():
    assert AcceptanceStatus.ACCEPTED.value == "accepted"
    assert AcceptanceStatus.NEEDS_REVISION.value == "needs_revision"
    assert AcceptanceStatus.REJECTED.value == "rejected"
    assert AcceptanceStatus.NEEDS_HUMAN.value == "needs_human"


def _acceptance_workflow(status="accepted", outputs=None):
    outputs = outputs or ["acceptance_result"]
    return {
        "entry": "accept",
        "max_stage_runs": 3,
        "stages": {
            "accept": {
                "role": "reviewer",
                "runner": "mock",
                "outputs": outputs,
                "allowed_artifact_schemas": ["acceptance_result"],
                "metadata": {"mock_acceptance_status": status},
                "acceptance": {
                    "result_artifact": "acceptance_result",
                    "on_accepted": "accepted_done",
                    "on_needs_revision": "repair_loop",
                    "on_rejected": "rejected_done",
                    "on_needs_human": "human_review",
                },
            },
            "accepted_done": {"terminal": True},
            "repair_loop": {"terminal": True},
            "rejected_done": {"terminal": True, "status": "failed"},
            "human_review": {"terminal": True, "status": "needs_human"},
        },
    }


def _revision_loop_workflow(max_revision_rounds, with_contract=False):
    acceptance = {
        "result_artifact": "acceptance_result",
        "on_accepted": "accepted_done",
        "on_needs_revision": "repair_loop",
        "on_rejected": "rejected_done",
        "on_needs_human": "human_review",
        "max_revision_rounds": max_revision_rounds,
    }
    if with_contract:
        acceptance["contract"] = {
            "contract_id": "implementation-contract",
            "requester_role": "planner",
            "supplier_role": "executor",
            "acceptor_role": "reviewer",
            "deliverable_artifacts": ["execute-implementation_result"],
            "deliverable_schemas": ["implementation_result"],
            "acceptance_criteria": ["must satisfy change_plan"],
            "revision_schema": "revision_request",
            "max_revision_rounds": max_revision_rounds,
        }
    return {
        "entry": "accept",
        "max_stage_runs": 6,
        "stages": {
            "accept": {
                "role": "reviewer",
                "runner": "mock",
                "outputs": ["acceptance_result"],
                "allowed_artifact_schemas": ["acceptance_result"],
                "metadata": {"mock_acceptance_status": "needs_revision"},
                "acceptance": acceptance,
            },
            "repair_loop": {
                "role": "executor",
                "runner": "mock",
                "outputs": ["revision_request"],
                "allowed_artifact_schemas": ["revision_request"],
                "on": {"success": "accept"},
            },
            "accepted_done": {"terminal": True},
            "rejected_done": {"terminal": True, "status": "failed"},
            "human_review": {"terminal": True, "status": "needs_human"},
        },
    }


@pytest.mark.parametrize(
    "status,target,event_type,task_status",
    [
        ("accepted", "accepted_done", "acceptance_accepted", TaskStatus.COMPLETED),
        (
            "needs_revision",
            "repair_loop",
            "acceptance_needs_revision",
            TaskStatus.COMPLETED,
        ),
        ("rejected", "rejected_done", "acceptance_rejected", TaskStatus.FAILED),
        (
            "needs_human",
            "human_review",
            "acceptance_needs_human",
            TaskStatus.NEEDS_HUMAN,
        ),
    ],
)
def test_workflow_engine_routes_by_acceptance_result(
    status,
    target,
    event_type,
    task_status,
):
    with workspace_temp_dir() as temp_dir:
        artifact_store = FileArtifactStore(temp_dir)
        event_store = FileEventStore(temp_dir)
        engine = WorkflowEngine(
            _acceptance_workflow(status),
            artifact_store,
            RunnerRegistry.with_defaults(),
            event_store=event_store,
        )

        task = engine.run(TaskSession(task_id="task-a", current_stage="accept"))

        assert task.current_stage == target
        assert task.status is task_status
        assert task.stage_runs[0].status.value == "success"
        events = event_store.list("task-a")
        acceptance_event = [event for event in events if event.event_type == event_type][0]
        assert acceptance_event.metadata["status"] == status


def test_revision_round_without_limit_routes_to_revision_path():
    with workspace_temp_dir() as temp_dir:
        workflow = _acceptance_workflow("needs_revision")
        workflow["stages"]["accept"]["acceptance"]["max_revision_rounds"] = None
        artifact_store = FileArtifactStore(temp_dir)
        event_store = FileEventStore(temp_dir)
        engine = WorkflowEngine(
            workflow,
            artifact_store,
            RunnerRegistry.with_defaults(),
            event_store=event_store,
        )

        task = engine.run(TaskSession(task_id="task-a", current_stage="accept"))

        assert task.current_stage == "repair_loop"
        event = event_store.query("task-a", event_type="acceptance_needs_revision")[0]
        assert event.metadata["revision_round"] == 1
        assert event.metadata["max_revision_rounds"] is None
        assert event.metadata["contract_id"] == "accept-contract"


def test_revision_round_zero_limit_routes_first_revision_to_rejected():
    with workspace_temp_dir() as temp_dir:
        event_store = FileEventStore(temp_dir)
        engine = WorkflowEngine(
            _revision_loop_workflow(max_revision_rounds=0),
            FileArtifactStore(temp_dir),
            RunnerRegistry.with_defaults(),
            event_store=event_store,
        )

        task = engine.run(TaskSession(task_id="task-a", current_stage="accept"))

        assert task.current_stage == "rejected_done"
        assert task.status is TaskStatus.FAILED
        event = event_store.query(
            "task-a",
            event_type="acceptance_revision_limit_exceeded",
        )[0]
        assert event.metadata["revision_round"] == 1
        assert event.metadata["max_revision_rounds"] == 0
        assert event.metadata["contract_id"] == "accept-contract"
        assert event.metadata["limit_route_status"] == "rejected"


def test_revision_round_limit_allows_first_revision_then_rejects_second():
    with workspace_temp_dir() as temp_dir:
        event_store = FileEventStore(temp_dir)
        engine = WorkflowEngine(
            _revision_loop_workflow(max_revision_rounds=1, with_contract=True),
            FileArtifactStore(temp_dir),
            RunnerRegistry.with_defaults(),
            event_store=event_store,
        )

        task = engine.run(TaskSession(task_id="task-a", current_stage="accept"))

        assert task.current_stage == "rejected_done"
        acceptance_events = [
            event
            for event in event_store.list("task-a")
            if event.event_type.startswith("acceptance_")
        ]
        assert [event.event_type for event in acceptance_events] == [
            "acceptance_needs_revision",
            "acceptance_revision_limit_exceeded",
        ]
        assert [event.metadata["revision_round"] for event in acceptance_events] == [
            1,
            2,
        ]
        assert acceptance_events[0].metadata["contract_id"] == "implementation-contract"
        assert acceptance_events[0].metadata["requester_role"] == "planner"
        assert acceptance_events[0].metadata["supplier_role"] == "executor"
        assert acceptance_events[0].metadata["acceptor_role"] == "reviewer"


def test_revision_limit_uses_needs_human_when_rejected_target_missing():
    with workspace_temp_dir() as temp_dir:
        workflow = _revision_loop_workflow(max_revision_rounds=0)
        del workflow["stages"]["accept"]["acceptance"]["on_rejected"]
        engine = WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            RunnerRegistry.with_defaults(),
        )

        task = engine.run(TaskSession(task_id="task-a", current_stage="accept"))

        assert task.current_stage == "human_review"
        assert task.status is TaskStatus.NEEDS_HUMAN


def test_revision_limit_without_rejected_or_human_target_fails_clearly():
    with workspace_temp_dir() as temp_dir:
        workflow = _revision_loop_workflow(max_revision_rounds=0)
        del workflow["stages"]["accept"]["acceptance"]["on_rejected"]
        del workflow["stages"]["accept"]["acceptance"]["on_needs_human"]
        engine = WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            RunnerRegistry.with_defaults(),
        )

        with pytest.raises(WorkflowEngineError, match="revision limit exceeded"):
            engine.run(TaskSession(task_id="task-a", current_stage="accept"))


def test_mock_runner_acceptance_result_uses_configured_contract_id():
    with workspace_temp_dir() as temp_dir:
        artifact_store = FileArtifactStore(temp_dir)
        engine = WorkflowEngine(
            _revision_loop_workflow(max_revision_rounds=0, with_contract=True),
            artifact_store,
            RunnerRegistry.with_defaults(),
        )

        engine.run(TaskSession(task_id="task-a", current_stage="accept"))

        artifact = artifact_store.read_artifact("task-a", "accept-acceptance_result")
        assert artifact.content["contract_id"] == "implementation-contract"


def test_workflow_engine_missing_acceptance_result_fails_clearly():
    with workspace_temp_dir() as temp_dir:
        workflow = _acceptance_workflow(outputs=["other_output"])
        workflow["stages"]["accept"]["allowed_artifact_schemas"] = []
        engine = WorkflowEngine(
            workflow,
            FileArtifactStore(temp_dir),
            {"mock": MockRunner()},
        )

        with pytest.raises(WorkflowEngineError, match="acceptance result artifact"):
            engine.run(TaskSession(task_id="task-a", current_stage="accept"))


def test_run_report_builder_summarizes_acceptance_artifacts():
    task = TaskSession(
        task_id="task-a",
        current_stage="repair_loop",
        status=TaskStatus.COMPLETED,
    )
    acceptance_artifact = Artifact(
        task_id="task-a",
        artifact_id="accept-acceptance_result",
        stage_id="accept",
        name="acceptance_result",
        kind="acceptance_result",
        schema="acceptance_result",
        content={
            "status": "needs_revision",
            "summary": "revise",
            "issues": ["issue"],
            "requested_changes": ["change"],
        },
    )
    revision_artifact = Artifact(
        task_id="task-a",
        artifact_id="accept-revision_request",
        stage_id="accept",
        name="revision_request",
        kind="revision_request",
        schema="revision_request",
        content={"requested_changes": ["change"], "reason": "revise"},
    )

    report = RunReportBuilder().build_dict(
        task,
        artifacts=[acceptance_artifact, revision_artifact],
        events=[
            RunEvent(
                task_id="task-a",
                stage_id="accept",
                stage_run_id="run-1",
                event_type="acceptance_needs_revision",
                message="acceptance needs_revision",
                metadata={
                    "status": "needs_revision",
                    "contract_id": "contract-a",
                    "revision_round": 1,
                    "max_revision_rounds": 2,
                    "requester_role": "planner",
                    "supplier_role": "executor",
                    "acceptor_role": "reviewer",
                },
            )
        ],
    )
    markdown = RunReportBuilder().build_markdown(
        task,
        artifacts=[acceptance_artifact, revision_artifact],
        events=[
            RunEvent(
                task_id="task-a",
                stage_id="accept",
                stage_run_id="run-1",
                event_type="acceptance_needs_revision",
                message="acceptance needs_revision",
                metadata={
                    "status": "needs_revision",
                    "contract_id": "contract-a",
                    "revision_round": 1,
                    "max_revision_rounds": 2,
                    "requester_role": "planner",
                    "supplier_role": "executor",
                    "acceptor_role": "reviewer",
                },
            )
        ],
    )

    assert report["acceptance"]["status_counts"]["needs_revision"] == 1
    assert len(report["acceptance"]["revision_requests"]) == 1
    assert report["acceptance"]["revision_rounds"][0]["revision_round"] == 1
    assert report["acceptance"]["contracts"][0]["contract_id"] == "contract-a"
    assert "## Acceptance" in markdown
    assert "needs_revision" in markdown
    assert "Revision rounds" in markdown


def test_execution_replay_builder_surfaces_acceptance_events():
    task = TaskSession(
        task_id="task-a",
        current_stage="done",
        status=TaskStatus.COMPLETED,
    )
    event = RunEvent(
        task_id="task-a",
        stage_id="accept",
        stage_run_id="run-1",
        event_type="acceptance_accepted",
        message="acceptance accepted",
        metadata={
            "status": "accepted",
            "contract_id": "contract-a",
            "revision_round": 1,
            "max_revision_rounds": 2,
            "revision_limit_exceeded": False,
        },
    )

    replay = ExecutionReplayBuilder().build_dict(task, events=[event])
    markdown = ExecutionReplayBuilder().build_markdown(task, events=[event])

    assert replay["acceptance_events"][0]["event_type"] == "acceptance_accepted"
    assert "## Acceptance Events" in markdown
    assert "acceptance_accepted" in markdown
    assert "round=1/2" in markdown
