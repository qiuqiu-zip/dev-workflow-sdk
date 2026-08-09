from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from agent_workflow_sdk.core.enums import AcceptanceStatus
from agent_workflow_sdk.core.errors import WorkflowExecutionError
from agent_workflow_sdk.core.models import AcceptanceGate, Artifact, DeliveryContract


class AcceptanceGateError(WorkflowExecutionError):
    pass


def parse_acceptance_gate(
    stage_id: str,
    acceptance_config: dict[str, Any],
    task_id: str = "",
) -> AcceptanceGate:
    delivery_contract = parse_delivery_contract(acceptance_config, task_id=task_id)
    max_revision_rounds = acceptance_config.get("max_revision_rounds")
    if max_revision_rounds is None and delivery_contract is not None:
        max_revision_rounds = delivery_contract.max_revision_rounds
    return AcceptanceGate(
        stage_id=stage_id,
        result_artifact=acceptance_config.get(
            "result_artifact",
            "acceptance_result",
        ),
        accepted_status=acceptance_config.get(
            "accepted_status",
            AcceptanceStatus.ACCEPTED.value,
        ),
        needs_revision_status=acceptance_config.get(
            "needs_revision_status",
            AcceptanceStatus.NEEDS_REVISION.value,
        ),
        rejected_status=acceptance_config.get(
            "rejected_status",
            AcceptanceStatus.REJECTED.value,
        ),
        needs_human_status=acceptance_config.get(
            "needs_human_status",
            AcceptanceStatus.NEEDS_HUMAN.value,
        ),
        on_accepted=acceptance_config.get("on_accepted"),
        on_needs_revision=acceptance_config.get("on_needs_revision"),
        on_rejected=acceptance_config.get("on_rejected"),
        on_needs_human=acceptance_config.get("on_needs_human"),
        max_revision_rounds=max_revision_rounds,
        delivery_contract=delivery_contract,
        metadata=dict(acceptance_config.get("metadata", {})),
    )


def parse_delivery_contract(
    acceptance_config: dict[str, Any],
    task_id: str = "",
) -> DeliveryContract | None:
    contract_config = _contract_config(acceptance_config)
    if contract_config is None:
        return None
    max_revision_rounds = contract_config.get("max_revision_rounds")
    return DeliveryContract(
        contract_id=contract_config["contract_id"],
        task_id=contract_config.get("task_id", task_id),
        requester_role=contract_config["requester_role"],
        supplier_role=contract_config["supplier_role"],
        acceptor_role=contract_config["acceptor_role"],
        deliverable_artifacts=list(contract_config.get("deliverable_artifacts", [])),
        deliverable_schemas=list(contract_config.get("deliverable_schemas", [])),
        acceptance_criteria=list(contract_config.get("acceptance_criteria", [])),
        revision_schema=contract_config.get("revision_schema", "revision_request"),
        max_revision_rounds=(
            None if max_revision_rounds is None else int(max_revision_rounds)
        ),
        metadata=dict(contract_config.get("metadata", {})),
    )


def _contract_config(acceptance_config: dict[str, Any]) -> dict[str, Any] | None:
    if "contract" in acceptance_config:
        return acceptance_config["contract"]
    if "delivery_contract" in acceptance_config:
        return acceptance_config["delivery_contract"]
    return None


def evaluate_acceptance_gate(
    gate: AcceptanceGate,
    task_id: str,
    artifacts: Iterable[Artifact],
) -> tuple[str, str | None, Artifact]:
    artifact = _find_acceptance_artifact(gate, artifacts)
    if artifact.task_id != task_id:
        raise AcceptanceGateError(
            f"acceptance artifact {artifact.artifact_id!r} belongs to "
            f"{artifact.task_id!r}, not {task_id!r}"
        )
    status_value = artifact.content.get("status")
    if not isinstance(status_value, str) or not status_value:
        raise AcceptanceGateError(
            f"acceptance artifact {artifact.artifact_id!r} missing status"
        )
    known_statuses = {
        gate.accepted_status,
        gate.needs_revision_status,
        gate.rejected_status,
        gate.needs_human_status,
    }
    if status_value not in known_statuses:
        raise AcceptanceGateError(
            f"acceptance status {status_value!r} is not supported for "
            f"stage {gate.stage_id!r}"
        )
    return status_value, gate.transition_for(status_value), artifact


def _find_acceptance_artifact(
    gate: AcceptanceGate,
    artifacts: Iterable[Artifact],
) -> Artifact:
    for artifact in artifacts:
        if artifact.name == gate.result_artifact:
            return artifact
    for artifact in artifacts:
        if artifact.schema == gate.result_artifact:
            return artifact
    for artifact in artifacts:
        if artifact.artifact_id == gate.result_artifact:
            return artifact
    raise AcceptanceGateError(
        f"acceptance result artifact {gate.result_artifact!r} was not produced"
    )
