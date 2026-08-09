from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.helpers import workspace_temp_dir

from agent_workflow_sdk import (
    Artifact,
    BoundaryValidator,
    CodexPythonSdkExecutor,
    CodexReadOnlyRunner,
    ContextPackage,
    RunnerExecutionError,
    RunnerRegistry,
    StageResultStatus,
    TaskSession,
    register_codex_python_readonly_runner,
    register_codex_readonly_runner,
)
from agent_workflow_sdk.validation.boundary_validator import BoundaryValidationError


def _context(**overrides):
    base = {
        "task_id": "task-a",
        "stage_id": "investigate",
        "role": "investigator",
        "runner": "codex_python_readonly",
        "sandbox": "read_only",
        "expected_outputs": ["code_investigation"],
        "allowed_artifact_schemas": ["code_investigation"],
        "requires_external_api": True,
        "role_allowed_actions": ["inspect_context", "read_artifacts"],
        "role_forbidden_actions": [
            "write_workspace",
            "use_browser",
            "call_external_api_without_authorization",
        ],
    }
    base.update(overrides)
    return ContextPackage(**base)


def _patch_fake_codex(
    monkeypatch,
    response,
    *,
    supports_model: bool = True,
    supports_config: bool = False,
):
    calls = []

    if supports_config:

        class FakeCodexConfig:
            def __init__(
                self,
                *,
                config_overrides=(),
                env=None,
                cwd=None,
            ):
                self.config_overrides = config_overrides
                self.env = env
                self.cwd = cwd
                calls.append(
                    (
                        "CodexConfig",
                        {
                            "config_overrides": config_overrides,
                            "env": env,
                            "cwd": cwd,
                        },
                    )
                )

        class FakeCodexBase:
            def __init__(self, *, config=None):
                self.config = config
                if config is not None:
                    calls.append(("Codex", {"config": config}))

    else:

        class FakeCodexBase:
            pass

    if supports_model:

        class FakeThread:
            def run(
                self,
                prompt,
                *,
                approval_mode=None,
                cwd=None,
                effort=None,
                model=None,
                sandbox=None,
            ):
                calls.append(
                    (
                        "run",
                        prompt,
                        {
                            "approval_mode": approval_mode,
                            "cwd": cwd,
                            "effort": effort,
                            "model": model,
                            "sandbox": sandbox,
                        },
                    )
                )
                return response

        class FakeCodex(FakeCodexBase):
            def thread_start(
                self,
                *,
                approval_mode=None,
                base_instructions=None,
                config=None,
                cwd=None,
                model=None,
                sandbox=None,
            ):
                calls.append(
                    (
                        "thread_start",
                        {
                            "approval_mode": approval_mode,
                            "base_instructions": base_instructions,
                            "config": config,
                            "cwd": cwd,
                            "model": model,
                            "sandbox": sandbox,
                        },
                    )
                )
                return FakeThread()

    else:

        class FakeThread:
            def run(
                self,
                prompt,
                *,
                approval_mode=None,
                cwd=None,
                sandbox=None,
            ):
                calls.append(
                    (
                        "run",
                        prompt,
                        {
                            "approval_mode": approval_mode,
                            "cwd": cwd,
                            "sandbox": sandbox,
                        },
                    )
                )
                return response

        class FakeCodex(FakeCodexBase):
            def thread_start(
                self,
                *,
                approval_mode=None,
                base_instructions=None,
                cwd=None,
                sandbox=None,
            ):
                calls.append(
                    (
                        "thread_start",
                        {
                            "approval_mode": approval_mode,
                            "base_instructions": base_instructions,
                            "cwd": cwd,
                            "sandbox": sandbox,
                        },
                    )
                )
                return FakeThread()

    module_kwargs = {
        "ApprovalMode": SimpleNamespace(deny_all="sdk-deny-all"),
        "Codex": FakeCodex,
        "Sandbox": SimpleNamespace(read_only="sdk-read-only"),
    }
    if supports_config:
        module_kwargs["CodexConfig"] = FakeCodexConfig
    module = SimpleNamespace(
        **module_kwargs,
    )
    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_python_executor.importlib.import_module",
        lambda name: module if name == "openai_codex" else None,
    )
    return calls


