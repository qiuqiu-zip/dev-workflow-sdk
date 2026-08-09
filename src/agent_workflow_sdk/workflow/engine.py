from __future__ import annotations

import os
import hashlib
import json
from typing import Any
from uuid import uuid4

from agent_workflow_sdk.core.errors import (
    WorkflowExecutionError as BaseWorkflowExecutionError,
)
from agent_workflow_sdk.core.enums import FailureType, StageResultStatus, TaskStatus
from agent_workflow_sdk.core.models import (
    Artifact,
    ContextPackage,
    RunEvent,
    StageRun,
    StageResult,
    TaskCheckpoint,
    TaskSession,
)
from agent_workflow_sdk.lifecycle_events import lifecycle_event_for_stage
from agent_workflow_sdk.lifecycle_metadata import lifecycle_metadata_override
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore
from agent_workflow_sdk.memory.context_builder import ContextBuilder
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.lock_store import FileTaskLock, FileTaskLockStore
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.registry import RunnerRegistry
from agent_workflow_sdk.validation.artifact_schema import ArtifactSchemaError
from agent_workflow_sdk.validation.boundary_validator import (
    BoundaryValidationError,
    BoundaryValidator,
)
from agent_workflow_sdk.workflow.retry_policy import RetryPolicy
from agent_workflow_sdk.workflow.acceptance import (
    AcceptanceGateError,
    evaluate_acceptance_gate,
    parse_acceptance_gate,
)
from agent_workflow_sdk.workflow.validator import WorkflowValidator
from agent_workflow_sdk.workspace import (
    WorktreeManager,
    WorktreeCleanupPlan,
    WorktreeSession,
    WorktreeStatus,
    WriteIsolationPolicy,
)


class WorkflowEngineError(BaseWorkflowExecutionError):
    pass


class WorkflowLimitExceeded(WorkflowEngineError):
    pass


