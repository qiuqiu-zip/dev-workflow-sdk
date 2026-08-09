from agent_workflow_sdk import (
    Artifact,
    BackendCapabilities,
    BackendSelection,
    ContextMemory,
    ContextPackage,
    FailureType,
    RoleSession,
    RunnerError,
    StageResult,
    StageResultStatus,
    TaskSession,
    TaskStatus,
)


def test_task_and_artifact_serialization_round_trip():
    role = RoleSession(
        task_id="task-1",
        role_id="planner-1",
        role="planner",
        runner="mock",
        skill="planning",
    )
    task = TaskSession(
        task_id="task-1",
        current_stage="plan",
        status=TaskStatus.RUNNING,
        roles=[role],
    )
    artifact = Artifact(
        task_id="task-1",
        artifact_id="plan-json",
        stage_id="plan",
        name="plan",
        kind="json",
        content={"steps": ["inspect"]},
    )
    result = StageResult(
        task_id="task-1",
        stage_id="plan",
        status=StageResultStatus.SUCCESS,
        artifacts=[artifact],
        message="ok",
    )

    assert TaskSession.from_dict(task.to_dict()).to_dict() == task.to_dict()
    assert Artifact.from_dict(artifact.to_dict()).to_dict() == artifact.to_dict()
    assert StageResult.from_dict(result.to_dict()).to_dict() == result.to_dict()


def test_stage_result_serializes_failure_type():
    runner_error = RunnerError(
        failure_type=FailureType.RUNNER_ERROR,
        message="failed",
        runner_name="mock",
        stage_id="execute",
        retryable=True,
    )
    result = StageResult(
        task_id="task-1",
        stage_id="execute",
        status=StageResultStatus.FAILED,
        failure_type=FailureType.RUNNER_ERROR,
        runner_error=runner_error,
    )

    loaded = StageResult.from_dict(result.to_dict())
    assert loaded.failure_type == FailureType.RUNNER_ERROR
    assert loaded.runner_error is not None
    assert loaded.runner_error.to_dict() == runner_error.to_dict()


def test_context_package_serializes_context_memory_round_trip():
    memory = ContextMemory(
        requirement_summary="Investigate feature flow",
        constraints=["read-only"],
        target_files=["src/feature.py"],
        feature_keywords=["plan_lock"],
        must_inspect_paths=["src/feature.py"],
        upstream_artifact_refs=[
            {
                "artifact_id": "requirement_snapshot",
                "stage_id": "input",
                "name": "requirement_snapshot",
                "kind": "requirement_snapshot",
                "schema": "requirement_snapshot",
            }
        ],
        target_manifest=[
            {
                "path": "src/feature.py",
                "required": True,
                "exists": True,
                "readable": True,
            }
        ],
        blocker="",
        resume_point="",
        safety_constraints=["Do not include raw source content."],
    )
    context = ContextPackage(
        task_id="task-1",
        stage_id="plan",
        role="planner",
        runner="mock",
        context_memory=memory,
    )

    loaded = ContextPackage.from_dict(context.to_dict())

    assert loaded.to_dict() == context.to_dict()
    assert loaded.context_memory is not None
    assert loaded.context_memory.target_files == ["src/feature.py"]


def test_backend_capabilities_and_selection_round_trip():
    capabilities = BackendCapabilities(
        backend_name="openai_responses_api",
        backend_type="openai_responses_api",
        backend_roles=["planner", "reviewer"],
        supported_stage_roles=["change_planner", "reviewer"],
        supported_sandboxes=["read_only"],
        supported_input_policies=["artifact_only"],
        can_call_external_api=True,
        supports_streaming=True,
    )
    selection = BackendSelection(
        backend="openai_responses_api",
        backend_role="reviewer",
        backend_input_policy="artifact_only",
        backend_capabilities_required=["external_api"],
        model="fake-model",
    )

    assert BackendCapabilities.from_dict(capabilities.to_dict()).to_dict() == (
        capabilities.to_dict()
    )
    assert BackendSelection.from_dict(selection.to_dict()).to_dict() == (
        selection.to_dict()
    )


def test_stage_contract_and_context_package_include_backend_fields():
    context = ContextPackage(
        task_id="task-1",
        stage_id="review",
        role="reviewer",
        runner="reviewer_gate",
        backend="openai_responses_api",
        backend_role="reviewer",
        backend_input_policy="artifact_only",
        backend_capabilities_required=["external_api"],
        model="fake-model",
    )

    loaded = ContextPackage.from_dict(context.to_dict())

    assert loaded.backend == "openai_responses_api"
    assert loaded.backend_role == "reviewer"
    assert loaded.backend_input_policy == "artifact_only"
    assert loaded.backend_capabilities_required == ["external_api"]
    assert loaded.model == "fake-model"
