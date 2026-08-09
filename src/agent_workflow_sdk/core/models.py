from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, ClassVar
from uuid import uuid4

from agent_workflow_sdk.core.enums import (
    AcceptanceStatus,
    FailureType,
    StageResultStatus,
    TaskStatus,
)


def _enum_value(value: Any) -> Any:
    return value.value if hasattr(value, "value") else value


def _artifact_from_dicts(items: list[dict[str, Any]]) -> list["Artifact"]:
    return [Artifact.from_dict(item) for item in items]


def _context_memory_from_dict(data: dict[str, Any] | None) -> "ContextMemory | None":
    if data is None:
        return None
    return ContextMemory.from_dict(data)


def _failure_type(value: Any) -> FailureType | str | None:
    if value is None:
        return None
    if isinstance(value, FailureType):
        return value
    try:
        return FailureType(value)
    except ValueError:
        return str(value)


def _acceptance_status(value: Any) -> AcceptanceStatus | str:
    if isinstance(value, AcceptanceStatus):
        return value
    try:
        return AcceptanceStatus(value)
    except ValueError:
        return str(value)


@dataclass(slots=True)
class RoleDefinition:
    role: str
    allowed_actions: list[str] = field(default_factory=list)
    forbidden_actions: list[str] = field(default_factory=list)
    default_sandbox: str = "read_only"
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "allowed_actions": list(self.allowed_actions),
            "forbidden_actions": list(self.forbidden_actions),
            "default_sandbox": self.default_sandbox,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RoleDefinition":
        return cls(
            role=data["role"],
            allowed_actions=list(data.get("allowed_actions", [])),
            forbidden_actions=list(data.get("forbidden_actions", [])),
            default_sandbox=data.get("default_sandbox", "read_only"),
            description=data.get("description", ""),
        )


@dataclass(slots=True)
class RunnerCapabilities:
    runner_name: str
    supported_roles: list[str] = field(default_factory=lambda: ["*"])
    supported_sandboxes: list[str] = field(
        default_factory=lambda: [
            "none",
            "read_only",
            "workspace_write",
            "local_validation",
            "full_access",
        ]
    )
    can_read_workspace: bool = True
    can_write_workspace: bool = True
    can_use_browser: bool = False
    can_call_external_api: bool = False
    supports_streaming: bool = False
    supports_resume: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "runner_name": self.runner_name,
            "supported_roles": list(self.supported_roles),
            "supported_sandboxes": list(self.supported_sandboxes),
            "can_read_workspace": self.can_read_workspace,
            "can_write_workspace": self.can_write_workspace,
            "can_use_browser": self.can_use_browser,
            "can_call_external_api": self.can_call_external_api,
            "supports_streaming": self.supports_streaming,
            "supports_resume": self.supports_resume,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RunnerCapabilities":
        return cls(
            runner_name=data["runner_name"],
            supported_roles=list(data.get("supported_roles", ["*"])),
            supported_sandboxes=list(
                data.get(
                    "supported_sandboxes",
                    [
                        "none",
                        "read_only",
                        "workspace_write",
                        "local_validation",
                        "full_access",
                    ],
                )
            ),
            can_read_workspace=bool(data.get("can_read_workspace", True)),
            can_write_workspace=bool(data.get("can_write_workspace", True)),
            can_use_browser=bool(data.get("can_use_browser", False)),
            can_call_external_api=bool(data.get("can_call_external_api", False)),
            supports_streaming=bool(data.get("supports_streaming", False)),
            supports_resume=bool(data.get("supports_resume", False)),
        )


