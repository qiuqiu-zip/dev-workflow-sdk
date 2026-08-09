from __future__ import annotations


class AgentWorkflowError(Exception):
    """Base exception for public Agent Workflow Control Plane errors."""


class TaskStoreError(AgentWorkflowError):
    pass


class ArtifactStoreError(AgentWorkflowError):
    pass


class SessionStoreError(AgentWorkflowError):
    pass


class EventStoreError(AgentWorkflowError):
    pass


class CheckpointStoreError(AgentWorkflowError):
    pass


class TaskLockError(AgentWorkflowError):
    pass


class WorkflowValidationError(AgentWorkflowError):
    pass


class WorkflowExecutionError(AgentWorkflowError):
    pass


class RunnerRegistryError(AgentWorkflowError):
    pass


class RunnerExecutionError(AgentWorkflowError):
    pass


class BoundaryValidationError(AgentWorkflowError):
    pass


class ArtifactSchemaError(AgentWorkflowError):
    pass


class ReportError(AgentWorkflowError):
    pass


class CliError(AgentWorkflowError):
    pass
