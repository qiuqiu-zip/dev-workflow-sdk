import json

import pytest

from agent_workflow_sdk import (
    Artifact,
    BoundaryValidator,
    ContextMemory,
    CodexReadOnlyRunner,
    ContextPackage,
    RunnerRegistry,
    StageResultStatus,
    TaskSession,
    register_codex_readonly_runner,
)
from agent_workflow_sdk.core.enums import FailureType
from agent_workflow_sdk.runners.codex_error_classifier import (
    classify_codex_runtime_error,
)
from agent_workflow_sdk.validation.boundary_validator import BoundaryValidationError


def _context(**overrides):
    base = {
        "task_id": "task-a",
        "stage_id": "investigate",
        "role": "investigator",
        "runner": "codex_readonly",
        "sandbox": "read_only",
        "expected_outputs": ["code_investigation"],
        "allowed_artifact_schemas": ["code_investigation"],
        "role_allowed_actions": ["inspect_context", "read_artifacts"],
        "role_forbidden_actions": [
            "write_workspace",
            "use_browser",
            "call_external_api",
        ],
    }
    base.update(overrides)
    return ContextPackage(**base)


def test_codex_readonly_runner_capabilities_are_read_only():
    capabilities = CodexReadOnlyRunner().capabilities

    assert capabilities.runner_name == "codex_readonly"
    assert capabilities.supported_roles == ["investigator", "developer_consultant"]
    assert capabilities.supported_sandboxes == ["read_only"]
    assert capabilities.can_read_workspace is True
    assert capabilities.can_write_workspace is False
    assert capabilities.can_use_browser is False
    assert capabilities.can_call_external_api is False
    assert capabilities.supports_streaming is False
    assert capabilities.supports_resume is False


def test_codex_readonly_runner_without_executor_fails_safely():
    result = CodexReadOnlyRunner().run(_context())

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.RUNNER_ERROR
    assert result.runner_error is not None
    assert "not configured" in result.runner_error.message


def test_codex_readonly_prompt_contains_boundaries_and_input_artifacts():
    artifact = Artifact(
        task_id="task-a",
        artifact_id="plan",
        stage_id="plan",
        name="plan",
        kind="json",
        schema="investigation_plan",
        content={"steps": ["inspect runner contracts"]},
    )
    prompt = CodexReadOnlyRunner().build_prompt(
        _context(input_artifacts=[artifact])
    )

    assert "task-a" in prompt
    assert "investigate" in prompt
    assert "read_only" in prompt
    assert "write_workspace" in prompt
    assert "inspect runner contracts" in prompt
    assert "Do not modify files" in prompt
    assert "Do not use browser automation" in prompt
    assert "Do not call external APIs" in prompt
    assert "tokens" in prompt
    assert "background context and upstream artifacts" in prompt
    assert "inspect relevant source, config, test, and example files" in prompt
    assert "actual inspected workspace files" in prompt


def test_codex_readonly_prompt_prioritizes_investigation_plan():
    artifact = Artifact(
        task_id="task-a",
        artifact_id="plan-investigation_plan",
        stage_id="plan",
        name="investigation_plan",
        kind="investigation_plan",
        schema="investigation_plan",
        content={"steps": [{"id": "inspect_runner"}]},
    )
    prompt = CodexReadOnlyRunner().build_prompt(
        _context(input_artifacts=[artifact])
    )

    assert "Prioritize any investigation_plan artifact" in prompt
    assert "investigation_plan_artifacts" in prompt
    assert "inspect_runner" in prompt


def test_codex_readonly_prompt_mentions_workspace_probe_targets():
    prompt = CodexReadOnlyRunner().build_prompt(_context())

    assert "pyproject.toml" in prompt
    assert "src/agent_workflow_sdk" in prompt
    assert "tests" in prompt
    assert "examples" in prompt


def test_codex_readonly_prompt_hardens_must_inspect_contract():
    requirement = Artifact(
        task_id="task-a",
        artifact_id="requirement_snapshot",
        stage_id="input",
        name="requirement_snapshot",
        kind="requirement_snapshot",
        schema="requirement_snapshot",
        content={"must_inspect_paths": ["src/required.js"]},
    )
    prompt = CodexReadOnlyRunner().build_prompt(
        _context(input_artifacts=[requirement])
    )

    assert "every must_inspect_paths entry is a required target" in prompt
    assert "must include every required target path" in prompt
    assert "only as fallback probe targets" in prompt
    assert "uninspected_required_targets" in prompt


