from __future__ import annotations

from agent_workflow_sdk.core.models import RoleDefinition


DEFAULT_ROLE_DEFINITIONS: dict[str, RoleDefinition] = {
    "planner": RoleDefinition(
        role="planner",
        allowed_actions=["inspect_context", "plan_steps", "declare_outputs"],
        forbidden_actions=["write_workspace", "use_browser", "call_external_api"],
        default_sandbox="read_only",
        description="Plans the next deterministic workflow steps.",
    ),
    "investigator": RoleDefinition(
        role="investigator",
        allowed_actions=["inspect_context", "read_artifacts", "summarize_findings"],
        forbidden_actions=["write_workspace", "call_external_api"],
        default_sandbox="read_only",
        description="Reads bounded context and artifacts to establish facts.",
    ),
    "executor": RoleDefinition(
        role="executor",
        allowed_actions=["read_artifacts", "write_declared_outputs"],
        forbidden_actions=["call_external_api"],
        default_sandbox="workspace_write",
        description="Executes local deterministic work and produces declared artifacts.",
    ),
    "reviewer": RoleDefinition(
        role="reviewer",
        allowed_actions=["inspect_context", "read_artifacts", "flag_issues"],
        forbidden_actions=["write_workspace", "call_external_api"],
        default_sandbox="read_only",
        description="Reviews stage outputs and reports deterministic findings.",
    ),
    "browser_tester": RoleDefinition(
        role="browser_tester",
        allowed_actions=["inspect_context", "use_browser", "report_observations"],
        forbidden_actions=["call_external_api", "write_workspace"],
        default_sandbox="read_only",
        description="Declares browser-oriented test intent for future runner support.",
    ),
    "human": RoleDefinition(
        role="human",
        allowed_actions=["approve", "reject", "provide_feedback"],
        forbidden_actions=[],
        default_sandbox="none",
        description="Represents a human approval or feedback boundary.",
    ),
}


def default_roles() -> dict[str, RoleDefinition]:
    return {
        role: RoleDefinition.from_dict(definition.to_dict())
        for role, definition in DEFAULT_ROLE_DEFINITIONS.items()
    }


def get_default_role(role: str) -> RoleDefinition | None:
    definition = DEFAULT_ROLE_DEFINITIONS.get(role)
    if definition is None:
        return None
    return RoleDefinition.from_dict(definition.to_dict())