@dataclass(slots=True)
class BackendCapabilities:
    backend_name: str
    backend_type: str = "local"
    backend_roles: list[str] = field(default_factory=lambda: ["actor", "reviewer"])
    supported_stage_roles: list[str] = field(default_factory=lambda: ["*"])
    supported_sandboxes: list[str] = field(
        default_factory=lambda: ["none", "read_only", "workspace_write", "local_validation"]
    )
    supported_input_policies: list[str] = field(
        default_factory=lambda: ["artifact_only"]
    )
    can_read_workspace: bool = False
    can_write_workspace: bool = False
    can_run_shell: bool = False
    can_use_browser: bool = False
    can_call_external_api: bool = False
    can_access_auth_material: bool = False
    supports_streaming: bool = False
    supports_resume: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend_name": self.backend_name,
            "backend_type": self.backend_type,
            "backend_roles": list(self.backend_roles),
            "supported_stage_roles": list(self.supported_stage_roles),
            "supported_sandboxes": list(self.supported_sandboxes),
            "supported_input_policies": list(self.supported_input_policies),
            "can_read_workspace": self.can_read_workspace,
            "can_write_workspace": self.can_write_workspace,
            "can_run_shell": self.can_run_shell,
            "can_use_browser": self.can_use_browser,
            "can_call_external_api": self.can_call_external_api,
            "can_access_auth_material": self.can_access_auth_material,
            "supports_streaming": self.supports_streaming,
            "supports_resume": self.supports_resume,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BackendCapabilities":
        return cls(
            backend_name=data["backend_name"],
            backend_type=data.get("backend_type", "local"),
            backend_roles=list(data.get("backend_roles", ["actor", "reviewer"])),
            supported_stage_roles=list(data.get("supported_stage_roles", ["*"])),
            supported_sandboxes=list(
                data.get(
                    "supported_sandboxes",
                    ["none", "read_only", "workspace_write", "local_validation"],
                )
            ),
            supported_input_policies=list(
                data.get("supported_input_policies", ["artifact_only"])
            ),
            can_read_workspace=bool(data.get("can_read_workspace", False)),
            can_write_workspace=bool(data.get("can_write_workspace", False)),
            can_run_shell=bool(data.get("can_run_shell", False)),
            can_use_browser=bool(data.get("can_use_browser", False)),
            can_call_external_api=bool(data.get("can_call_external_api", False)),
            can_access_auth_material=bool(data.get("can_access_auth_material", False)),
            supports_streaming=bool(data.get("supports_streaming", False)),
            supports_resume=bool(data.get("supports_resume", False)),
        )


@dataclass(slots=True)
class BackendSelection:
    backend: str
    backend_role: str = "actor"
    backend_input_policy: str = "artifact_only"
    backend_capabilities_required: list[str] = field(default_factory=list)
    model: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "backend_role": self.backend_role,
            "backend_input_policy": self.backend_input_policy,
            "backend_capabilities_required": list(
                self.backend_capabilities_required
            ),
            "model": self.model,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BackendSelection":
        return cls(
            backend=data["backend"],
            backend_role=data.get("backend_role", "actor"),
            backend_input_policy=data.get("backend_input_policy", "artifact_only"),
            backend_capabilities_required=list(
                data.get("backend_capabilities_required", [])
            ),
            model=data.get("model"),
        )


