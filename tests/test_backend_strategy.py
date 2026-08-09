import pytest

from agent_workflow_sdk import (
    BackendExecutionRequest,
    BackendRegistry,
    BoundaryValidator,
    CodexSdkBackend,
    ContextBuilder,
    ContextPackage,
    LocalBackend,
    MockBackend,
    OpenAIResponsesApiBackend,
    RunnerRegistry,
    TaskSession,
    backend_selection_for_stage,
    default_backend_role_for_stage,
    default_backend_for_stage,
    safe_payload_violation,
)
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.validation.boundary_validator import BoundaryValidationError
from tests.helpers import workspace_temp_dir


def test_default_backend_registry_contains_strategy_backends():
    registry = BackendRegistry.with_defaults()

    assert registry.has("local")
    assert registry.has("mock")
    assert registry.has("codex_sdk")
    assert registry.has("openai_responses_api")
    assert isinstance(registry.get_backend("local"), LocalBackend)
    assert isinstance(registry.get_backend("mock"), MockBackend)
    assert isinstance(registry.get_backend("codex_sdk"), CodexSdkBackend)
    assert isinstance(
        registry.get_backend("openai_responses_api"),
        OpenAIResponsesApiBackend,
    )
    assert registry.get_capabilities("openai_responses_api").can_call_external_api
    assert not registry.get_capabilities("openai_responses_api").can_write_workspace


@pytest.mark.parametrize(
    ("role", "runner", "backend"),
    [
        ("change_planner", "change_planner", "openai_responses_api"),
        ("reviewer", "reviewer_gate", "openai_responses_api"),
        ("reporter", "final_safe_conclusion", "openai_responses_api"),
        ("investigator", "codex_readonly", "codex_sdk"),
        ("executor", "mock", "mock"),
        ("planner", "mock", "mock"),
        ("validator", "local_validation", "local"),
    ],
)
def test_default_backend_for_stage(role, runner, backend):
    assert default_backend_for_stage(role, runner) == backend


@pytest.mark.parametrize(
    ("role", "runner", "backend", "backend_role"),
    [
        ("change_planner", "change_planner", "openai_responses_api", "planner"),
        ("reviewer", "reviewer_gate", "openai_responses_api", "reviewer"),
        ("reporter", "final_safe_conclusion", "openai_responses_api", "reporter"),
        ("planner", "mock", "mock", "actor"),
    ],
)
def test_default_backend_role_for_stage(role, runner, backend, backend_role):
    assert default_backend_role_for_stage(role, runner, backend) == backend_role


def test_backend_selection_for_stage_includes_default_capabilities():
    selection = backend_selection_for_stage("reviewer", "reviewer_gate")

    assert selection.backend == "openai_responses_api"
    assert selection.backend_role == "reviewer"
    assert selection.backend_input_policy == "artifact_only"
    assert selection.backend_capabilities_required == ["external_api"]


def test_context_builder_adds_default_backend_selection():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        context = ContextBuilder(store).build(
            TaskSession(task_id="task-a", current_stage="review"),
            "review",
            {
                "role": "reviewer",
                "runner": "reviewer_gate",
                "sandbox": "read_only",
            },
        )

    assert context.backend == "openai_responses_api"
    assert context.backend_role == "reviewer"
    assert context.backend_input_policy == "artifact_only"
    assert context.backend_capabilities_required == ["external_api"]


def test_openai_responses_api_backend_is_fake_and_artifact_only():
    backend = BackendRegistry.with_defaults().get_backend("openai_responses_api")
    result = backend.execute(
        BackendExecutionRequest(
            stage_id="reviewer_gate",
            role="reviewer",
            input_policy="artifact_only",
            payload={"summary": "safe artifact summary"},
        )
    )

    assert result.status == "ok"
    assert result.output["external_model_call"] is False


