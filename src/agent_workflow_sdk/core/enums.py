from __future__ import annotations

from enum import Enum


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    NEEDS_HUMAN = "needs_human"


class StageResultStatus(str, Enum):
    SUCCESS = "success"
    FAILED = "failed"
    NEEDS_HUMAN = "needs_human"


class AcceptanceStatus(str, Enum):
    ACCEPTED = "accepted"
    NEEDS_REVISION = "needs_revision"
    REJECTED = "rejected"
    NEEDS_HUMAN = "needs_human"


class FailureType(str, Enum):
    VALIDATION_ERROR = "validation_error"
    RUNNER_NOT_FOUND = "runner_not_found"
    BOUNDARY_VIOLATION = "boundary_violation"
    ARTIFACT_ERROR = "artifact_error"
    WORKFLOW_ERROR = "workflow_error"
    RETRY_EXHAUSTED = "retry_exhausted"
    NEEDS_HUMAN = "needs_human"
    RUNNER_ERROR = "runner_error"
