from __future__ import annotations

from agent_workflow_sdk.core.errors import (
    BoundaryValidationError as BaseBoundaryValidationError,
)
from agent_workflow_sdk.backends import BackendRegistry
from agent_workflow_sdk.core.models import (
    BackendCapabilities,
    ContextPackage,
    StageResult,
    TaskSession,
)
from agent_workflow_sdk.runners.registry import RunnerRegistry


class BoundaryValidationError(BaseBoundaryValidationError, ValueError):
    pass


class BoundaryValidator:
    ALLOWED_SANDBOXES = {
        "read_only",
        "workspace_write",
        "local_validation",
        "full_access",
        "none",
    }

    def validate_context(
        self,
        task: TaskSession,
        context: ContextPackage,
        runner_registry: RunnerRegistry,
        backend_registry: BackendRegistry | None = None,
    ) -> None:
        if context.task_id != task.task_id:
            raise BoundaryValidationError("context task_id does not match task")
        if not runner_registry.has(context.runner):
            raise BoundaryValidationError(f"runner {context.runner!r} is not registered")
        if context.sandbox not in self.ALLOWED_SANDBOXES:
            raise BoundaryValidationError(f"unsupported sandbox {context.sandbox!r}")
        capabilities = runner_registry.get_capabilities(context.runner)
        if not self._supports(capabilities.supported_roles, context.role):
            raise BoundaryValidationError(
                f"runner {context.runner!r} does not support role {context.role!r}"
            )
        if not self._supports(capabilities.supported_sandboxes, context.sandbox):
            raise BoundaryValidationError(
                f"runner {context.runner!r} does not support sandbox "
                f"{context.sandbox!r}"
            )
        if context.requires_browser and not capabilities.can_use_browser:
            raise BoundaryValidationError(
                f"runner {context.runner!r} does not support browser access"
            )
        if context.requires_external_api and not capabilities.can_call_external_api:
            raise BoundaryValidationError(
                f"runner {context.runner!r} does not support external API access"
            )
        if context.backend:
            self._validate_backend_context(
                context,
                backend_registry or BackendRegistry.with_defaults(),
            )
        for artifact in context.input_artifacts:
            if artifact.task_id != task.task_id:
                raise BoundaryValidationError(
                    f"input artifact {artifact.artifact_id!r} belongs to "
                    f"{artifact.task_id!r}, not {task.task_id!r}"
                )

    def validate_stage_result(
        self,
        context: ContextPackage,
        result: StageResult,
    ) -> None:
        if result.task_id != context.task_id:
            raise BoundaryValidationError("result task_id does not match context")
        for artifact in result.artifacts:
            if artifact.task_id != context.task_id:
                raise BoundaryValidationError(
                    f"output artifact {artifact.artifact_id!r} belongs to "
                    f"{artifact.task_id!r}, not {context.task_id!r}"
                )
            if not self._declares_output(context, artifact):
                raise BoundaryValidationError(
                    f"output artifact {artifact.name!r} with schema "
                    f"{artifact.schema!r} is not declared for stage {context.stage_id!r}"
                )

    @staticmethod
    def _supports(values: list[str], requested: str) -> bool:
        return "*" in values or requested in values

    @staticmethod
    def _declares_output(context: ContextPackage, artifact) -> bool:
        if artifact.name in context.expected_outputs:
            return True
        return bool(
            artifact.schema and artifact.schema in context.allowed_artifact_schemas
        )

    def _validate_backend_context(
        self,
        context: ContextPackage,
        backend_registry: BackendRegistry,
    ) -> None:
        if not backend_registry.has(context.backend):
            raise BoundaryValidationError(
                f"backend {context.backend!r} is not registered"
            )
        capabilities = backend_registry.get_capabilities(context.backend)
        if not self._supports(capabilities.backend_roles, context.backend_role):
            raise BoundaryValidationError(
                f"backend {context.backend!r} does not support backend_role "
                f"{context.backend_role!r}"
            )
        if not self._supports(capabilities.supported_stage_roles, context.role):
            raise BoundaryValidationError(
                f"backend {context.backend!r} does not support stage role "
                f"{context.role!r}"
            )
        if not self._supports(capabilities.supported_sandboxes, context.sandbox):
            raise BoundaryValidationError(
                f"backend {context.backend!r} does not support sandbox "
                f"{context.sandbox!r}"
            )
        if (
            context.backend_input_policy
            not in capabilities.supported_input_policies
        ):
            raise BoundaryValidationError(
                f"backend {context.backend!r} does not support input policy "
                f"{context.backend_input_policy!r}"
            )
        self._validate_backend_capability_flags(context, capabilities)

    def _validate_backend_capability_flags(
        self,
        context: ContextPackage,
        capabilities: BackendCapabilities,
    ) -> None:
        required = set(context.backend_capabilities_required)
        if context.requires_external_api:
            required.add("external_api")
        if context.requires_browser:
            required.add("browser")
        if context.sandbox == "workspace_write":
            required.add("workspace_write")
        flag_map = {
            "workspace_read": capabilities.can_read_workspace,
            "workspace_write": capabilities.can_write_workspace,
            "shell": capabilities.can_run_shell,
            "browser": capabilities.can_use_browser,
            "external_api": capabilities.can_call_external_api,
            "auth_material": capabilities.can_access_auth_material,
        }
        for name in sorted(required):
            if name not in flag_map:
                raise BoundaryValidationError(
                    f"unsupported backend capability requirement {name!r}"
                )
            if not flag_map[name]:
                raise BoundaryValidationError(
                    f"backend {context.backend!r} does not support capability "
                    f"{name!r}"
                )
        if (
            context.backend == "openai_responses_api"
            and context.backend_input_policy != "artifact_only"
        ):
            raise BoundaryValidationError(
                "openai_responses_api supports only artifact_only input"
            )