@pytest.mark.parametrize(
    ("backend_request", "error"),
    [
        (
            BackendExecutionRequest(
                stage_id="reviewer_gate",
                role="reviewer",
                input_policy="raw_workspace_allowed",
                payload={"summary": "safe"},
            ),
            "input_policy_unsupported",
        ),
        (
            BackendExecutionRequest(
                stage_id="workspace_write",
                role="workspace_writer",
                input_policy="artifact_only",
                payload={"summary": "safe"},
            ),
            "stage_role_unsupported",
        ),
        (
            BackendExecutionRequest(
                stage_id="reviewer_gate",
                role="reviewer",
                sandbox="workspace_write",
                input_policy="artifact_only",
                payload={"summary": "safe"},
            ),
            "sandbox_unsupported",
        ),
        (
            BackendExecutionRequest(
                stage_id="reviewer_gate",
                role="reviewer",
                input_policy="artifact_only",
                required_capabilities=["shell"],
                payload={"summary": "safe"},
            ),
            "capability_unsupported",
        ),
        (
            BackendExecutionRequest(
                stage_id="reviewer_gate",
                role="reviewer",
                input_policy="artifact_only",
                payload={"raw_workspace": "not allowed"},
            ),
            "unsafe_payload",
        ),
    ],
)
def test_openai_responses_api_backend_rejects_unsafe_modes(backend_request, error):
    backend = BackendRegistry.with_defaults().get_backend("openai_responses_api")

    assert backend.execute(backend_request).failure_code == error


def test_codex_sdk_backend_does_not_execute_real_call_by_default():
    backend = BackendRegistry.with_defaults().get_backend("codex_sdk")
    result = backend.execute(
        BackendExecutionRequest(stage_id="investigate", role="investigator")
    )

    assert result.status == "blocked"
    assert result.failure_code == "real_call_disabled"


def test_safe_payload_violation_scans_nested_payload():
    assert safe_payload_violation({"nested": {"token_value": "redacted"}}) == "token"
    assert safe_payload_violation({"summary": "artifact only"}) is None


def test_boundary_validator_accepts_artifact_only_openai_reviewer_backend():
    context = ContextPackage(
        task_id="task-a",
        stage_id="review",
        role="reviewer",
        runner="mock",
        sandbox="read_only",
        backend="openai_responses_api",
        backend_role="reviewer",
        backend_input_policy="artifact_only",
        backend_capabilities_required=["external_api"],
        requires_external_api=False,
    )

    BoundaryValidator().validate_context(
        TaskSession(task_id="task-a", current_stage="review"),
        context,
        RunnerRegistry.with_defaults(),
    )


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"sandbox": "workspace_write"}, "workspace_write"),
        ({"backend_capabilities_required": ["shell"]}, "shell"),
        ({"backend_capabilities_required": ["browser"]}, "browser"),
        ({"backend_input_policy": "raw_workspace_allowed"}, "input policy"),
    ],
)
def test_boundary_validator_rejects_openai_backend_for_actionful_capabilities(
    overrides,
    error,
):
    values = {
        "task_id": "task-a",
        "stage_id": "review",
        "role": "reviewer",
        "runner": "mock",
        "sandbox": "read_only",
        "backend": "openai_responses_api",
        "backend_role": "reviewer",
        "backend_input_policy": "artifact_only",
    }
    values.update(overrides)
    context = ContextPackage(**values)

    with pytest.raises(BoundaryValidationError, match=error):
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="review"),
            context,
            RunnerRegistry.with_defaults(),
        )


def test_boundary_validator_accepts_codex_sdk_workspace_write_when_declared():
    context = ContextPackage(
        task_id="task-a",
        stage_id="write",
        role="executor",
        runner="mock",
        sandbox="workspace_write",
        backend="codex_sdk",
        backend_role="actor",
        backend_input_policy="bounded_workspace_probe",
        backend_capabilities_required=["workspace_write", "shell"],
    )

    BoundaryValidator().validate_context(
        TaskSession(task_id="task-a", current_stage="write"),
        context,
        RunnerRegistry.with_defaults(),
    )
