from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Callable
from typing import Any

from agent_workflow_sdk.core.models import BackendCapabilities, BackendSelection


class BackendRegistryError(ValueError):
    pass


class BackendNotFound(BackendRegistryError):
    pass


BACKEND_FAILURE_TAXONOMY = {
    "backend_not_registered": "Selected backend is absent from the registry.",
    "backend_role_unsupported": "Selected backend role is not supported.",
    "stage_role_unsupported": "Stage role is outside backend support.",
    "sandbox_unsupported": "Stage sandbox is outside backend support.",
    "input_policy_unsupported": "Input policy is outside backend support.",
    "capability_unsupported": "Required capability is not available.",
    "unsafe_payload": "Payload is not safe for artifact-only external reasoning.",
    "real_call_disabled": "Real external execution is disabled by default.",
}

SAFE_PAYLOAD_FORBIDDEN_KEYS = {
    "raw_workspace",
    "source",
    "diff",
    "log",
    "request_body",
    "response_body",
    "token",
    "cookie",
    "localStorage",
    "authorization",
    "password",
    "secret",
}


@dataclass(slots=True)
class BackendExecutionRequest:
    stage_id: str
    role: str
    sandbox: str = "read_only"
    input_policy: str = "artifact_only"
    required_capabilities: list[str] = field(default_factory=list)
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class BackendExecutionResult:
    backend_name: str
    status: str
    output: dict[str, Any] = field(default_factory=dict)
    failure_code: str | None = None
    message: str = ""


class ExecutionBackend:
    def __init__(self, capabilities: BackendCapabilities) -> None:
        self._capabilities = capabilities

    @property
    def capabilities(self) -> BackendCapabilities:
        return self._capabilities

    @property
    def name(self) -> str:
        return self._capabilities.backend_name

    def execute(self, request: BackendExecutionRequest) -> BackendExecutionResult:
        return BackendExecutionResult(
            backend_name=self.name,
            status="not_implemented",
            failure_code="real_call_disabled",
            message=BACKEND_FAILURE_TAXONOMY["real_call_disabled"],
        )


class LocalBackend(ExecutionBackend):
    def execute(self, request: BackendExecutionRequest) -> BackendExecutionResult:
        return BackendExecutionResult(
            backend_name=self.name,
            status="ok",
            output={
                "mode": "local",
                "stage_id": request.stage_id,
                "input_policy": request.input_policy,
            },
        )


class MockBackend(ExecutionBackend):
    def execute(self, request: BackendExecutionRequest) -> BackendExecutionResult:
        return BackendExecutionResult(
            backend_name=self.name,
            status="ok",
            output={
                "mode": "mock",
                "stage_id": request.stage_id,
                "fake_workspace_write": request.sandbox == "workspace_write",
            },
        )


class CodexSdkBackend(ExecutionBackend):
    def execute(self, request: BackendExecutionRequest) -> BackendExecutionResult:
        return BackendExecutionResult(
            backend_name=self.name,
            status="blocked",
            failure_code="real_call_disabled",
            message=(
                "Codex SDK backend is capability metadata only until an explicit "
                "real-call gate enables a concrete runner."
            ),
        )


class OpenAIResponsesApiBackend(ExecutionBackend):
    _ALLOWED_STAGES = {"change_plan", "reviewer_gate", "final_safe_conclusion"}
    _FORBIDDEN_CAPABILITIES = {
        "workspace_write",
        "shell",
        "browser",
        "auth_material",
        "raw_workspace",
    }

    def execute(self, request: BackendExecutionRequest) -> BackendExecutionResult:
        violation = safe_payload_violation(request.payload)
        if violation:
            return BackendExecutionResult(
                backend_name=self.name,
                status="blocked",
                failure_code="unsafe_payload",
                message=f"artifact-only payload rejected: {violation}",
            )
        if request.sandbox not in {"none", "read_only"}:
            return BackendExecutionResult(
                backend_name=self.name,
                status="blocked",
                failure_code="sandbox_unsupported",
                message=BACKEND_FAILURE_TAXONOMY["sandbox_unsupported"],
            )
        unsafe_capabilities = (
            set(request.required_capabilities) & self._FORBIDDEN_CAPABILITIES
        )
        if unsafe_capabilities:
            return BackendExecutionResult(
                backend_name=self.name,
                status="blocked",
                failure_code="capability_unsupported",
                message=BACKEND_FAILURE_TAXONOMY["capability_unsupported"],
            )
        if request.input_policy != "artifact_only":
            return BackendExecutionResult(
                backend_name=self.name,
                status="blocked",
                failure_code="input_policy_unsupported",
                message=BACKEND_FAILURE_TAXONOMY["input_policy_unsupported"],
            )
        if request.stage_id not in self._ALLOWED_STAGES:
            return BackendExecutionResult(
                backend_name=self.name,
                status="blocked",
                failure_code="stage_role_unsupported",
                message=(
                    "OpenAI Responses API scaffold is limited to structured "
                    "artifact-only reasoning stages."
                ),
            )
        return BackendExecutionResult(
            backend_name=self.name,
            status="ok",
            output={
                "mode": "fake_openai_responses_api",
                "stage_id": request.stage_id,
                "external_model_call": False,
            },
        )