def test_codex_python_executor_missing_sdk_has_clear_error(monkeypatch):
    def missing(name):
        raise ModuleNotFoundError("No module named openai_codex", name=name)

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_python_executor.importlib.import_module",
        missing,
    )

    with pytest.raises(RunnerExecutionError, match="optional extra"):
        CodexPythonSdkExecutor()("prompt", _context())


def test_codex_python_executor_calls_fake_sdk(monkeypatch):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
    )

    output = CodexPythonSdkExecutor()("safe prompt", _context())

    assert output == '{"files": ["a.py"], "findings": ["ok"]}'
    assert calls[0][0] == "thread_start"
    assert calls[0][1]["sandbox"] == "sdk-read-only"
    assert calls[0][1]["approval_mode"] == "sdk-deny-all"
    assert "read-only investigation" in calls[0][1]["base_instructions"]
    assert "inspect workspace files" in calls[0][1]["base_instructions"]
    assert "run commands" not in calls[0][1]["base_instructions"]
    assert "metadata" not in calls[0][1]
    assert calls[0][1]["model"] is None
    assert calls[1][0] == "run"
    assert calls[1][1].startswith("safe prompt")
    assert "Deterministic Workspace Probe:" in calls[1][1]
    assert calls[1][2]["sandbox"] == "sdk-read-only"
    assert calls[1][2]["approval_mode"] == "sdk-deny-all"
    assert "metadata" not in calls[1][2]
    assert calls[1][2]["model"] is None
    expected_cwd = str(Path.cwd())
    assert calls[0][1]["cwd"] == expected_cwd
    assert calls[1][2]["cwd"] == expected_cwd


def test_codex_python_executor_passes_model_to_supported_sdk(monkeypatch):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
    )

    output = CodexPythonSdkExecutor(model="54.min")("safe prompt", _context())

    assert output == '{"files": ["a.py"], "findings": ["ok"]}'
    assert calls[0][1]["model"] == "54.min"
    assert calls[1][2]["model"] == "54.min"


def test_codex_python_executor_passes_reasoning_effort_to_supported_sdk(monkeypatch):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
    )

    output = CodexPythonSdkExecutor(reasoning_effort="minimal")(
        "safe prompt",
        _context(),
    )

    assert output == '{"files": ["a.py"], "findings": ["ok"]}'
    assert calls[1][2]["effort"] == "minimal"


def test_codex_python_executor_passes_thread_config_and_records_diagnostics(
    monkeypatch,
):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(id="turn-1", final_response='{"files": ["a.py"], "findings": ["ok"]}'),
        supports_config=True,
    )

    executor = CodexPythonSdkExecutor(
        model="gpt-5.3-codex-spark",
        reasoning_effort="low",
        thread_config={"web_search": "disabled", "tools.web_search.enabled": False},
        codex_config_overrides={"web_search": "disabled"},
    )
    output = executor("safe prompt", _context())

    assert output == '{"files": ["a.py"], "findings": ["ok"]}'
    assert calls[2][1]["config"] == {
        "web_search": "disabled",
        "tools.web_search.enabled": False,
    }
    assert executor.last_diagnostics["requested_model"] == "gpt-5.3-codex-spark"
    assert executor.last_diagnostics["reasoning_effort"] == "low"
    assert executor.last_diagnostics["enabled_tools"]["web_search"] == "disabled"
    assert executor.last_diagnostics["sdk_call_succeeded"] is True
    assert executor.last_diagnostics["turn_id"] == "turn-1"


