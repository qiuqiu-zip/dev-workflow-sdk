from agent_workflow_sdk import (
    DEFAULT_ROLE_DEFINITIONS,
    RoleDefinition,
    RunnerCapabilities,
    StageContract,
)


def test_contract_models_serialize_round_trip():
    role = RoleDefinition(
        role="executor",
        allowed_actions=["write_declared_outputs"],
        forbidden_actions=["call_external_api"],
        default_sandbox="workspace_write",
        description="executes local work",
    )
    capabilities = RunnerCapabilities(
        runner_name="mock",
        supported_roles=["planner", "executor"],
        supported_sandboxes=["read_only", "workspace_write"],
        can_read_workspace=True,
        can_write_workspace=True,
    )
    contract = StageContract(
        stage_id="execute",
        role="executor",
        runner="mock",
        sandbox="workspace_write",
        inputs=["plan"],
        outputs=["implementation"],
        requires_approval=True,
        allowed_artifact_schemas=["json"],
    )

    assert RoleDefinition.from_dict(role.to_dict()).to_dict() == role.to_dict()
    assert (
        RunnerCapabilities.from_dict(capabilities.to_dict()).to_dict()
        == capabilities.to_dict()
    )
    assert StageContract.from_dict(contract.to_dict()).to_dict() == contract.to_dict()


def test_default_roles_cover_initial_contract_roles():
    assert {
        "planner",
        "investigator",
        "executor",
        "reviewer",
        "browser_tester",
        "human",
    }.issubset(DEFAULT_ROLE_DEFINITIONS)
