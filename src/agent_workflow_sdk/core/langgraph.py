"""LangGraph terminology aliases for the SDK's stable local contracts."""

from agent_workflow_sdk.core.models import (
    AcceptanceGate,
    Artifact,
    ContextPackage,
    RunEvent,
    StageResult,
    StageRun,
    TaskCheckpoint,
    TaskSession,
)

GraphCheckpoint = TaskCheckpoint
GraphEvent = RunEvent
GraphState = TaskSession
NodeContext = ContextPackage
NodeResult = StageResult
NodeRun = StageRun
StateArtifact = Artifact
ConditionalEdgeGate = AcceptanceGate

__all__ = [
    "ConditionalEdgeGate",
    "GraphCheckpoint",
    "GraphEvent",
    "GraphState",
    "NodeContext",
    "NodeResult",
    "NodeRun",
    "StateArtifact",
]