def test_codex_python_executor_default_does_not_create_codex_config(monkeypatch):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
        supports_config=True,
    )

    CodexPythonSdkExecutor()("safe prompt", _context())

    assert [call[0] for call in calls] == ["thread_start", "run"]


def test_codex_python_executor_passes_runtime_config_to_sdk(monkeypatch):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
        supports_config=True,
    )

    output = CodexPythonSdkExecutor(
        codex_config_overrides={"windows.sandbox": "unelevated"},
        codex_env={"AGENT_WORKFLOW_DRY_RUN_MARKER": "1"},
        codex_process_cwd=r"C:\repo",
    )("safe prompt", _context())

    assert output == '{"files": ["a.py"], "findings": ["ok"]}'
    assert calls[0] == (
        "CodexConfig",
        {
            "config_overrides": ("windows.sandbox=unelevated",),
            "env": {"AGENT_WORKFLOW_DRY_RUN_MARKER": "1"},
            "cwd": r"C:\repo",
        },
    )
    assert calls[1][0] == "Codex"
    assert calls[1][1]["config"].config_overrides == (
        "windows.sandbox=unelevated",
    )
    assert calls[2][0] == "thread_start"
    assert calls[3][0] == "run"
    assert calls[2][1]["cwd"] == r"C:\repo"
    assert calls[3][2]["cwd"] == r"C:\repo"


def test_codex_python_executor_falls_back_to_path_cwd_when_process_cwd_missing(
    monkeypatch,
):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
        supports_config=True,
    )

    CodexPythonSdkExecutor(codex_env={"AGENT_WORKFLOW_DRY_RUN_MARKER": "1"})(
        "safe prompt",
        _context(),
    )

    expected_cwd = str(Path.cwd())
    assert calls[0] == (
        "CodexConfig",
        {
            "config_overrides": (),
            "env": {"AGENT_WORKFLOW_DRY_RUN_MARKER": "1"},
            "cwd": None,
        },
    )
    assert calls[2][1]["cwd"] == expected_cwd
    assert calls[3][2]["cwd"] == expected_cwd


def test_codex_python_executor_injects_workspace_probe_into_prompt(monkeypatch):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
        supports_config=True,
    )

    with workspace_temp_dir() as temp_dir:
        (temp_dir / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        (temp_dir / "README.md").write_text("# demo\n", encoding="utf-8")
        (temp_dir / "src" / "agent_workflow_sdk").mkdir(parents=True)
        (temp_dir / "src" / "agent_workflow_sdk" / "cli.py").write_text(
            "print('demo')\n",
            encoding="utf-8",
        )
        (temp_dir / "tests").mkdir()
        (temp_dir / "tests" / "test_demo.py").write_text(
            "def test_demo():\n    pass\n",
            encoding="utf-8",
        )
        (temp_dir / "examples").mkdir()
        (temp_dir / "examples" / "demo.json").write_text("{}\n", encoding="utf-8")

        CodexPythonSdkExecutor(codex_process_cwd=str(temp_dir))("safe prompt", _context())

    prompt = calls[3][1]
    assert "Deterministic Workspace Probe:" in prompt
    assert '"path": "pyproject.toml"' in prompt
    assert '"path": "src/agent_workflow_sdk"' in prompt
    assert "src/agent_workflow_sdk/cli.py" in prompt
    assert "tests/test_demo.py" in prompt


def test_codex_python_executor_injects_targeted_probe_paths(monkeypatch):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
        supports_config=True,
    )

    target_file = "src/crawler_platform/flow_closure.py"
    config_file = "examples/local_html_list.json"
    requirement = Artifact(
        task_id="task-a",
        artifact_id="requirement_snapshot",
        stage_id="input",
        name="requirement_snapshot",
        kind="requirement_snapshot",
        schema="requirement_snapshot",
        content={
            "must_inspect_paths": [target_file],
            "target_files": [config_file],
            "feature_keywords": ["close_flow"],
        },
    )

    with workspace_temp_dir() as temp_dir:
        (temp_dir / target_file).parent.mkdir(parents=True)
        (temp_dir / target_file).write_text("def close_flow():\n    return 'ok'\n", encoding="utf-8")
        (temp_dir / config_file).parent.mkdir(parents=True)
        (temp_dir / config_file).write_text('{"name": "local-html"}\n', encoding="utf-8")

        CodexPythonSdkExecutor(codex_process_cwd=str(temp_dir))(
            "safe prompt",
            _context(input_artifacts=[requirement]),
        )

    prompt = calls[3][1]
    assert '"target_manifest": [' in prompt
    assert '"path": "src/crawler_platform/flow_closure.py"' in prompt
    assert '"required": true' in prompt
    assert '"path": "examples/local_html_list.json"' in prompt
    assert '"required": false' in prompt
    assert '"line_count": 1' in prompt
    assert '"digest":' in prompt
    assert '"close_flow": true' in prompt
    assert "def close_flow" in prompt
    assert "local-html" in prompt