BackendFactory = Callable[[], BackendCapabilities | ExecutionBackend]


class BackendRegistry:
    def __init__(self) -> None:
        self._entries: dict[
            str,
            BackendCapabilities | ExecutionBackend | BackendFactory,
        ] = {}

    def register(
        self,
        name: str,
        capabilities: BackendCapabilities | ExecutionBackend | BackendFactory,
    ) -> None:
        if not name:
            raise ValueError("backend name is required")
        self._entries[name] = capabilities

    def has(self, name: str) -> bool:
        return name in self._entries

    def get_backend(self, name: str) -> ExecutionBackend:
        try:
            entry = self._entries[name]
        except KeyError as exc:
            raise BackendNotFound(f"backend {name!r} is not registered") from exc
        if isinstance(entry, ExecutionBackend):
            return entry
        if isinstance(entry, BackendCapabilities):
            return backend_from_capabilities(entry)
        backend = entry()
        if isinstance(backend, ExecutionBackend):
            return backend
        if isinstance(backend, BackendCapabilities):
            return backend_from_capabilities(backend)
        raise BackendRegistryError(
            f"backend factory {name!r} returned invalid backend"
        )

    def get_capabilities(self, name: str) -> BackendCapabilities:
        try:
            entry = self._entries[name]
        except KeyError as exc:
            raise BackendNotFound(f"backend {name!r} is not registered") from exc
        if isinstance(entry, ExecutionBackend):
            return entry.capabilities
        if isinstance(entry, BackendCapabilities):
            return entry
        value = entry()
        if isinstance(value, ExecutionBackend):
            return value.capabilities
        if not isinstance(value, BackendCapabilities):
            raise BackendRegistryError(
                f"backend factory {name!r} returned invalid capabilities"
            )
        return value

    @classmethod
    def with_defaults(cls) -> "BackendRegistry":
        registry = cls()
        for backend in default_backends():
            registry.register(backend.name, backend)
        return registry


def default_backend_capabilities() -> list[BackendCapabilities]:
    return [
        BackendCapabilities(
            backend_name="local",
            backend_type="local",
            backend_roles=["actor", "reviewer", "planner", "reporter", "local"],
            supported_stage_roles=["*"],
            supported_sandboxes=[
                "none",
                "read_only",
                "workspace_write",
                "local_validation",
            ],
            supported_input_policies=[
                "artifact_only",
                "bounded_workspace_probe",
            ],
            can_read_workspace=True,
            can_write_workspace=True,
            can_run_shell=True,
            supports_resume=True,
        ),
        BackendCapabilities(
            backend_name="mock",
            backend_type="mock",
            backend_roles=["actor", "reviewer", "planner", "reporter", "local"],
            supported_stage_roles=["*"],
            supported_sandboxes=[
                "none",
                "read_only",
                "workspace_write",
                "local_validation",
            ],
            supported_input_policies=["artifact_only"],
            can_write_workspace=True,
        ),
        BackendCapabilities(
            backend_name="codex_sdk",
            backend_type="codex_sdk",
            backend_roles=["actor", "reviewer"],
            supported_stage_roles=[
                "investigator",
                "pm",
                "product_manager",
                "developer_consultant",
                "executor",
                "workspace_writer",
                "validator",
                "browser_tester",
            ],
            supported_sandboxes=[
                "read_only",
                "workspace_write",
                "local_validation",
                "none",
            ],
            supported_input_policies=[
                "artifact_only",
                "bounded_workspace_probe",
                "raw_workspace_allowed",
            ],
            can_read_workspace=True,
            can_write_workspace=True,
            can_run_shell=True,
            can_use_browser=True,
            can_call_external_api=True,
            supports_streaming=True,
            supports_resume=True,
        ),
        BackendCapabilities(
            backend_name="openai_responses_api",
            backend_type="openai_responses_api",
            backend_roles=["planner", "reviewer", "reporter"],
            supported_stage_roles=[
                "planner",
                "change_planner",
                "reviewer",
                "reporter",
            ],
            supported_sandboxes=["none", "read_only"],
            supported_input_policies=["artifact_only"],
            can_call_external_api=True,
            supports_streaming=True,
        ),
    ]


