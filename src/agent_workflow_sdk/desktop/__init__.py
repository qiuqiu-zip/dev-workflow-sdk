"""Phase 1 desktop/app-server entry points for Agent Workflow."""

from agent_workflow_sdk.desktop.protocol import PROTOCOL_VERSION

__all__ = ["AppServerConfig", "PROTOCOL_VERSION", "create_demo_task"]


def __getattr__(name: str):
    if name in {"AppServerConfig", "create_demo_task"}:
        from agent_workflow_sdk.desktop.app_server import AppServerConfig, create_demo_task

        return {"AppServerConfig": AppServerConfig, "create_demo_task": create_demo_task}[name]
    raise AttributeError(name)
