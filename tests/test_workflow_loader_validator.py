import json

import pytest

from agent_workflow_sdk import WorkflowLoader, WorkflowValidator
from agent_workflow_sdk.workflow.loader import WorkflowLoaderError
from agent_workflow_sdk.workflow.validator import WorkflowValidationError
from tests.helpers import workspace_temp_dir


def valid_workflow():
    return {
        "entry": "plan",
        "max_stage_runs": 5,
        "stages": {
            "plan": {
                "role": "planner",
                "runner": "mock",
                "outputs": ["plan"],
                "on": {"success": "done"},
            },
            "done": {},
        },
    }


def test_workflow_loader_loads_json_file():
    with workspace_temp_dir() as temp_dir:
        path = temp_dir / "workflow.json"
        path.write_text(json.dumps(valid_workflow()), encoding="utf-8")

        loaded = WorkflowLoader().load(path)

        assert loaded["entry"] == "plan"
        assert loaded["stages"]["plan"]["runner"] == "mock"


def test_workflow_loader_rejects_yaml_file():
    with workspace_temp_dir() as temp_dir:
        path = temp_dir / "workflow.yaml"
        path.write_text("entry: plan", encoding="utf-8")

        with pytest.raises(WorkflowLoaderError, match="YAML"):
            WorkflowLoader().load(path)


def test_workflow_validator_rejects_empty_lifecycle_metadata():
    workflow = valid_workflow()
    workflow["stages"]["plan"]["metadata"] = {
        "lifecycle_event_complete": "",
    }

    with pytest.raises(WorkflowValidationError, match="lifecycle_event_complete"):
        WorkflowValidator().validate(workflow)


def test_workflow_validator_accepts_valid_workflow():
    workflow = valid_workflow()
    workflow["stages"]["plan"]["allowed_artifact_schemas"] = [
        "implementation_result"
    ]
    workflow["metadata"] = {
        "backend_policy": {
            "default_actor_backend": "codex_sdk",
            "default_reviewer_backend": "openai_responses_api",
            "default_local_backend": "local",
            "allow_external_api": False,
            "allow_workspace_write": False,
            "allow_shell": False,
            "allow_browser": False,
            "safe_artifact_only_for_api": True,
        }
    }
    workflow["stages"]["plan"].update(
        {
            "backend": "openai_responses_api",
            "backend_role": "planner",
            "backend_input_policy": "artifact_only",
            "backend_capabilities_required": ["external_api"],
            "model": "fake-reviewer",
        }
    )

    assert WorkflowValidator().validate(workflow) is workflow


@pytest.mark.parametrize(
    "workflow,error",
    [
        ({"stages": {"plan": {"runner": "mock"}}}, "entry"),
        ({"entry": "missing", "stages": {"plan": {"runner": "mock"}}}, "entry"),
        (
            {
                "entry": "plan",
                "stages": {
                    "plan": {
                        "runner": "mock",
                        "on": {"success": "missing"},
                    }
                },
            },
            "unknown stage",
        ),
        (
            {
                "entry": "plan",
                "max_stage_runs": 0,
                "stages": {"plan": {"runner": "mock"}},
            },
            "max_stage_runs",
        ),
    ],
)
def test_workflow_validator_rejects_invalid_workflow(workflow, error):
    with pytest.raises(WorkflowValidationError, match=error):
        WorkflowValidator().validate(workflow)


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("inputs", "plan", "inputs"),
        ("outputs", "plan", "outputs"),
        ("requires_approval", "yes", "requires_approval"),
        ("requires_browser", "yes", "requires_browser"),
        ("requires_external_api", "yes", "requires_external_api"),
        ("allowed_artifact_schemas", "final_report", "allowed_artifact_schemas"),
        ("backend", "", "backend"),
        ("backend_role", "writer", "backend_role"),
        ("backend_input_policy", "raw", "backend_input_policy"),
        (
            "backend_capabilities_required",
            "external_api",
            "backend_capabilities_required",
        ),
        ("model", "", "model"),
    ],
)
def test_workflow_validator_rejects_invalid_stage_contract_types(
    field,
    value,
    error,
):
    workflow = valid_workflow()
    workflow["stages"]["plan"][field] = value

    with pytest.raises(WorkflowValidationError, match=error):
        WorkflowValidator().validate(workflow)


def test_workflow_validator_rejects_invalid_backend_policy():
    workflow = valid_workflow()
    workflow["metadata"] = {"backend_policy": {"allow_external_api": "yes"}}

    with pytest.raises(WorkflowValidationError, match="allow_external_api"):
        WorkflowValidator().validate(workflow)


def test_workflow_validator_requires_artifact_only_policy_for_api_backend():
    workflow = valid_workflow()
    workflow["stages"]["plan"].update(
        {
            "backend": "openai_responses_api",
            "backend_role": "planner",
            "backend_input_policy": "artifact_only",
        }
    )

    with pytest.raises(WorkflowValidationError, match="safe_artifact_only_for_api"):
        WorkflowValidator().validate(workflow)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("sandbox", "workspace_write", "workspace_write"),
        ("backend_input_policy", "raw_workspace_allowed", "artifact_only"),
        (
            "backend_capabilities_required",
            ["workspace_write"],
            "workspace_write",
        ),
    ],
)
def test_workflow_validator_rejects_unsafe_api_backend_stage(field, value, error):
    workflow = valid_workflow()
    workflow["metadata"] = {
        "backend_policy": {"safe_artifact_only_for_api": True}
    }
    workflow["stages"]["plan"].update(
        {
            "backend": "openai_responses_api",
            "backend_role": "planner",
            "backend_input_policy": "artifact_only",
        }
    )
    workflow["stages"]["plan"][field] = value

    with pytest.raises(WorkflowValidationError, match=error):
        WorkflowValidator().validate(workflow)