def test_codex_python_executor_preflights_missing_required_target(monkeypatch):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
        supports_config=True,
    )
    requirement = Artifact(
        task_id="task-a",
        artifact_id="requirement_snapshot",
        stage_id="input",
        name="requirement_snapshot",
        kind="requirement_snapshot",
        schema="requirement_snapshot",
        content={"must_inspect_paths": ["src/missing.js"]},
    )

    with workspace_temp_dir() as temp_dir:
        output = CodexPythonSdkExecutor(codex_process_cwd=str(temp_dir))(
            "safe prompt",
            _context(input_artifacts=[requirement]),
        )

    parsed = json.loads(output)
    assert calls == []
    assert parsed["target_preflight_status"] == "failed"
    assert parsed["target_manifest"][0]["path"] == "src/missing.js"
    assert parsed["target_manifest"][0]["required"] is True
    assert parsed["target_manifest"][0]["exists"] is False
    assert parsed["files"] == []


def test_codex_python_executor_fails_closed_without_codex_config(monkeypatch):
    _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
    )

    with pytest.raises(RunnerExecutionError, match="CodexConfig"):
        CodexPythonSdkExecutor(codex_env={"AGENT_WORKFLOW_DRY_RUN_MARKER": "1"})(
            "safe prompt",
            _context(),
        )


def test_codex_python_executor_fails_closed_when_client_rejects_config(monkeypatch):
    calls = []

    class FakeCodexConfig:
        def __init__(self, **kwargs):
            calls.append(("CodexConfig", kwargs))

    class FakeCodex:
        pass

    module = SimpleNamespace(
        ApprovalMode=SimpleNamespace(deny_all="sdk-deny-all"),
        Codex=FakeCodex,
        CodexConfig=FakeCodexConfig,
        Sandbox=SimpleNamespace(read_only="sdk-read-only"),
    )
    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_python_executor.importlib.import_module",
        lambda name: module if name == "openai_codex" else None,
    )

    with pytest.raises(RunnerExecutionError, match="does not support config"):
        CodexPythonSdkExecutor(codex_process_cwd=r"C:\repo")(
            "safe prompt",
            _context(),
        )

    assert calls == [("CodexConfig", {"config_overrides": (), "env": None, "cwd": r"C:\repo"})]


def test_codex_python_executor_rejects_model_when_sdk_lacks_model(monkeypatch):
    calls = _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(final_response='{"files": ["a.py"], "findings": ["ok"]}'),
        supports_model=False,
    )

    with pytest.raises(RunnerExecutionError, match="explicit model parameter"):
        CodexPythonSdkExecutor(model="54.min")("safe prompt", _context())

    assert calls == []