def backend_from_capabilities(capabilities: BackendCapabilities) -> ExecutionBackend:
    backend_type = capabilities.backend_type
    if backend_type == "local":
        return LocalBackend(capabilities)
    if backend_type == "mock":
        return MockBackend(capabilities)
    if backend_type == "codex_sdk":
        return CodexSdkBackend(capabilities)
    if backend_type == "openai_responses_api":
        return OpenAIResponsesApiBackend(capabilities)
    return ExecutionBackend(capabilities)


def default_backends() -> list[ExecutionBackend]:
    return [
        backend_from_capabilities(capabilities)
        for capabilities in default_backend_capabilities()
    ]


def default_backend_for_stage(role: str, runner: str) -> str:
    if runner in {"mock", "mock_runner", "codex_browser_fake"}:
        return "mock"
    if runner in {"codex_readonly", "codex_python_readonly", "codex_browser"}:
        return "codex_sdk"
    if runner in {"reviewer_gate", "final_safe_conclusion"}:
        return "openai_responses_api"
    if runner == "change_planner":
        return "openai_responses_api"
    return "local"


def default_backend_role_for_stage(role: str, runner: str, backend: str) -> str:
    if backend == "openai_responses_api":
        if runner == "change_planner" or role in {"planner", "change_planner"}:
            return "planner"
        if runner == "reviewer_gate" or role == "reviewer":
            return "reviewer"
        if runner == "final_safe_conclusion" or role == "reporter":
            return "reporter"
    return "actor"


def backend_selection_for_stage(
    role: str,
    runner: str,
    *,
    backend: str | None = None,
    model: str | None = None,
) -> BackendSelection:
    selected_backend = backend or default_backend_for_stage(role, runner)
    return BackendSelection(
        backend=selected_backend,
        backend_role=default_backend_role_for_stage(role, runner, selected_backend),
        backend_input_policy=(
            "bounded_workspace_probe"
            if runner in {"workspace_write"} or role in {"workspace_writer"}
            else "artifact_only"
        ),
        backend_capabilities_required=default_backend_capabilities_required(
            role,
            runner,
            selected_backend,
        ),
        model=model,
    )


def default_backend_capabilities_required(
    role: str,
    runner: str,
    backend: str,
) -> list[str]:
    required: list[str] = []
    if backend == "openai_responses_api":
        required.append("external_api")
    if runner in {"codex_browser"}:
        required.append("browser")
    if runner == "workspace_write" or role == "workspace_writer":
        required.append("workspace_write")
    return required


def safe_payload_violation(payload: dict[str, Any]) -> str | None:
    for key, value in _walk_payload(payload):
        lowered_key = key.lower()
        for forbidden in SAFE_PAYLOAD_FORBIDDEN_KEYS:
            if forbidden.lower() in lowered_key:
                return forbidden
        if isinstance(value, str):
            lowered_value = value.lower()
            for forbidden in SAFE_PAYLOAD_FORBIDDEN_KEYS:
                if forbidden.lower() in lowered_value:
                    return forbidden
    return None


def _walk_payload(value: Any, prefix: str = ""):
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield from _walk_payload(item, path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            path = f"{prefix}[{index}]"
            yield from _walk_payload(item, path)
    else:
        yield prefix, value