def test_workflow_validator_rejects_missing_role_for_non_terminal_stage():
    workflow = valid_workflow()
    del workflow["stages"]["plan"]["role"]

    with pytest.raises(WorkflowValidationError, match="role"):
        WorkflowValidator().validate(workflow)


def test_workflow_validator_rejects_invalid_stage_sandbox():
    workflow = valid_workflow()
    workflow["stages"]["plan"]["sandbox"] = "networked"

    with pytest.raises(WorkflowValidationError, match="sandbox"):
        WorkflowValidator().validate(workflow)


def test_workflow_validator_rejects_non_string_output_contract_entries():
    workflow = valid_workflow()
    workflow["stages"]["plan"]["allowed_artifact_schemas"] = ["final_report", ""]

    with pytest.raises(WorkflowValidationError, match="non-empty strings"):
        WorkflowValidator().validate(workflow)


def test_workflow_validator_accepts_valid_acceptance_config():
    workflow = valid_workflow()
    workflow["stages"]["plan"]["outputs"] = ["acceptance_result"]
    workflow["stages"]["plan"]["allowed_artifact_schemas"] = ["acceptance_result"]
    workflow["stages"]["plan"]["acceptance"] = {
        "result_artifact": "acceptance_result",
        "on_accepted": "done",
        "on_needs_revision": "done",
        "on_rejected": "done",
        "on_needs_human": "done",
        "max_revision_rounds": 3,
    }

    assert WorkflowValidator().validate(workflow) is workflow


def valid_acceptance_contract():
    return {
        "contract_id": "implementation-contract",
        "requester_role": "planner",
        "supplier_role": "executor",
        "acceptor_role": "reviewer",
        "deliverable_artifacts": ["execute-implementation_result"],
        "deliverable_schemas": ["implementation_result"],
        "acceptance_criteria": ["must satisfy change_plan"],
        "revision_schema": "revision_request",
        "max_revision_rounds": 2,
    }


def test_workflow_validator_accepts_acceptance_contract_config():
    workflow = valid_workflow()
    workflow["stages"]["plan"]["outputs"] = ["acceptance_result"]
    workflow["stages"]["plan"]["allowed_artifact_schemas"] = ["acceptance_result"]
    workflow["stages"]["plan"]["acceptance"] = {
        "result_artifact": "acceptance_result",
        "contract": valid_acceptance_contract(),
        "on_accepted": "done",
        "on_needs_revision": "done",
        "on_rejected": "done",
        "on_needs_human": "done",
    }

    assert WorkflowValidator().validate(workflow) is workflow


@pytest.mark.parametrize(
    "acceptance,error",
    [
        ("yes", "acceptance"),
        ({"result_artifact": 123}, "result_artifact"),
        ({"on_accepted": "missing"}, "unknown stage"),
        ({"max_revision_rounds": "3"}, "max_revision_rounds"),
        ({"accepted_status": "ok"}, "accepted_status"),
    ],
)
def test_workflow_validator_rejects_invalid_acceptance_config(acceptance, error):
    workflow = valid_workflow()
    workflow["stages"]["plan"]["acceptance"] = acceptance

    with pytest.raises(WorkflowValidationError, match=error):
        WorkflowValidator().validate(workflow)


@pytest.mark.parametrize(
    "mutate,error",
    [
        (lambda acceptance: acceptance.update({"contract": "yes"}), "contract"),
        (
            lambda acceptance: acceptance["contract"].pop("contract_id"),
            "contract_id",
        ),
        (
            lambda acceptance: acceptance["contract"].update(
                {"supplier_role": ["executor"]}
            ),
            "supplier_role",
        ),
        (
            lambda acceptance: acceptance["contract"].update(
                {"deliverable_artifacts": "implementation_result"}
            ),
            "deliverable_artifacts",
        ),
        (
            lambda acceptance: acceptance["contract"].update(
                {"acceptance_criteria": "must pass"}
            ),
            "acceptance_criteria",
        ),
        (
            lambda acceptance: acceptance.update({"max_revision_rounds": 1}),
            "conflicts",
        ),
    ],
)
def test_workflow_validator_rejects_invalid_acceptance_contract_config(
    mutate,
    error,
):
    workflow = valid_workflow()
    workflow["stages"]["plan"]["acceptance"] = {
        "result_artifact": "acceptance_result",
        "contract": valid_acceptance_contract(),
        "on_accepted": "done",
        "on_needs_revision": "done",
        "on_rejected": "done",
        "on_needs_human": "done",
        "max_revision_rounds": 2,
    }
    mutate(workflow["stages"]["plan"]["acceptance"])

    with pytest.raises(WorkflowValidationError, match=error):
        WorkflowValidator().validate(workflow)