class WorkflowEngine:
    """Graph runtime that executes workflow stage definitions as local nodes."""

    def __init__(
        self,
        workflow: dict[str, Any],
        artifact_store: FileArtifactStore,
        runners: dict[str, BaseRunner] | RunnerRegistry,
        context_builder: ContextBuilder | None = None,
        event_store: FileEventStore | None = None,
        boundary_validator: BoundaryValidator | None = None,
        max_stage_runs: int | None = None,
        retry_policy: RetryPolicy | None = None,
        validator: WorkflowValidator | None = None,
        checkpoint_store: FileCheckpointStore | None = None,
        lock_store: FileTaskLockStore | None = None,
        workflow_id: str | None = None,
        lock_owner: str = "workflow-engine",
        resume_from_checkpoint: bool = True,
        write_isolation_policy: WriteIsolationPolicy | None = None,
        workspace_root: str | None = None,
    ) -> None:
        self.validator = validator or WorkflowValidator()
        self.workflow = self.validator.validate(workflow)
        self.workflow_id = workflow_id or self.workflow.get("workflow_id") or "default"
        self.artifact_store = artifact_store
        self.runner_registry = self._coerce_registry(runners)
        self.context_builder = context_builder or ContextBuilder(artifact_store)
        self.event_store = event_store
        self.boundary_validator = boundary_validator or BoundaryValidator()
        self.retry_policy = retry_policy or RetryPolicy()
        self.max_stage_runs = max_stage_runs or self.workflow.get("max_stage_runs", 20)
        self.checkpoint_store = checkpoint_store
        self.lock_store = lock_store
        self.lock_owner = lock_owner
        self.resume_from_checkpoint = resume_from_checkpoint
        self.write_isolation_policy = write_isolation_policy
        self.workspace_root = workspace_root or self.workflow.get("workspace_root")

    def run(self, task: TaskSession) -> TaskSession:
        task_lock: FileTaskLock | None = None
        if self.lock_store is not None:
            task_lock = self.lock_store.acquire(
                task.task_id,
                owner=self.lock_owner,
                metadata={"workflow_id": self.workflow_id, "owner_pid": os.getpid()},
            )
        try:
            self._apply_checkpoint(task)
            return self._run_task(task)
        finally:
            if task_lock is not None:
                task_lock.release()

    def _run_task(self, task: TaskSession) -> TaskSession:
        if not task.current_stage:
            task.current_stage = self.workflow["entry"]
        task.status = TaskStatus.RUNNING
        revision_rounds: dict[tuple[str, str, str], int] = {}

        for _ in range(self.max_stage_runs):
            stage_id = task.current_stage
            stage_config = self._stage_config(stage_id)

            if self.validator.is_terminal(stage_id, stage_config):
                self._record_event(
                    task.task_id,
                    stage_id,
                    "",
                    "terminal",
                    f"entered terminal stage {stage_id}",
                    stage_metadata=stage_config.get("metadata"),
                )
                task.status = self._terminal_status(stage_id, stage_config)
                self._save_checkpoint(task)
                return task

            runner_name = stage_config["runner"]
            runner = self.runner_registry.get(runner_name)
            isolation_result = self._prepare_write_isolation(task, stage_id, stage_config)
            if isinstance(isolation_result, StageResult):
                result = isolation_result
                attempt = self._next_attempt(task, stage_id)
                stage_run_id = uuid4().hex
                for artifact in result.artifacts:
                    artifact.metadata.setdefault("stage_run_id", stage_run_id)
                    self.artifact_store.write_artifact(artifact)
                task.stage_runs.append(
                    StageRun(
                        task_id=task.task_id,
                        stage_id=stage_id,
                        runner=runner_name,
                        status=result.status,
                        run_id=stage_run_id,
                        attempt=attempt,
                        input_artifact_ids=[],
                        output_artifact_ids=[
                            artifact.artifact_id for artifact in result.artifacts
                        ],
                        metadata=self._stage_run_metadata(result),
                    )
                )
                self._record_event(
                    task.task_id,
                    stage_id,
                    stage_run_id,
                    "write_isolation_blocked",
                    result.message,
                    self._event_metadata(result, attempt),
                )
                task.status = self._status_from_result(result.status)
                self._save_checkpoint(task, stage_run_id)
                return task
            context = self.context_builder.build(task, stage_id, stage_config)
            if isinstance(isolation_result, WorktreeSession):
                context.metadata["worktree_session"] = isolation_result.to_dict()
                context.metadata["execution_cwd"] = isolation_result.worktree_path
                context.metadata["original_workspace_forbidden_write_root"] = (
                    isolation_result.base_workspace
                )
                task.metadata["worktree_session"] = isolation_result.to_dict()
            self.boundary_validator.validate_context(
                task,
                context,
                self.runner_registry,
            )
            attempt = self._next_attempt(task, stage_id)
            stage_run_id = uuid4().hex
            context.metadata["stage_run_id"] = stage_run_id
            context.metadata["attempt"] = attempt
            self._record_event(
                task.task_id,
                stage_id,
                stage_run_id,
                "stage_started",
                f"stage {stage_id} started",
                {"attempt": attempt, "runner": runner_name},
                stage_metadata=stage_config.get("metadata"),
            )
            result = runner.run(context)
            try:
                self.boundary_validator.validate_stage_result(context, result)
            except BoundaryValidationError as exc:
                self._record_event(
                    task.task_id,
                    stage_id,
                    stage_run_id,
                    "boundary_violation",
                    str(exc),
                    {
                        "attempt": attempt,
                        "failure_type": FailureType.BOUNDARY_VIOLATION.value,
                    },
                )
                raise

            if result.metadata:
                task.metadata.update(result.metadata)

            for artifact in result.artifacts:
                try:
                    artifact.metadata.setdefault("stage_run_id", stage_run_id)
                    self.artifact_store.write_artifact(artifact)
                except ArtifactSchemaError as exc:
                    self._record_event(
                        task.task_id,
                        stage_id,
                        stage_run_id,
                        "artifact_error",
                        str(exc),
                        {
                            "attempt": attempt,
                            "artifact_id": artifact.artifact_id,
                            "failure_type": FailureType.ARTIFACT_ERROR.value,
                        },
                    )
                    raise

            task.stage_runs.append(
                StageRun(
                    task_id=task.task_id,
                    stage_id=stage_id,
                    runner=runner_name,
                    status=result.status,
                    run_id=stage_run_id,
                    attempt=attempt,
                    input_artifact_ids=[
                        artifact.artifact_id for artifact in context.input_artifacts
                    ],
                    output_artifact_ids=[
                        artifact.artifact_id for artifact in result.artifacts
                    ],
                    metadata=self._stage_run_metadata(result),
                )
            )
            self._record_event(
                task.task_id,
                stage_id,
                stage_run_id,
                self._event_type_for_result(result.status),
                result.message or f"stage {stage_id} returned {result.status.value}",
                self._event_metadata(result, attempt),
                stage_metadata=stage_config.get("metadata"),
            )

            if (
                result.status is StageResultStatus.FAILED
                and self.retry_policy.should_retry(stage_config, attempt)
            ):
                self._record_event(
                    task.task_id,
                    stage_id,
                    stage_run_id,
                    "retry",
                    f"retrying stage {stage_id}",
                    {"attempt": attempt, "next_attempt": attempt + 1},
                )
                self._save_checkpoint(task, stage_run_id)
                continue

            next_stage = self._next_stage_after_result(
                task,
                stage_id,
                stage_config,
                result,
                stage_run_id,
                revision_rounds,
            )
            if next_stage is None:
                task.status = self._status_from_result(result.status)
                self._save_checkpoint(task, stage_run_id)
                return task
            self._record_event(
                task.task_id,
                stage_id,
                stage_run_id,
                "transition",
                f"transition {stage_id} -> {next_stage}",
                {"from_stage": stage_id, "to_stage": next_stage},
                stage_metadata=stage_config.get("metadata"),
            )
            task.current_stage = next_stage
            self._save_checkpoint(task, stage_run_id)

        raise WorkflowLimitExceeded(
            f"workflow exceeded max_stage_runs={self.max_stage_runs}"
        )

    def _prepare_write_isolation(
        self,
        task: TaskSession,
        stage_id: str,
        stage_config: dict[str, Any],
    ) -> WorktreeSession | StageResult | None:
        policy = self.write_isolation_policy
        if policy is None:
            config = self.workflow.get("write_isolation") or {}
            if not config.get("enabled"):
                return None
            policy = WriteIsolationPolicy(
                enabled=True,
                branch_prefix=config.get("branch_prefix", "codex"),
                worktree_dir_name=config.get("worktree_dir_name", ".awf-worktrees"),
            )
        if not policy.enabled or not policy.needs_worktree(stage_config):
            return None
        existing = task.metadata.get("worktree_session")
        if isinstance(existing, dict):
            cleanup = existing.get("cleanup_plan") or {}
            return WorktreeSession(
                task_id=existing.get("task_id", task.task_id),
                branch=existing.get("branch", ""),
                worktree_path=existing.get("worktree_path", ""),
                base_workspace=existing.get("base_workspace", self.workspace_root or ""),
                base_head=existing.get("base_head", ""),
                cleanup_plan=WorktreeCleanupPlan(
                    worktree_path=cleanup.get("worktree_path", existing.get("worktree_path", "")),
                    branch=cleanup.get("branch", existing.get("branch", "")),
                    requires_approval=bool(cleanup.get("requires_approval", True)),
                    destructive=bool(cleanup.get("destructive", True)),
                ),
            )
        root = self.workspace_root or task.metadata.get("workspace_root")
        if not root:
            return self._write_isolation_blocked(
                task.task_id,
                stage_id,
                "WORKSPACE_ROOT_MISSING",
                "workspace write isolation requires workspace_root",
            )
        manager = WorktreeManager(root, policy)
        status = manager.prepare(task.task_id)
        if not status.ok:
            return self._write_isolation_blocked(
                task.task_id,
                stage_id,
                status.blocker,
                status.message,
                status,
            )
        return manager.session_from_status(task.task_id, status)

    @staticmethod
    def _write_isolation_blocked(
        task_id: str,
        stage_id: str,
        blocker: str,
        message: str,
        status: WorktreeStatus | None = None,
    ) -> StageResult:
        artifact = Artifact(
            task_id=task_id,
            stage_id=stage_id,
            schema="blocked_report",
            content={
                "blocked_at": stage_id,
                "reason": blocker,
                "missing_artifacts": [],
                "next_action": "resolve write isolation blocker before workspace write",
                "retryable": blocker not in {"NON_GIT_WORKSPACE", "WORKSPACE_ROOT_MISSING"},
                "worktree_status": status.to_dict() if status else {},
            },
        )
        return StageResult(
            task_id=task_id,
            stage_id=stage_id,
            status=StageResultStatus.FAILED,
            artifacts=[artifact],
            message=message or blocker,
            failure_type=FailureType.BOUNDARY_VIOLATION,
            metadata={"blocker": blocker},
        )

    def dry_run(self, task: TaskSession, max_steps: int = 20) -> list[str]:
        stage_id = task.current_stage or self.workflow["entry"]
        path = []
        for _ in range(max_steps):
            stage_config = self._stage_config(stage_id)
            path.append(stage_id)
            if self.validator.is_terminal(stage_id, stage_config):
                return path
            next_stage = self._next_stage(
                stage_config,
                StageResultStatus.SUCCESS,
                stage_id=stage_id,
            )
            if next_stage is None:
                return path
            stage_id = next_stage
        raise WorkflowLimitExceeded(f"dry run exceeded max_steps={max_steps}")

    def plan_next(self, task: TaskSession, max_steps: int = 20) -> list[str]:
        return self.dry_run(task, max_steps=max_steps)

    def _apply_checkpoint(self, task: TaskSession) -> None:
        if (
            not self.resume_from_checkpoint
            or self.checkpoint_store is None
            or not self.checkpoint_store.exists(task.task_id)
        ):
            return
        checkpoint = self.checkpoint_store.load(task.task_id)
        task.current_stage = checkpoint.current_stage
        task.status = checkpoint.status
        task.metadata["resumed_from_checkpoint"] = checkpoint.to_dict()

    def _save_checkpoint(
        self,
        task: TaskSession,
        last_stage_run_id: str | None = None,
    ) -> None:
        if self.checkpoint_store is None:
            return
        last_run_id = last_stage_run_id
        if last_run_id is None and task.stage_runs:
            last_run_id = task.stage_runs[-1].run_id
        self.checkpoint_store.save(
            TaskCheckpoint(
                task_id=task.task_id,
                workflow_id=self.workflow_id,
                current_stage=task.current_stage,
                status=task.status,
                stage_run_count=len(task.stage_runs),
                last_stage_run_id=last_run_id,
            )
        )

    @staticmethod
    def _coerce_registry(runners: dict[str, BaseRunner] | RunnerRegistry) -> RunnerRegistry:
        if isinstance(runners, RunnerRegistry):
            return runners
        registry = RunnerRegistry()
        for name, runner in runners.items():
            registry.register(name, runner)
        return registry

    def _stage_config(self, stage_id: str) -> dict[str, Any]:
        try:
            return self.workflow["stages"][stage_id]
        except KeyError as exc:
            raise WorkflowEngineError(f"unknown stage {stage_id!r}") from exc

    @staticmethod
    def _next_stage(
        stage_config: dict[str, Any],
        status: StageResultStatus,
        stage_id: str = "",
    ) -> str | None:
        if status is StageResultStatus.SUCCESS and stage_config.get("acceptance"):
            gate = parse_acceptance_gate(stage_id, stage_config["acceptance"])
            if gate.on_accepted:
                return gate.on_accepted
        transitions = stage_config.get("on", {})
        return transitions.get(status.value)

    def _next_stage_after_result(
        self,
        task: TaskSession,
        stage_id: str,
        stage_config: dict[str, Any],
        result,
        stage_run_id: str,
        revision_rounds: dict[tuple[str, str, str], int],
    ) -> str | None:
        if result.status is not StageResultStatus.SUCCESS:
            return self._next_stage(stage_config, result.status, stage_id=stage_id)
        acceptance_config = stage_config.get("acceptance")
        if not acceptance_config:
            return self._next_stage(stage_config, result.status, stage_id=stage_id)

        gate = parse_acceptance_gate(stage_id, acceptance_config, task_id=task.task_id)
        try:
            acceptance_status, next_stage, artifact = evaluate_acceptance_gate(
                gate,
                task.task_id,
                result.artifacts,
            )
        except AcceptanceGateError as exc:
            self._record_event(
                task.task_id,
                stage_id,
                stage_run_id,
                "acceptance_error",
                str(exc),
            )
            raise WorkflowEngineError(str(exc)) from exc

        contract_id = self._acceptance_contract_id(gate, artifact)
        event_type = f"acceptance_{acceptance_status}"
        message = f"acceptance {acceptance_status}"
        metadata = self._acceptance_event_metadata(
            acceptance_status,
            artifact.artifact_id,
            next_stage,
            gate,
            contract_id,
        )

        if acceptance_status == gate.needs_revision_status:
            revision_round = self._next_revision_round(
                task.task_id,
                stage_id,
                contract_id,
                revision_rounds,
            )
            metadata["revision_round"] = revision_round
            metadata["revision_limit_exceeded"] = False
            if (
                gate.max_revision_rounds is not None
                and revision_round > gate.max_revision_rounds
            ):
                next_stage, routed_status = self._revision_limit_target(gate)
                metadata["next_stage"] = next_stage
                metadata["limit_route_status"] = routed_status
                metadata["revision_limit_exceeded"] = True
                event_type = "acceptance_revision_limit_exceeded"
                message = "acceptance needs_revision exceeded revision limit"
                if next_stage is None:
                    self._record_event(
                        task.task_id,
                        stage_id,
                        stage_run_id,
                        event_type,
                        message,
                        metadata,
                    )
                    raise WorkflowEngineError(
                        f"stage {stage_id!r} revision limit exceeded for "
                        f"contract {contract_id!r}, but neither on_rejected nor "
                        "on_needs_human is configured"
                    )

        self._record_event(
            task.task_id,
            stage_id,
            stage_run_id,
            event_type,
            message,
            metadata,
        )
        return next_stage

    @staticmethod
    def _acceptance_contract_id(gate, artifact) -> str:
        artifact_contract_id = artifact.content.get("contract_id")
        if isinstance(artifact_contract_id, str) and artifact_contract_id:
            return artifact_contract_id
        if gate.delivery_contract is not None:
            return gate.delivery_contract.contract_id
        return gate.stage_id

    @staticmethod
    def _acceptance_event_metadata(
        status: str,
        artifact_id: str,
        next_stage: str | None,
        gate,
        contract_id: str,
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "status": status,
            "result_artifact": artifact_id,
            "next_stage": next_stage,
            "max_revision_rounds": gate.max_revision_rounds,
            "contract_id": contract_id,
        }
        if gate.delivery_contract is not None:
            metadata.update(
                {
                    "requester_role": gate.delivery_contract.requester_role,
                    "supplier_role": gate.delivery_contract.supplier_role,
                    "acceptor_role": gate.delivery_contract.acceptor_role,
                }
            )
        return metadata

    def _next_revision_round(
        self,
        task_id: str,
        stage_id: str,
        contract_id: str,
        revision_rounds: dict[tuple[str, str, str], int],
    ) -> int:
        if self.event_store is not None:
            highest_round = 0
            matched_events = 0
            for event in self.event_store.query(task_id, stage_id=stage_id):
                if event.event_type not in {
                    "acceptance_needs_revision",
                    "acceptance_revision_limit_exceeded",
                }:
                    continue
                if event.metadata.get("contract_id") != contract_id:
                    continue
                matched_events += 1
                revision_round = event.metadata.get("revision_round")
                if isinstance(revision_round, int):
                    highest_round = max(highest_round, revision_round)
            return max(highest_round, matched_events) + 1

        key = (task_id, stage_id, contract_id)
        revision_rounds[key] = revision_rounds.get(key, 0) + 1
        return revision_rounds[key]

    @staticmethod
    def _revision_limit_target(gate) -> tuple[str | None, str | None]:
        if gate.on_rejected:
            return gate.on_rejected, gate.rejected_status
        if gate.on_needs_human:
            return gate.on_needs_human, gate.needs_human_status
        return None, None

    @staticmethod
    def _status_from_result(status: StageResultStatus) -> TaskStatus:
        if status is StageResultStatus.SUCCESS:
            return TaskStatus.COMPLETED
        if status is StageResultStatus.NEEDS_HUMAN:
            return TaskStatus.NEEDS_HUMAN
        return TaskStatus.FAILED

    @staticmethod
    def _terminal_status(stage_id: str, stage_config: dict[str, Any]) -> TaskStatus:
        configured = stage_config.get("status")
        if configured:
            return TaskStatus(configured)
        if stage_id in {"human_review", "needs_human"}:
            return TaskStatus.NEEDS_HUMAN
        if stage_id in {"failed", "stop"}:
            return TaskStatus.FAILED
        return TaskStatus.COMPLETED

    @staticmethod
    def _next_attempt(task: TaskSession, stage_id: str) -> int:
        return 1 + sum(1 for run in task.stage_runs if run.stage_id == stage_id)

    @staticmethod
    def _event_type_for_result(status: StageResultStatus) -> str:
        if status is StageResultStatus.SUCCESS:
            return "stage_completed"
        if status is StageResultStatus.NEEDS_HUMAN:
            return "stage_needs_human"
        return "stage_failed"

    @classmethod
    def _event_metadata(cls, result, attempt: int) -> dict[str, Any]:
        metadata: dict[str, Any] = {"attempt": attempt}
        if result.failure_type:
            metadata["failure_type"] = cls._value(result.failure_type)
        if result.runner_error:
            metadata["runner_error"] = result.runner_error.to_dict()
        return metadata

    @classmethod
    def _stage_run_metadata(cls, result) -> dict[str, Any]:
        metadata: dict[str, Any] = {}
        if result.message:
            metadata["message"] = result.message
        if result.failure_type:
            metadata["failure_type"] = cls._value(result.failure_type)
        if result.runner_error:
            metadata["runner_error"] = result.runner_error.to_dict()
        return metadata

    @staticmethod
    def _value(value) -> Any:
        return value.value if hasattr(value, "value") else value

    def _record_event(
        self,
        task_id: str,
        stage_id: str,
        stage_run_id: str,
        event_type: str,
        message: str,
        metadata: dict[str, Any] | None = None,
        stage_metadata: dict[str, Any] | None = None,
    ) -> None:
        if self.event_store is None:
            return
        merged_metadata = {
            **(metadata or {}),
            **lifecycle_metadata_override(stage_metadata, event_type),
        }
        lifecycle_event_type, domain_stage = lifecycle_event_for_stage(
            stage_id,
            event_type,
            merged_metadata,
        )
        event_metadata = dict(merged_metadata)
        event_metadata.setdefault("lifecycle_event_type", lifecycle_event_type)
        event_metadata.setdefault("lifecycle_version", "1")
        event_metadata.setdefault("domain_stage", domain_stage)
        event_metadata.setdefault("lifecycle_source", "default_mapper")
        self.event_store.append(
            RunEvent(
                task_id=task_id,
                stage_id=stage_id,
                stage_run_id=stage_run_id,
                event_type=event_type,
                message=message,
                lifecycle_event_type=lifecycle_event_type,
                lifecycle_version="1",
                domain_stage=domain_stage,
                lifecycle_source=str(event_metadata.get("lifecycle_source") or "default_mapper"),
                metadata=event_metadata,
            )
        )