def test_codex_readonly_prompt_includes_context_memory():
    memory = ContextMemory(
        requirement_summary="Read context memory",
        target_files=["src/context.py"],
        must_inspect_paths=["src/context.py"],
        blocker="resume needed",
        resume_point="readback",
    )
    prompt = CodexReadOnlyRunner().build_prompt(_context(context_memory=memory))

    assert '"context_memory": {' in prompt
    assert '"target_files": [' in prompt
    assert '"src/context.py"' in prompt
    assert '"resume_point": "readback"' in prompt


def test_codex_readonly_runner_parses_fake_executor_output():
    def fake_executor(prompt, context):
        assert "read_only" in prompt
        assert context.task_id == "task-a"
        return json.dumps(
            {
                "files": ["src/agent_workflow_sdk/runners/base.py"],
                "findings": ["BaseRunner is the runner entry point."],
                "logic_summary": "A fake deterministic investigation.",
                "risks": [],
            }
        )

    result = CodexReadOnlyRunner(executor=fake_executor).run(_context())

    assert result.status is StageResultStatus.SUCCESS
    assert len(result.artifacts) == 1
    artifact = result.artifacts[0]
    assert artifact.task_id == "task-a"
    assert artifact.stage_id == "investigate"
    assert artifact.name == "code_investigation"
    assert artifact.schema == "code_investigation"
    assert artifact.content["files"] == ["src/agent_workflow_sdk/runners/base.py"]
    assert artifact.content["findings"] == ["BaseRunner is the runner entry point."]


def test_codex_readonly_runner_rejects_empty_workspace_file_list():
    def executor(prompt, context):
        return json.dumps(
            {
                "files": [],
                "findings": [
                    {
                        "summary": "Could not inspect workspace files in this stage.",
                        "details": "artifact-only reasoning",
                    }
                ],
                "plan_mapping": {
                    "inspect_entry_points": {"status": "blocked"},
                    "inspect_contracts": {"status": "blocked"},
                },
            }
        )

    result = CodexReadOnlyRunner(executor=executor).run(
        _context(
            expected_outputs=[
                "code_investigation",
                "blocked_report",
                "incomplete_report",
            ],
            allowed_artifact_schemas=[
                "code_investigation",
                "blocked_report",
                "incomplete_report",
            ],
        )
    )

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.VALIDATION_ERROR
    artifact = result.artifacts[0]
    assert artifact.schema == "incomplete_report"
    assert "workspace inspection remained blocked" in artifact.content["reason"]


def test_codex_readonly_runner_rejects_nested_schema_mismatch():
    result = CodexReadOnlyRunner(
        executor=lambda prompt, context: json.dumps(
            {
                "files": ["src/agent_workflow_sdk/runners/base.py"],
                "findings": ["BaseRunner is the runner entry point."],
                "schema": "incomplete_report",
            }
        )
    ).run(
        _context(
            expected_outputs=["code_investigation", "incomplete_report"],
            allowed_artifact_schemas=["code_investigation", "incomplete_report"],
        )
    )

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.VALIDATION_ERROR
    assert result.runner_error is not None
    assert "content schema" in result.runner_error.message
    artifact = result.artifacts[0]
    assert artifact.schema == "incomplete_report"
    assert "content schema" in artifact.content["reason"]


def test_codex_readonly_runner_rejects_non_json_executor_output():
    result = CodexReadOnlyRunner(executor=lambda prompt, context: "not json").run(
        _context()
    )

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.VALIDATION_ERROR
    assert result.runner_error is not None
    assert "valid JSON" in result.runner_error.message


def test_codex_readonly_runner_emits_incomplete_report_for_invalid_json():
    result = CodexReadOnlyRunner(executor=lambda prompt, context: "not json").run(
        _context(
            expected_outputs=["code_investigation", "incomplete_report"],
            allowed_artifact_schemas=["code_investigation", "incomplete_report"],
        )
    )

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.VALIDATION_ERROR
    assert result.runner_error is not None
    artifact = result.artifacts[0]
    assert artifact.schema == "incomplete_report"
    assert artifact.content["blocked_at"] == "investigate"
    assert "valid JSON" in artifact.content["reason"]


