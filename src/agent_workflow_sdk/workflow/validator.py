from __future__ import annotations

from typing import Any

from agent_workflow_sdk.core.errors import WorkflowValidationError as BaseWorkflowValidationError
from agent_workflow_sdk.core.enums import AcceptanceStatus
from agent_workflow_sdk.lifecycle_metadata import validate_lifecycle_metadata


class WorkflowValidationError(BaseWorkflowValidationError, ValueError):
    pass


class WorkflowValidator:
    ALLOWED_SANDBOXES = {
        "read_only",
        "workspace_write",
        "local_validation",
        "full_access",
        "none",
    }
    ALLOWED_BACKEND_ROLES = {"actor", "reviewer", "planner", "reporter", "local"}
    ALLOWED_BACKEND_INPUT_POLICIES = {
        "artifact_only",
        "bounded_workspace_probe",
        "raw_workspace_allowed",
    }
    TERMINAL_STAGE_NAMES = {"done", "stop", "human_review"}
    TRANSITION_KEYS = {"success", "failed", "needs_human"}
    ACCEPTANCE_TRANSITION_KEYS = {
        "on_accepted",
        "on_needs_revision",
        "on_rejected",
        "on_needs_human",
    }
    ACCEPTANCE_STATUS_KEYS = {
        "accepted_status",
        "needs_revision_status",
        "rejected_status",
        "needs_human_status",
    }
    ACCEPTANCE_CONTRACT_KEYS = {"contract", "delivery_contract"}

    def validate(self, workflow: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(workflow, dict):
            raise WorkflowValidationError("workflow must be a dict")

        entry = workflow.get("entry")
        if not entry:
            raise WorkflowValidationError("workflow must define entry")

        stages = workflow.get("stages")
        if not isinstance(stages, dict) or not stages:
            raise WorkflowValidationError("workflow must define non-empty stages")
        if entry not in stages:
            raise WorkflowValidationError(f"entry stage {entry!r} is not in stages")

        max_stage_runs = workflow.get("max_stage_runs")
        if max_stage_runs is not None:
            if not isinstance(max_stage_runs, int) or max_stage_runs <= 0:
                raise WorkflowValidationError("max_stage_runs must be a positive int")
        self._validate_backend_policy(workflow)
        metadata = workflow.get("metadata") or {}
        backend_policy = (
            metadata.get("backend_policy", {}) if isinstance(metadata, dict) else {}
        )

        for stage_id, stage in stages.items():
            if not isinstance(stage, dict):
                raise WorkflowValidationError(f"stage {stage_id!r} must be a dict")
            terminal = self.is_terminal(stage_id, stage)
            if not terminal and not stage.get("runner"):
                raise WorkflowValidationError(
                    f"stage {stage_id!r} must define runner or be terminal"
                )
            max_retries = stage.get("max_retries")
            if max_retries is not None:
                if not isinstance(max_retries, int) or max_retries < 0:
                    raise WorkflowValidationError(
                        f"stage {stage_id!r} max_retries must be a non-negative int"
                    )
            self._validate_transitions(stage_id, stage, stages)
            self._validate_stage_contract(stage_id, stage, terminal)
            if not terminal:
                self._validate_backend_policy_safety(stage_id, stage, backend_policy)
            self._validate_acceptance(stage_id, stage, stages)

        return workflow

    @classmethod
    def is_terminal(cls, stage_id: str, stage: dict[str, Any]) -> bool:
        return bool(stage.get("terminal")) or (
            stage_id in cls.TERMINAL_STAGE_NAMES and not stage.get("runner")
        )

    def _validate_transitions(
        self,
        stage_id: str,
        stage: dict[str, Any],
        stages: dict[str, Any],
    ) -> None:
        transitions = stage.get("on", {})
        if transitions is None:
            return
        if not isinstance(transitions, dict):
            raise WorkflowValidationError(f"stage {stage_id!r} on must be a dict")

        unknown_keys = set(transitions) - self.TRANSITION_KEYS
        if unknown_keys:
            keys = ", ".join(sorted(unknown_keys))
            raise WorkflowValidationError(
                f"stage {stage_id!r} has unsupported transition keys: {keys}"
            )

        for key, target in transitions.items():
            if target not in stages:
                raise WorkflowValidationError(
                    f"stage {stage_id!r} transition {key!r} points to unknown "
                    f"stage {target!r}"
                )

    def _validate_stage_contract(
        self,
        stage_id: str,
        stage: dict[str, Any],
        terminal: bool,
    ) -> None:
        for list_field in ("inputs", "outputs", "allowed_artifact_schemas"):
            value = stage.get(list_field)
            if value is not None and not isinstance(value, list):
                raise WorkflowValidationError(
                    f"stage {stage_id!r} {list_field} must be a list"
                )
            if isinstance(value, list):
                for item in value:
                    if not isinstance(item, str) or not item:
                        raise WorkflowValidationError(
                            f"stage {stage_id!r} {list_field} entries must be "
                            "non-empty strings"
                        )

        for bool_field in (
            "requires_approval",
            "requires_browser",
            "requires_external_api",
        ):
            value = stage.get(bool_field)
            if value is not None and not isinstance(value, bool):
                raise WorkflowValidationError(
                    f"stage {stage_id!r} {bool_field} must be a bool"
                )

        sandbox = stage.get("sandbox")
        if sandbox is not None and sandbox not in self.ALLOWED_SANDBOXES:
            raise WorkflowValidationError(
                f"stage {stage_id!r} sandbox must be one of "
                f"{sorted(self.ALLOWED_SANDBOXES)}"
            )

        if terminal:
            self._validate_stage_metadata(stage_id, stage)
            return

        role = stage.get("role")
        if not isinstance(role, str) or not role:
            raise WorkflowValidationError(
                f"stage {stage_id!r} role must be a non-empty string"
            )
        runner = stage.get("runner")
        if not isinstance(runner, str) or not runner:
            raise WorkflowValidationError(
                f"stage {stage_id!r} runner must be a non-empty string"
            )
        self._validate_backend_config(stage_id, stage)
        self._validate_stage_metadata(stage_id, stage)

    def _validate_stage_metadata(self, stage_id: str, stage: dict[str, Any]) -> None:
        try:
            validate_lifecycle_metadata(stage_id, stage.get("metadata"))
        except ValueError as exc:
            raise WorkflowValidationError(str(exc)) from exc

    def _validate_backend_policy(self, workflow: dict[str, Any]) -> None:
        metadata = workflow.get("metadata", {})
        if metadata is None:
            return
        if not isinstance(metadata, dict):
            raise WorkflowValidationError("workflow metadata must be a dict")
        policy = metadata.get("backend_policy")
        if policy is None:
            return
        if not isinstance(policy, dict):
            raise WorkflowValidationError("workflow backend_policy must be a dict")
        for bool_field in (
            "allow_external_api",
            "allow_workspace_write",
            "allow_shell",
            "allow_browser",
            "safe_artifact_only_for_api",
        ):
            value = policy.get(bool_field)
            if value is not None and not isinstance(value, bool):
                raise WorkflowValidationError(
                    f"workflow backend_policy {bool_field} must be a bool"
                )
        for string_field in (
            "default_actor_backend",
            "default_reviewer_backend",
            "default_local_backend",
        ):
            value = policy.get(string_field)
            if value is not None and (not isinstance(value, str) or not value):
                raise WorkflowValidationError(
                    f"workflow backend_policy {string_field} must be a non-empty string"
                )

    def _validate_backend_config(self, stage_id: str, stage: dict[str, Any]) -> None:
        backend = stage.get("backend")
        if backend is not None and (not isinstance(backend, str) or not backend):
            raise WorkflowValidationError(
                f"stage {stage_id!r} backend must be a non-empty string"
            )
        backend_role = stage.get("backend_role")
        if backend_role is not None and backend_role not in self.ALLOWED_BACKEND_ROLES:
            raise WorkflowValidationError(
                f"stage {stage_id!r} backend_role must be one of "
                f"{sorted(self.ALLOWED_BACKEND_ROLES)}"
            )
        input_policy = stage.get("backend_input_policy")
        if (
            input_policy is not None
            and input_policy not in self.ALLOWED_BACKEND_INPUT_POLICIES
        ):
            raise WorkflowValidationError(
                f"stage {stage_id!r} backend_input_policy must be one of "
                f"{sorted(self.ALLOWED_BACKEND_INPUT_POLICIES)}"
            )
        required = stage.get("backend_capabilities_required")
        if required is not None:
            if not isinstance(required, list) or not all(
                isinstance(item, str) and item for item in required
            ):
                raise WorkflowValidationError(
                    f"stage {stage_id!r} backend_capabilities_required entries "
                    "must be non-empty strings"
                )
        model = stage.get("model")
        if model is not None and (not isinstance(model, str) or not model):
            raise WorkflowValidationError(
                f"stage {stage_id!r} model must be a non-empty string"
            )

    def _validate_backend_policy_safety(
        self,
        stage_id: str,
        stage: dict[str, Any],
        backend_policy: dict[str, Any],
    ) -> None:
        if stage.get("backend") != "openai_responses_api":
            return
        if backend_policy.get("safe_artifact_only_for_api") is not True:
            raise WorkflowValidationError(
                "openai_responses_api requires backend_policy "
                "safe_artifact_only_for_api=true"
            )
        if stage.get("sandbox") == "workspace_write":
            raise WorkflowValidationError(
                f"stage {stage_id!r} openai_responses_api cannot use workspace_write"
            )
        if stage.get("backend_input_policy") not in (None, "artifact_only"):
            raise WorkflowValidationError(
                f"stage {stage_id!r} openai_responses_api requires artifact_only"
            )
        forbidden_capabilities = {
            "workspace_write",
            "shell",
            "browser",
            "auth_material",
            "raw_workspace",
        }
        required = set(stage.get("backend_capabilities_required") or [])
        unsafe = required & forbidden_capabilities
        if unsafe:
            raise WorkflowValidationError(
                f"stage {stage_id!r} openai_responses_api cannot require "
                f"{sorted(unsafe)}"
            )

    def _validate_acceptance(
        self,
        stage_id: str,
        stage: dict[str, Any],
        stages: dict[str, Any],
    ) -> None:
        acceptance = stage.get("acceptance")
        if acceptance is None:
            return
        if not isinstance(acceptance, dict):
            raise WorkflowValidationError(
                f"stage {stage_id!r} acceptance must be a dict"
            )

        result_artifact = acceptance.get("result_artifact")
        if result_artifact is not None:
            if not isinstance(result_artifact, str) or not result_artifact:
                raise WorkflowValidationError(
                    f"stage {stage_id!r} acceptance result_artifact must be "
                    "a non-empty string"
                )

        max_revision_rounds = acceptance.get("max_revision_rounds")
        if max_revision_rounds is not None:
            if not isinstance(max_revision_rounds, int) or max_revision_rounds < 0:
                raise WorkflowValidationError(
                    f"stage {stage_id!r} acceptance max_revision_rounds must "
                    "be a non-negative int"
                )

        allowed_statuses = {status.value for status in AcceptanceStatus}
        for key in self.ACCEPTANCE_STATUS_KEYS:
            value = acceptance.get(key)
            if value is not None and value not in allowed_statuses:
                raise WorkflowValidationError(
                    f"stage {stage_id!r} acceptance {key} must be one of "
                    f"{sorted(allowed_statuses)}"
                )

        for key in self.ACCEPTANCE_TRANSITION_KEYS:
            target = acceptance.get(key)
            if target is None:
                continue
            if not isinstance(target, str) or not target:
                raise WorkflowValidationError(
                    f"stage {stage_id!r} acceptance {key} must be a "
                    "non-empty string"
                )
            if target not in stages:
                raise WorkflowValidationError(
                    f"stage {stage_id!r} acceptance {key} points to unknown "
                    f"stage {target!r}"
                )

        self._validate_acceptance_contract(stage_id, acceptance)

    def _validate_acceptance_contract(
        self,
        stage_id: str,
        acceptance: dict[str, Any],
    ) -> None:
        present_keys = [
            key for key in self.ACCEPTANCE_CONTRACT_KEYS if key in acceptance
        ]
        if len(present_keys) > 1:
            raise WorkflowValidationError(
                f"stage {stage_id!r} acceptance must define only one of "
                "contract or delivery_contract"
            )
        if not present_keys:
            return

        key = present_keys[0]
        contract = acceptance[key]
        if not isinstance(contract, dict):
            raise WorkflowValidationError(
                f"stage {stage_id!r} acceptance {key} must be a dict"
            )

        self._require_non_empty_string(stage_id, contract, "contract_id", key)
        for role_field in ("requester_role", "supplier_role", "acceptor_role"):
            self._require_non_empty_string(stage_id, contract, role_field, key)
        if "task_id" in contract:
            self._require_non_empty_string(stage_id, contract, "task_id", key)
        if "revision_schema" in contract:
            self._require_non_empty_string(
                stage_id,
                contract,
                "revision_schema",
                key,
            )

        for list_field in (
            "deliverable_artifacts",
            "deliverable_schemas",
            "acceptance_criteria",
        ):
            self._require_string_list(stage_id, contract, list_field, key)

        contract_max = contract.get("max_revision_rounds")
        if "max_revision_rounds" in contract:
            if not isinstance(contract_max, int) or contract_max < 0:
                raise WorkflowValidationError(
                    f"stage {stage_id!r} acceptance {key} max_revision_rounds "
                    "must be a non-negative int"
                )

        acceptance_max = acceptance.get("max_revision_rounds")
        if (
            acceptance_max is not None
            and contract_max is not None
            and acceptance_max != contract_max
        ):
            raise WorkflowValidationError(
                f"stage {stage_id!r} acceptance max_revision_rounds conflicts "
                f"with {key} max_revision_rounds"
            )

    @staticmethod
    def _require_non_empty_string(
        stage_id: str,
        data: dict[str, Any],
        field: str,
        owner: str,
    ) -> None:
        value = data.get(field)
        if not isinstance(value, str) or not value:
            raise WorkflowValidationError(
                f"stage {stage_id!r} acceptance {owner} {field} must be "
                "a non-empty string"
            )

    @staticmethod
    def _require_string_list(
        stage_id: str,
        data: dict[str, Any],
        field: str,
        owner: str,
    ) -> None:
        value = data.get(field)
        if not isinstance(value, list):
            raise WorkflowValidationError(
                f"stage {stage_id!r} acceptance {owner} {field} must be a list"
            )
        for item in value:
            if not isinstance(item, str) or not item:
                raise WorkflowValidationError(
                    f"stage {stage_id!r} acceptance {owner} {field} entries "
                    "must be non-empty strings"
                )