def test_codex_python_executor_preserves_sdk_error_message(monkeypatch):
    class FakeThread:
        def run(self, prompt, *, approval_mode=None, cwd=None, model=None, sandbox=None):
            raise RuntimeError("model 54.min is unavailable")

    class FakeCodex:
        def thread_start(
            self,
            *,
            approval_mode=None,
            base_instructions=None,
            cwd=None,
            model=None,
            sandbox=None,
        ):
            return FakeThread()

    module = SimpleNamespace(
        ApprovalMode=SimpleNamespace(deny_all="sdk-deny-all"),
        Codex=FakeCodex,
        Sandbox=SimpleNamespace(read_only="sdk-read-only"),
    )
    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_python_executor.importlib.import_module",
        lambda name: module if name == "openai_codex" else None,
    )

    with pytest.raises(RunnerExecutionError, match="54.min is unavailable"):
        CodexPythonSdkExecutor(model="54.min")("safe prompt", _context())


def test_codex_python_executor_rejects_empty_final_response(monkeypatch):
    _patch_fake_codex(monkeypatch, SimpleNamespace(final_response=""))

    with pytest.raises(RunnerExecutionError, match="empty final response"):
        CodexPythonSdkExecutor()("safe prompt", _context())


def test_codex_readonly_runner_uses_fake_python_sdk_executor(monkeypatch):
    _patch_fake_codex(
        monkeypatch,
        SimpleNamespace(
            final_response='{"files": ["runner.py"], "findings": ["fake ok"]}'
        ),
    )
    runner = CodexReadOnlyRunner(
        executor=CodexPythonSdkExecutor(),
        can_call_external_api=True,
        runner_name="codex_python_readonly",
    )

    result = runner.run(_context())

    assert result.status is StageResultStatus.SUCCESS
    assert result.artifacts[0].schema == "code_investigation"
    assert result.artifacts[0].content["findings"] == ["fake ok"]
    assert result.artifacts[0].content["codex_sdk_diagnostics"]["sdk_call_succeeded"] is True


def test_register_codex_python_readonly_runner_passes_model_profile(monkeypatch):
    created = []

    class FakeExecutor:
        def __init__(self, **kwargs):
            created.append(kwargs)

        def __call__(self, prompt, context):
            return '{"files": ["x.py"], "findings": ["ok"]}'

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )
    registry = RunnerRegistry()

    register_codex_python_readonly_runner(
        registry,
        model="gpt-5.3-codex-spark",
        reasoning_effort="low",
        thread_config={"web_search": "disabled"},
        codex_config_overrides={"web_search": "disabled"},
        use_python_sdk_executor=True,
    )

    result = registry.get("codex_python_readonly").run(_context())

    assert result.status is StageResultStatus.SUCCESS
    assert created == [
        {
            "model": "gpt-5.3-codex-spark",
            "reasoning_effort": "low",
            "thread_config": {"web_search": "disabled"},
            "codex_config_overrides": {"web_search": "disabled"},
        }
    ]


def test_codex_readonly_runner_default_capabilities_stay_local_only():
    capabilities = CodexReadOnlyRunner().capabilities

    assert capabilities.can_call_external_api is False


def test_external_capable_codex_runner_passes_external_api_boundary():
    registry = register_codex_python_readonly_runner(
        RunnerRegistry(),
        executor=lambda prompt, context: '{"files": ["x"], "findings": ["y"]}',
    )

    BoundaryValidator().validate_context(
        TaskSession(task_id="task-a", current_stage="investigate"),
        _context(),
        registry,
    )


def test_default_codex_readonly_rejects_external_api_boundary():
    registry = register_codex_readonly_runner(RunnerRegistry())
    context = _context(runner="codex_readonly")

    with pytest.raises(BoundaryValidationError, match="external API"):
        BoundaryValidator().validate_context(
            TaskSession(task_id="task-a", current_stage="investigate"),
            context,
            registry,
        )


def test_codex_python_helper_requires_explicit_opt_in():
    with pytest.raises(ValueError, match="explicit executor"):
        register_codex_python_readonly_runner(RunnerRegistry())