def test_codex_readonly_runner_rejects_missing_required_fields():
    result = CodexReadOnlyRunner(
        executor=lambda prompt, context: json.dumps({"files": []})
    ).run(_context())

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.VALIDATION_ERROR
    assert result.runner_error is not None
    assert "findings" in result.runner_error.message


def test_codex_readonly_runner_emits_incomplete_report_when_declared():
    result = CodexReadOnlyRunner(
        executor=lambda prompt, context: json.dumps({"files": []})
    ).run(
        _context(
            expected_outputs=["code_investigation", "incomplete_report"],
            allowed_artifact_schemas=["code_investigation", "incomplete_report"],
        )
    )

    assert result.status is StageResultStatus.FAILED
    artifact = result.artifacts[0]
    assert artifact.schema == "incomplete_report"
    assert artifact.content["blocked_at"] == "investigate"
    assert artifact.content["missing_artifacts"] == ["findings"]


def test_codex_readonly_runner_rejects_missing_must_inspect_target():
    requirement = Artifact(
        task_id="task-a",
        artifact_id="requirement_snapshot",
        stage_id="input",
        name="requirement_snapshot",
        kind="requirement_snapshot",
        schema="requirement_snapshot",
        content={
            "must_inspect_paths": [
                "src/crawler_platform/flow_closure.py"
            ]
        },
    )
    result = CodexReadOnlyRunner(
        executor=lambda prompt, context: json.dumps(
            {
                "files": ["src/router/index.js"],
                "findings": ["inspected generic router only"],
            }
        )
    ).run(
        _context(
            input_artifacts=[requirement],
            expected_outputs=["code_investigation", "incomplete_report"],
            allowed_artifact_schemas=["code_investigation", "incomplete_report"],
        )
    )

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.VALIDATION_ERROR
    artifact = result.artifacts[0]
    assert artifact.schema == "incomplete_report"
    assert "must_inspect_paths" in artifact.content["reason"]


def test_codex_readonly_runner_rejects_missing_any_must_inspect_target():
    requirement = Artifact(
        task_id="task-a",
        artifact_id="requirement_snapshot",
        stage_id="input",
        name="requirement_snapshot",
        kind="requirement_snapshot",
        schema="requirement_snapshot",
        content={
            "must_inspect_paths": [
                "src/required-a.js",
                "src/required-b.js",
            ]
        },
    )
    result = CodexReadOnlyRunner(
        executor=lambda prompt, context: json.dumps(
            {
                "files": ["src/required-a.js"],
                "findings": ["inspected only one required target"],
            }
        )
    ).run(
        _context(
            input_artifacts=[requirement],
            expected_outputs=["code_investigation", "incomplete_report"],
            allowed_artifact_schemas=["code_investigation", "incomplete_report"],
        )
    )

    assert result.status is StageResultStatus.FAILED
    artifact = result.artifacts[0]
    assert artifact.schema == "incomplete_report"
    assert "src/required-b.js" in artifact.content["reason"]


def test_codex_readonly_runner_reports_target_preflight_failure():
    result = CodexReadOnlyRunner(
        executor=lambda prompt, context: json.dumps(
            {
                "files": [],
                "findings": ["local required target preflight failed"],
                "target_preflight_status": "failed",
            }
        )
    ).run(
        _context(
            expected_outputs=["code_investigation", "incomplete_report"],
            allowed_artifact_schemas=["code_investigation", "incomplete_report"],
        )
    )

    assert result.status is StageResultStatus.FAILED
    artifact = result.artifacts[0]
    assert artifact.schema == "incomplete_report"
    assert "preflight failed" in artifact.content["reason"]


