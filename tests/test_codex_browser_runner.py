from agent_workflow_sdk import (
    BoundaryValidator,
    CodexBrowserCheckFakeRunner,
    ContextPackage,
    RunnerRegistry,
    StageResultStatus,
    TaskSession,
    register_codex_browser_fake_runner,
)
from agent_workflow_sdk.validation.boundary_validator import BoundaryValidationError


def _context(**overrides):
    base = {
        "task_id": "task-a",
        "stage_id": "browser_check",
        "role": "browser_tester",
        "runner": "codex_browser_fake",
        "sandbox": "read_only",
        "expected_outputs": ["browser_test_result"],
        "allowed_artifact_schemas": ["browser_test_result"],
        "role_allowed_actions": ["inspect_context", "read_artifacts"],
        "role_forbidden_actions": [
            "write_workspace",
            "use_browser_without_authorization",
            "call_external_api",
        ],
    }
    base.update(overrides)
    return ContextPackage(**base)


def test_codex_browser_fake_runner_capabilities_are_local_only():
    capabilities = CodexBrowserCheckFakeRunner().capabilities

    assert capabilities.runner_name == "codex_browser_fake"
    assert capabilities.supported_roles == ["browser_tester"]
    assert "read_only" in capabilities.supported_sandboxes
    assert capabilities.can_write_workspace is False
    assert capabilities.can_use_browser is False
    assert capabilities.can_call_external_api is False


def test_codex_browser_fake_runner_generates_browser_test_result():
    result = CodexBrowserCheckFakeRunner().run(_context())

    assert result.status is StageResultStatus.SUCCESS
    assert result.message == "codex browser fake check completed"
    artifact = result.artifacts[0]
    assert artifact.schema == "browser_test_result"
    assert artifact.content["status"] == "passed"
    assert artifact.content["tested_url"] == "about:blank"
    assert artifact.content["issues"] == []
    assert artifact.content["screenshots"] == []
    assert artifact.content["console_errors"] == []
    assert artifact.content["network_errors"] == []
    assert artifact.content["summary"]


def test_boundary_validator_accepts_fake_browser_check_without_browser_requirement():
    registry = register_codex_browser_fake_runner(RunnerRegistry())

    BoundaryValidator().validate_context(
        TaskSession(task_id="task-a", current_stage="browser_check"),
        _context(),
        registry,
    )


def test_boundary_validator_rejects_fake_browser_check_with_browser_requirement():
    registry = register_codex_browser_fake_runner(RunnerRegistry())

    try:
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="browser_check"),
            _context(requires_browser=True),
            registry,
        )
    except BoundaryValidationError as exc:
        assert "browser" in str(exc)
    else:
        raise AssertionError(
            "fake browser contract harness must not satisfy browser access"
        )