@dataclass(slots=True)
class StageContract:
    stage_id: str
    role: str
    runner: str
    sandbox: str = "read_only"
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    requires_approval: bool = False
    allowed_artifact_schemas: list[str] = field(default_factory=list)
    requires_browser: bool = False
    requires_external_api: bool = False
    backend: str | None = None
    backend_role: str = "actor"
    backend_input_policy: str = "artifact_only"
    backend_capabilities_required: list[str] = field(default_factory=list)
    model: str | None = None
    skill: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "role": self.role,
            "runner": self.runner,
            "sandbox": self.sandbox,
            "inputs": list(self.inputs),
            "outputs": list(self.outputs),
            "requires_approval": self.requires_approval,
            "allowed_artifact_schemas": list(self.allowed_artifact_schemas),
            "requires_browser": self.requires_browser,
            "requires_external_api": self.requires_external_api,
            "backend": self.backend,
            "backend_role": self.backend_role,
            "backend_input_policy": self.backend_input_policy,
            "backend_capabilities_required": list(
                self.backend_capabilities_required
            ),
            "model": self.model,
            "skill": self.skill,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StageContract":
        return cls(
            stage_id=data["stage_id"],
            role=data["role"],
            runner=data["runner"],
            sandbox=data.get("sandbox", "read_only"),
            inputs=list(data.get("inputs", [])),
            outputs=list(data.get("outputs", [])),
            requires_approval=bool(data.get("requires_approval", False)),
            allowed_artifact_schemas=list(data.get("allowed_artifact_schemas", [])),
            requires_browser=bool(data.get("requires_browser", False)),
            requires_external_api=bool(data.get("requires_external_api", False)),
            backend=data.get("backend"),
            backend_role=data.get("backend_role", "actor"),
            backend_input_policy=data.get("backend_input_policy", "artifact_only"),
            backend_capabilities_required=list(
                data.get("backend_capabilities_required", [])
            ),
            model=data.get("model"),
            skill=data.get("skill"),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class ArtifactSchema:
    schema_name: str
    version: str = "1"
    required_content_fields: list[str] = field(default_factory=list)
    optional_content_fields: list[str] = field(default_factory=list)
    description: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_name": self.schema_name,
            "version": self.version,
            "required_content_fields": list(self.required_content_fields),
            "optional_content_fields": list(self.optional_content_fields),
            "description": self.description,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ArtifactSchema":
        return cls(
            schema_name=data["schema_name"],
            version=str(data.get("version", "1")),
            required_content_fields=list(data.get("required_content_fields", [])),
            optional_content_fields=list(data.get("optional_content_fields", [])),
            description=data.get("description", ""),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class DeliveryContract:
    contract_id: str
    task_id: str
    requester_role: str
    supplier_role: str
    acceptor_role: str
    deliverable_artifacts: list[str] = field(default_factory=list)
    deliverable_schemas: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    revision_schema: str = "revision_request"
    max_revision_rounds: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "task_id": self.task_id,
            "requester_role": self.requester_role,
            "supplier_role": self.supplier_role,
            "acceptor_role": self.acceptor_role,
            "deliverable_artifacts": list(self.deliverable_artifacts),
            "deliverable_schemas": list(self.deliverable_schemas),
            "acceptance_criteria": list(self.acceptance_criteria),
            "revision_schema": self.revision_schema,
            "max_revision_rounds": self.max_revision_rounds,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DeliveryContract":
        max_revision_rounds = data.get("max_revision_rounds")
        return cls(
            contract_id=data["contract_id"],
            task_id=data.get("task_id", ""),
            requester_role=data["requester_role"],
            supplier_role=data["supplier_role"],
            acceptor_role=data["acceptor_role"],
            deliverable_artifacts=list(data.get("deliverable_artifacts", [])),
            deliverable_schemas=list(data.get("deliverable_schemas", [])),
            acceptance_criteria=list(data.get("acceptance_criteria", [])),
            revision_schema=data.get("revision_schema", "revision_request"),
            max_revision_rounds=(
                None if max_revision_rounds is None else int(max_revision_rounds)
            ),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class AcceptanceResult:
    task_id: str
    contract_id: str
    status: AcceptanceStatus | str
    summary: str
    issues: list[str] = field(default_factory=list)
    requested_changes: list[str] = field(default_factory=list)
    blocking_questions: list[str] = field(default_factory=list)
    accepted_artifacts: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "contract_id": self.contract_id,
            "status": _enum_value(self.status),
            "summary": self.summary,
            "issues": list(self.issues),
            "requested_changes": list(self.requested_changes),
            "blocking_questions": list(self.blocking_questions),
            "accepted_artifacts": list(self.accepted_artifacts),
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AcceptanceResult":
        return cls(
            task_id=data["task_id"],
            contract_id=data["contract_id"],
            status=_acceptance_status(data["status"]),
            summary=data.get("summary", ""),
            issues=list(data.get("issues", [])),
            requested_changes=list(data.get("requested_changes", [])),
            blocking_questions=list(data.get("blocking_questions", [])),
            accepted_artifacts=list(data.get("accepted_artifacts", [])),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class RevisionRequest:
    task_id: str
    contract_id: str
    from_role: str
    to_role: str
    source_artifacts: list[str] = field(default_factory=list)
    requested_changes: list[str] = field(default_factory=list)
    reason: str = ""
    severity: str = "normal"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "contract_id": self.contract_id,
            "from_role": self.from_role,
            "to_role": self.to_role,
            "source_artifacts": list(self.source_artifacts),
            "requested_changes": list(self.requested_changes),
            "reason": self.reason,
            "severity": self.severity,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RevisionRequest":
        return cls(
            task_id=data["task_id"],
            contract_id=data["contract_id"],
            from_role=data["from_role"],
            to_role=data["to_role"],
            source_artifacts=list(data.get("source_artifacts", [])),
            requested_changes=list(data.get("requested_changes", [])),
            reason=data.get("reason", ""),
            severity=data.get("severity", "normal"),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class AcceptanceGate:
    """LangGraph Conditional Edge configuration for acceptance branches."""

    stage_id: str
    result_artifact: str = "acceptance_result"
    accepted_status: str = AcceptanceStatus.ACCEPTED.value
    needs_revision_status: str = AcceptanceStatus.NEEDS_REVISION.value
    rejected_status: str = AcceptanceStatus.REJECTED.value
    needs_human_status: str = AcceptanceStatus.NEEDS_HUMAN.value
    on_accepted: str | None = None
    on_needs_revision: str | None = None
    on_rejected: str | None = None
    on_needs_human: str | None = None
    max_revision_rounds: int | None = None
    delivery_contract: DeliveryContract | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "result_artifact": self.result_artifact,
            "accepted_status": self.accepted_status,
            "needs_revision_status": self.needs_revision_status,
            "rejected_status": self.rejected_status,
            "needs_human_status": self.needs_human_status,
            "on_accepted": self.on_accepted,
            "on_needs_revision": self.on_needs_revision,
            "on_rejected": self.on_rejected,
            "on_needs_human": self.on_needs_human,
            "max_revision_rounds": self.max_revision_rounds,
            "delivery_contract": (
                self.delivery_contract.to_dict()
                if self.delivery_contract is not None
                else None
            ),
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AcceptanceGate":
        max_revision_rounds = data.get("max_revision_rounds")
        delivery_contract_data = data.get("delivery_contract") or data.get("contract")
        return cls(
            stage_id=data["stage_id"],
            result_artifact=data.get("result_artifact", "acceptance_result"),
            accepted_status=data.get(
                "accepted_status",
                AcceptanceStatus.ACCEPTED.value,
            ),
            needs_revision_status=data.get(
                "needs_revision_status",
                AcceptanceStatus.NEEDS_REVISION.value,
            ),
            rejected_status=data.get(
                "rejected_status",
                AcceptanceStatus.REJECTED.value,
            ),
            needs_human_status=data.get(
                "needs_human_status",
                AcceptanceStatus.NEEDS_HUMAN.value,
            ),
            on_accepted=data.get("on_accepted"),
            on_needs_revision=data.get("on_needs_revision"),
            on_rejected=data.get("on_rejected"),
            on_needs_human=data.get("on_needs_human"),
            max_revision_rounds=(
                None if max_revision_rounds is None else int(max_revision_rounds)
            ),
            delivery_contract=(
                DeliveryContract.from_dict(delivery_contract_data)
                if isinstance(delivery_contract_data, dict)
                else None
            ),
            metadata=dict(data.get("metadata", {})),
        )

    def transition_for(self, status: str) -> str | None:
        if status == self.accepted_status:
            return self.on_accepted
        if status == self.needs_revision_status:
            return self.on_needs_revision
        if status == self.rejected_status:
            return self.on_rejected
        if status == self.needs_human_status:
            return self.on_needs_human
        return None


@dataclass(slots=True)
class RunnerError:
    failure_type: FailureType | str
    message: str
    runner_name: str
    stage_id: str
    retryable: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_type": _enum_value(self.failure_type),
            "message": self.message,
            "runner_name": self.runner_name,
            "stage_id": self.stage_id,
            "retryable": self.retryable,
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RunnerError":
        return cls(
            failure_type=_failure_type(data["failure_type"])
            or FailureType.RUNNER_ERROR,
            message=data.get("message", ""),
            runner_name=data.get("runner_name", ""),
            stage_id=data.get("stage_id", ""),
            retryable=bool(data.get("retryable", False)),
            details=dict(data.get("details", {})),
        )


@dataclass(slots=True)
class RoleSession:
    task_id: str
    role_id: str
    role: str
    runner: str
    skill: str | None = None
    sandbox: str = "read_only"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "role_id": self.role_id,
            "role": self.role,
            "runner": self.runner,
            "skill": self.skill,
            "sandbox": self.sandbox,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RoleSession":
        return cls(
            task_id=data["task_id"],
            role_id=data["role_id"],
            role=data["role"],
            runner=data["runner"],
            skill=data.get("skill"),
            sandbox=data.get("sandbox", "read_only"),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class Artifact:
    """State artifact produced by a LangGraph Node and stored by task ID."""

    task_id: str
    artifact_id: str
    stage_id: str
    name: str
    kind: str
    content: dict[str, Any]
    schema: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "artifact_id": self.artifact_id,
            "stage_id": self.stage_id,
            "name": self.name,
            "kind": self.kind,
            "content": self.content,
            "schema": self.schema,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Artifact":
        return cls(
            task_id=data["task_id"],
            artifact_id=data["artifact_id"],
            stage_id=data["stage_id"],
            name=data["name"],
            kind=data["kind"],
            content=dict(data.get("content", {})),
            schema=data.get("schema"),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class StageRun:
    """Execution record for one LangGraph Node attempt."""

    task_id: str
    stage_id: str
    runner: str
    status: StageResultStatus
    run_id: str = field(default_factory=lambda: uuid4().hex)
    attempt: int = 1
    input_artifact_ids: list[str] = field(default_factory=list)
    output_artifact_ids: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "stage_id": self.stage_id,
            "runner": self.runner,
            "status": self.status.value,
            "run_id": self.run_id,
            "attempt": self.attempt,
            "input_artifact_ids": list(self.input_artifact_ids),
            "output_artifact_ids": list(self.output_artifact_ids),
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StageRun":
        return cls(
            task_id=data["task_id"],
            stage_id=data["stage_id"],
            runner=data["runner"],
            status=StageResultStatus(data["status"]),
            run_id=data.get("run_id", uuid4().hex),
            attempt=int(data.get("attempt", 1)),
            input_artifact_ids=list(data.get("input_artifact_ids", [])),
            output_artifact_ids=list(data.get("output_artifact_ids", [])),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class TaskSession:
    """Task-level LangGraph State persisted across graph execution."""

    task_id: str
    current_stage: str
    status: TaskStatus = TaskStatus.PENDING
    roles: list[RoleSession] = field(default_factory=list)
    stage_runs: list[StageRun] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "current_stage": self.current_stage,
            "status": self.status.value,
            "roles": [role.to_dict() for role in self.roles],
            "stage_runs": [run.to_dict() for run in self.stage_runs],
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskSession":
        return cls(
            task_id=data["task_id"],
            current_stage=data["current_stage"],
            status=TaskStatus(data.get("status", TaskStatus.PENDING.value)),
            roles=[RoleSession.from_dict(item) for item in data.get("roles", [])],
            stage_runs=[StageRun.from_dict(item) for item in data.get("stage_runs", [])],
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class TaskCheckpoint:
    """LangGraph Checkpoint for resuming a local graph run."""

    task_id: str
    workflow_id: str
    current_stage: str
    status: TaskStatus
    stage_run_count: int = 0
    last_stage_run_id: str | None = None
    updated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "workflow_id": self.workflow_id,
            "current_stage": self.current_stage,
            "status": _enum_value(self.status),
            "stage_run_count": self.stage_run_count,
            "last_stage_run_id": self.last_stage_run_id,
            "updated_at": self.updated_at,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskCheckpoint":
        return cls(
            task_id=data["task_id"],
            workflow_id=data["workflow_id"],
            current_stage=data["current_stage"],
            status=TaskStatus(data.get("status", TaskStatus.PENDING.value)),
            stage_run_count=int(data.get("stage_run_count", 0)),
            last_stage_run_id=data.get("last_stage_run_id"),
            updated_at=data.get("updated_at")
            or datetime.now(timezone.utc).isoformat(),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class TaskSummary:
    task_id: str
    title: str
    status: TaskStatus
    current_stage: str
    updated_at: str | None = None
    has_checkpoint: bool = False
    artifact_count: int = 0
    event_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "status": _enum_value(self.status),
            "current_stage": self.current_stage,
            "updated_at": self.updated_at,
            "has_checkpoint": self.has_checkpoint,
            "artifact_count": self.artifact_count,
            "event_count": self.event_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskSummary":
        return cls(
            task_id=data["task_id"],
            title=data.get("title") or data["task_id"],
            status=TaskStatus(data.get("status", TaskStatus.PENDING.value)),
            current_stage=data.get("current_stage", ""),
            updated_at=data.get("updated_at"),
            has_checkpoint=bool(data.get("has_checkpoint", False)),
            artifact_count=int(data.get("artifact_count", 0)),
            event_count=int(data.get("event_count", 0)),
        )


@dataclass(slots=True)
class ContextMemory:
    """Task-local, bounded context summary passed between workflow stages."""

    requirement_summary: str = ""
    constraints: list[str] = field(default_factory=list)
    target_files: list[str] = field(default_factory=list)
    feature_keywords: list[str] = field(default_factory=list)
    must_inspect_paths: list[str] = field(default_factory=list)
    upstream_artifact_refs: list[dict[str, Any]] = field(default_factory=list)
    workspace_manifest: dict[str, Any] = field(default_factory=dict)
    target_manifest: list[dict[str, Any]] = field(default_factory=list)
    blocker: str = ""
    resume_point: str = ""
    safety_constraints: list[str] = field(default_factory=list)
    memory_pack: dict[str, Any] = field(default_factory=dict)
    skill_pack: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "requirement_summary": self.requirement_summary,
            "constraints": list(self.constraints),
            "target_files": list(self.target_files),
            "feature_keywords": list(self.feature_keywords),
            "must_inspect_paths": list(self.must_inspect_paths),
            "upstream_artifact_refs": [dict(item) for item in self.upstream_artifact_refs],
            "workspace_manifest": dict(self.workspace_manifest),
            "target_manifest": [dict(item) for item in self.target_manifest],
            "blocker": self.blocker,
            "resume_point": self.resume_point,
            "safety_constraints": list(self.safety_constraints),
            "memory_pack": dict(self.memory_pack),
            "skill_pack": dict(self.skill_pack),
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ContextMemory":
        return cls(
            requirement_summary=str(data.get("requirement_summary", "")),
            constraints=[
                str(item) for item in data.get("constraints", []) if isinstance(item, str)
            ],
            target_files=[
                str(item) for item in data.get("target_files", []) if isinstance(item, str)
            ],
            feature_keywords=[
                str(item)
                for item in data.get("feature_keywords", [])
                if isinstance(item, str)
            ],
            must_inspect_paths=[
                str(item)
                for item in data.get("must_inspect_paths", [])
                if isinstance(item, str)
            ],
            upstream_artifact_refs=[
                dict(item)
                for item in data.get("upstream_artifact_refs", [])
                if isinstance(item, dict)
            ],
            workspace_manifest=(
                dict(data.get("workspace_manifest", {}))
                if isinstance(data.get("workspace_manifest", {}), dict)
                else {}
            ),
            target_manifest=[
                dict(item)
                for item in data.get("target_manifest", [])
                if isinstance(item, dict)
            ],
            blocker=str(data.get("blocker", "")),
            resume_point=str(data.get("resume_point", "")),
            safety_constraints=[
                str(item)
                for item in data.get("safety_constraints", [])
                if isinstance(item, str)
            ],
            memory_pack=(
                dict(data.get("memory_pack", {}))
                if isinstance(data.get("memory_pack", {}), dict)
                else {}
            ),
            skill_pack=(
                dict(data.get("skill_pack", {}))
                if isinstance(data.get("skill_pack", {}), dict)
                else {}
            ),
            metadata=(
                dict(data.get("metadata", {}))
                if isinstance(data.get("metadata", {}), dict)
                else {}
            ),
        )


@dataclass(slots=True)
class ContextPackage:
    """Bounded State slice passed to a LangGraph Node executor."""

    task_id: str
    stage_id: str
    role: str
    runner: str
    skill: str | None = None
    sandbox: str = "read_only"
    input_artifacts: list[Artifact] = field(default_factory=list)
    expected_outputs: list[str] = field(default_factory=list)
    allowed_artifact_schemas: list[str] = field(default_factory=list)
    requires_approval: bool = False
    requires_browser: bool = False
    requires_external_api: bool = False
    backend: str | None = None
    backend_role: str = "actor"
    backend_input_policy: str = "artifact_only"
    backend_capabilities_required: list[str] = field(default_factory=list)
    model: str | None = None
    role_allowed_actions: list[str] = field(default_factory=list)
    role_forbidden_actions: list[str] = field(default_factory=list)
    context_memory: ContextMemory | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "stage_id": self.stage_id,
            "role": self.role,
            "runner": self.runner,
            "skill": self.skill,
            "sandbox": self.sandbox,
            "input_artifacts": [artifact.to_dict() for artifact in self.input_artifacts],
            "expected_outputs": list(self.expected_outputs),
            "allowed_artifact_schemas": list(self.allowed_artifact_schemas),
            "requires_approval": self.requires_approval,
            "requires_browser": self.requires_browser,
            "requires_external_api": self.requires_external_api,
            "backend": self.backend,
            "backend_role": self.backend_role,
            "backend_input_policy": self.backend_input_policy,
            "backend_capabilities_required": list(
                self.backend_capabilities_required
            ),
            "model": self.model,
            "role_allowed_actions": list(self.role_allowed_actions),
            "role_forbidden_actions": list(self.role_forbidden_actions),
            "context_memory": (
                self.context_memory.to_dict()
                if self.context_memory is not None
                else None
            ),
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ContextPackage":
        return cls(
            task_id=data["task_id"],
            stage_id=data["stage_id"],
            role=data["role"],
            runner=data["runner"],
            skill=data.get("skill"),
            sandbox=data.get("sandbox", "read_only"),
            input_artifacts=_artifact_from_dicts(data.get("input_artifacts", [])),
            expected_outputs=list(data.get("expected_outputs", [])),
            allowed_artifact_schemas=list(data.get("allowed_artifact_schemas", [])),
            requires_approval=bool(data.get("requires_approval", False)),
            requires_browser=bool(data.get("requires_browser", False)),
            requires_external_api=bool(data.get("requires_external_api", False)),
            backend=data.get("backend"),
            backend_role=data.get("backend_role", "actor"),
            backend_input_policy=data.get("backend_input_policy", "artifact_only"),
            backend_capabilities_required=list(
                data.get("backend_capabilities_required", [])
            ),
            model=data.get("model"),
            role_allowed_actions=list(data.get("role_allowed_actions", [])),
            role_forbidden_actions=list(data.get("role_forbidden_actions", [])),
            context_memory=_context_memory_from_dict(data.get("context_memory")),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class StageResult:
    """Result returned by a LangGraph Node executor."""

    task_id: str
    stage_id: str
    status: StageResultStatus
    artifacts: list[Artifact] = field(default_factory=list)
    message: str = ""
    failure_type: FailureType | str | None = None
    runner_error: RunnerError | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    STATUS_TYPE: ClassVar[type[StageResultStatus]] = StageResultStatus

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "stage_id": self.stage_id,
            "status": _enum_value(self.status),
            "artifacts": [artifact.to_dict() for artifact in self.artifacts],
            "message": self.message,
            "failure_type": _enum_value(self.failure_type),
            "runner_error": (
                self.runner_error.to_dict() if self.runner_error is not None else None
            ),
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StageResult":
        return cls(
            task_id=data["task_id"],
            stage_id=data["stage_id"],
            status=StageResultStatus(data["status"]),
            artifacts=_artifact_from_dicts(data.get("artifacts", [])),
            message=data.get("message", ""),
            failure_type=_failure_type(data.get("failure_type")),
            runner_error=(
                RunnerError.from_dict(data["runner_error"])
                if data.get("runner_error")
                else None
            ),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class RunEvent:
    """Graph execution trace event used by replay and reports."""

    task_id: str
    stage_id: str
    stage_run_id: str
    event_type: str
    message: str
    lifecycle_event_type: str = ""
    lifecycle_version: str = "1"
    domain_stage: str = ""
    lifecycle_source: str = ""
    event_id: str = field(default_factory=lambda: uuid4().hex)
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "task_id": self.task_id,
            "stage_id": self.stage_id,
            "stage_run_id": self.stage_run_id,
            "event_type": self.event_type,
            "message": self.message,
            "lifecycle_event_type": self.lifecycle_event_type,
            "lifecycle_version": self.lifecycle_version,
            "domain_stage": self.domain_stage,
            "lifecycle_source": self.lifecycle_source,
            "created_at": self.created_at,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RunEvent":
        return cls(
            event_id=data.get("event_id", uuid4().hex),
            task_id=data["task_id"],
            stage_id=data["stage_id"],
            stage_run_id=data.get("stage_run_id", ""),
            event_type=data["event_type"],
            message=data.get("message", ""),
            lifecycle_event_type=data.get("lifecycle_event_type", ""),
            lifecycle_version=str(data.get("lifecycle_version", "1")),
            domain_stage=data.get("domain_stage", ""),
            lifecycle_source=data.get("lifecycle_source", ""),
            created_at=data.get("created_at")
            or datetime.now(timezone.utc).isoformat(),
            metadata=dict(data.get("metadata", {})),
        )