def test_codex_readonly_runner_emits_sqlite_blocked_report_on_executor_runtime_error():
    def failing_executor(prompt, context):
        raise RuntimeError(
            "failed to initialize sqlite state runtime under "
            r"C:\Users\admin\.codex: attempt to write a readonly database"
        )

    result = CodexReadOnlyRunner(executor=failing_executor).run(
        _context(
            expected_outputs=[
                "code_investigation",
                "blocked_report",
                "incomplete_report",
            ],
            allowed_artifact_schemas=[
                "code_investigation",
                "blocked_report",
                "incomplete_report",
            ],
        )
    )

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.RUNNER_ERROR
    assert result.runner_error is not None
    assert "readonly database" in result.runner_error.message
    artifact = result.artifacts[0]
    assert artifact.schema == "blocked_report"
    assert artifact.content["blocked_at"] == "investigate"
    assert "readonly database" in artifact.content["reason"]
    assert artifact.content["missing_artifacts"] == ["code_investigation"]
    assert "state/sqlite" in artifact.content["next_action"]
    assert artifact.content["retryable"] is False
    assert result.runner_error.details["error_category"] == "state_sqlite_readonly"


def test_codex_readonly_runner_emits_api_stream_disconnect_blocked_report():
    def failing_executor(prompt, context):
        raise RuntimeError(
            "stream disconnected before completion: error sending request for "
            "url (https://api.openai.com/v1/responses)"
        )

    result = CodexReadOnlyRunner(executor=failing_executor).run(
        _context(
            expected_outputs=[
                "code_investigation",
                "blocked_report",
                "incomplete_report",
            ],
            allowed_artifact_schemas=[
                "code_investigation",
                "blocked_report",
                "incomplete_report",
            ],
        )
    )

    assert result.status is StageResultStatus.FAILED
    assert result.failure_type is FailureType.RUNNER_ERROR
    assert result.runner_error is not None
    artifact = result.artifacts[0]
    assert artifact.schema == "blocked_report"
    assert artifact.content["blocked_at"] == "investigate"
    assert "stream disconnected before completion" in artifact.content["reason"]
    assert artifact.content["missing_artifacts"] == ["code_investigation"]
    assert "network/proxy/base_url/endpoint" in artifact.content["next_action"]
    assert artifact.content["retryable"] is True
    assert result.runner_error.retryable is True
    assert result.runner_error.details["error_category"] == "api_stream_disconnect"
    assert (
        result.runner_error.details["evidence_url_or_endpoint"]
        == "https://api.openai.com/v1/responses"
    )


def test_codex_readonly_runner_emits_tmp_permission_blocked_report():
    def failing_executor(prompt, context):
        raise RuntimeError(
            r"failed to initialize runtime at C:\Users\admin\.codex\tmp\arg0"
        )

    result = CodexReadOnlyRunner(executor=failing_executor).run(
        _context(
            expected_outputs=[
                "code_investigation",
                "blocked_report",
                "incomplete_report",
            ],
            allowed_artifact_schemas=[
                "code_investigation",
                "blocked_report",
                "incomplete_report",
            ],
        )
    )

    artifact = result.artifacts[0]
    assert artifact.schema == "blocked_report"
    assert "tmp path" in artifact.content["reason"]
    assert "tmp/home path permissions" in artifact.content["next_action"]
    assert artifact.content["retryable"] is False
    assert result.runner_error.details["error_category"] == "state_tmp_permission"


@pytest.mark.parametrize(
    ("message", "category", "retryable"),
    [
        ("TransportClosedError: transport dropped", "codex_transport_closed", False),
        ("Codex process is not running", "codex_transport_closed", False),
        ("unsupported model: 54.min", "unsupported_model", False),
        ("usage limit reached for this account", "usage_or_quota_limit", True),
    ],
)
def test_codex_error_classifier_recognizes_common_runtime_failures(
    message,
    category,
    retryable,
):
    classification = classify_codex_runtime_error(message)

    assert classification.error_category == category
    assert classification.retryable is retryable


def test_boundary_validator_accepts_codex_readonly_investigator_stage():
    registry = register_codex_readonly_runner(RunnerRegistry())
    context = _context()

    BoundaryValidator().validate_context(
        TaskSession(task_id="task-a", current_stage="investigate"),
        context,
        registry,
    )


def test_boundary_validator_rejects_codex_readonly_workspace_write_stage():
    registry = register_codex_readonly_runner(RunnerRegistry())
    context = _context(sandbox="workspace_write")

    try:
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="investigate"),
            context,
            registry,
        )
    except BoundaryValidationError as exc:
        assert "sandbox" in str(exc)
    else:
        raise AssertionError("workspace_write stage should be rejected")
