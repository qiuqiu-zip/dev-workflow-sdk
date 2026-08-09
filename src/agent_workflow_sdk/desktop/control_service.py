from __future__ import annotations

import difflib
import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.core.models import Artifact, RunEvent, TaskCheckpoint
from agent_workflow_sdk import __version__
from agent_workflow_sdk.desktop.conversation_service import (
    ConversationCommandService,
    append_transcript_entry,
    conversation_lock_path,
    conversation_registry_path,
    conversation_session_path,
    load_conversation_registry,
    read_transcript_entries,
    safe_conversation_id,
)
from agent_workflow_sdk.memory.artifact_store import (
    ArtifactStoreError,
    FileArtifactStore,
    _FileLock,
    _atomic_write_text,
)
from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.task_store import FileTaskStore
from agent_workflow_sdk.project_resolver import (
    FileProjectRegistry,
    ProjectProfile,
    WorkspaceProfile,
)
from agent_workflow_sdk.scheduler import (
    QUEUE_STATUS_COMPLETED,
    QUEUE_STATUS_FAILED,
    QUEUE_STATUS_QUEUED,
    QUEUE_STATUS_RUNNING,
    QUEUE_STATUS_WAITING,
    FilePersistentTaskQueue,
    WorkerProcessRegistry,
)


class DesktopControlError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


TERMINAL_PREVIEW_LIMIT = 4_000


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_id(value: str, field: str) -> str:
    normalized = "".join(
        character if character.isalnum() or character in "-_." else "-"
        for character in str(value or "").strip()
    ).strip("-.")
    if not normalized:
        raise DesktopControlError("INVALID_IDENTIFIER", f"{field} is required")
    return normalized[:120]


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
    )


class DesktopControlService:
    """Persistent command surface used by the desktop product UI."""

    SETTINGS_DEFAULTS: dict[str, Any] = {
        "theme": "system",
        "language": "zh",
        "model": "gpt-5.3-codex-spark",
        "reasoning_effort": "low",
        "backend": "codex",
        "default_project": "",
        "approval_policy": "on_request",
        "workspace_write_policy": "approval_required",
        "notifications": True,
        "startup": False,
        "auto_update": True,
    }
    SETTINGS_ENUMS = {
        "theme": {"system", "light", "dark"},
        "language": {"zh", "en"},
        "reasoning_effort": {"low", "medium", "high", "xhigh"},
        "backend": {"codex"},
        "approval_policy": {"on_request", "always", "never"},
        "workspace_write_policy": {"approval_required", "readonly"},
    }
    TASK_ACTIONS = {
        "pause",
        "resume",
        "stop",
        "cancel",
        "retry",
        "repair",
        "approve",
        "reject",
        "allow_same_type",
    }

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.desktop_root = self.root / "_desktop"
        self.config_root = self.desktop_root / "config"
        self.data_root = self.desktop_root / "data"
        self.control_root = self.desktop_root / "controls"
        self.settings_path = self.config_root / "settings.json"
        self.receipts_path = self.data_root / "control-receipts.jsonl"
        self.global_lock_path = self.data_root / "desktop-control.lock"
        self.approvals_path = self.data_root / "desktop-approvals.json"
        self.terminals_path = self.data_root / "terminal-sessions.json"
        self.project_registry_path = self.config_root / "project-registry.json"
        self.task_store = FileTaskStore(self.root)
        self.event_store = FileEventStore(self.root)
        self.artifact_store = FileArtifactStore(self.root)
        self.queue = FilePersistentTaskQueue(self.root)

    def settings(self) -> dict[str, Any]:
        stored = self._read_json(self.settings_path, {})
        values = {**self.SETTINGS_DEFAULTS, **stored.get("settings", {})}
        return {
            "settings": values,
            "updated_at": stored.get("updated_at", ""),
            "path": str(self.settings_path),
        }

    def lifecycle(self) -> dict[str, Any]:
        executable = Path(sys.executable).resolve()
        return {
            "app_version": __version__,
            "runtime": "frozen_sidecar" if getattr(sys, "frozen", False) else "python",
            "executable": str(executable),
            "run_root": str(self.root),
            "data_root": str(self.data_root),
            "settings_path": str(self.settings_path),
            "installed": bool(getattr(sys, "frozen", False)),
            "auto_update_enabled": bool(
                self.settings()["settings"].get("auto_update", True)
            ),
        }

    def update_settings(self, changes: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(changes) - set(self.SETTINGS_DEFAULTS))
        if unknown:
            raise DesktopControlError(
                "INVALID_SETTINGS",
                f"unsupported settings: {', '.join(unknown)}",
            )
        current = self.settings()["settings"]
        for key, value in changes.items():
            if key in self.SETTINGS_ENUMS and value not in self.SETTINGS_ENUMS[key]:
                raise DesktopControlError(
                    "INVALID_SETTINGS",
                    f"{key} must be one of {sorted(self.SETTINGS_ENUMS[key])}",
                )
            if key in {"notifications", "startup", "auto_update"} and not isinstance(
                value, bool
            ):
                raise DesktopControlError(
                    "INVALID_SETTINGS", f"{key} must be boolean"
                )
            current[key] = value
        payload = {"schema_version": 1, "settings": current, "updated_at": _utc_now()}
        with _FileLock(self.settings_path.with_suffix(".lock")):
            _atomic_json(self.settings_path, payload)
        self._receipt("settings.updated", "settings", {"changes": changes})
        return self.settings()

    def projects(self) -> dict[str, Any]:
        projects = []
        for project in FileProjectRegistry(self.project_registry_path).load():
            item = project.to_dict()
            item["workspaces"] = [
                {**workspace.to_dict(), **self._workspace_status(Path(workspace.root))}
                for workspace in project.workspaces
            ]
            projects.append(item)
        return {
            "projects": projects,
            "count": len(projects),
            "registry_path": str(self.project_registry_path),
        }

    def create_project(self, body: dict[str, Any]) -> dict[str, Any]:
        with _FileLock(self.global_lock_path, timeout_seconds=15):
            return self._create_project_unlocked(body)

    def _create_project_unlocked(self, body: dict[str, Any]) -> dict[str, Any]:
        project_id = _safe_id(str(body.get("project_id") or body.get("name") or ""), "project_id")
        name = str(body.get("name") or project_id).strip()
        source_root = Path(str(body.get("root") or "")).expanduser().resolve()
        if not source_root.is_dir():
            raise DesktopControlError(
                "PROJECT_PATH_INVALID", f"workspace does not exist: {source_root}"
            )
        source_status = self._workspace_status(source_root)
        if not source_status["git_repository"]:
            raise DesktopControlError(
                "PROJECT_NOT_GIT_WORKSPACE",
                f"workspace is not a Git repository: {source_root}",
            )
        root = source_root
        qa_worktree_created = False
        if bool(body.get("create_qa_worktree")):
            worktree_root = self.desktop_root / "worktrees"
            worktree_root.mkdir(parents=True, exist_ok=True)
            root = (
                worktree_root
                / _safe_id(
                    str(
                        body.get("qa_worktree_name")
                        or f"{project_id}-qa-{int(time.time())}"
                    ),
                    "qa_worktree_name",
                )
            ).resolve()
            if root.exists():
                raise DesktopControlError(
                    "QA_WORKTREE_ALREADY_EXISTS", str(root), status=409
                )
            created = subprocess.run(
                [
                    "git",
                    "-C",
                    str(source_root),
                    "worktree",
                    "add",
                    "--detach",
                    str(root),
                    "HEAD",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            if created.returncode != 0:
                raise DesktopControlError(
                    "QA_WORKTREE_CREATE_FAILED",
                    created.stderr.strip() or created.stdout.strip(),
                )
            qa_worktree_created = True
        status = self._workspace_status(root)
        registry = FileProjectRegistry(self.project_registry_path)
        projects = registry.load()
        if any(item.project_id == project_id for item in projects):
            raise DesktopControlError(
                "PROJECT_ALREADY_EXISTS", project_id, status=409
            )
        workspace_id = _safe_id(
            str(body.get("workspace_id") or f"{project_id}-default"), "workspace_id"
        )
        project = ProjectProfile(
            project_id=project_id,
            name=name,
            aliases=list(body.get("aliases") or []),
            requirement_hosts=list(body.get("requirement_hosts") or []),
            workspaces=[
                WorkspaceProfile(
                    workspace_id=workspace_id,
                    root=str(root),
                    project_id=project_id,
                    aliases=list(body.get("workspace_aliases") or []),
                    requirement_hosts=list(body.get("requirement_hosts") or []),
                    requirement_path_prefixes=list(
                        body.get("requirement_path_prefixes") or []
                    ),
                )
            ],
        )
        registry.bind(project)
        receipt = self._receipt(
            "project.created",
            project_id,
            {
                "project": project.to_dict(),
                "workspace_status": status,
                "source_root": str(source_root),
                "qa_worktree_created": qa_worktree_created,
            },
        )
        return {
            "project": project.to_dict(),
            "workspace_status": status,
            "source_root": str(source_root),
            "qa_worktree_created": qa_worktree_created,
            "receipt": receipt,
        }

    def update_project(self, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        with _FileLock(self.global_lock_path, timeout_seconds=15):
            return self._update_project_unlocked(project_id, body)

    def _update_project_unlocked(
        self, project_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        project_id = _safe_id(project_id, "project_id")
        registry = FileProjectRegistry(self.project_registry_path)
        projects = registry.load()
        project = next((item for item in projects if item.project_id == project_id), None)
        if project is None:
            raise DesktopControlError("PROJECT_NOT_FOUND", project_id, status=404)
        if "name" in body:
            project.name = str(body["name"]).strip() or project.project_id
        if "root" in body:
            root = Path(str(body["root"])).expanduser().resolve()
            if not root.is_dir() or not self._workspace_status(root)["git_repository"]:
                raise DesktopControlError(
                    "PROJECT_PATH_INVALID", f"workspace must be an existing Git repository: {root}"
                )
            if project.workspaces:
                project.workspaces[0].root = str(root)
            else:
                project.workspaces.append(
                    WorkspaceProfile(
                        workspace_id=f"{project_id}-default",
                        root=str(root),
                        project_id=project_id,
                    )
                )
        registry.save(projects)
        receipt = self._receipt(
            "project.updated", project_id, {"project": project.to_dict()}
        )
        return {"project": project.to_dict(), "receipt": receipt}

    def remove_project(self, project_id: str, *, confirmed: bool) -> dict[str, Any]:
        with _FileLock(self.global_lock_path, timeout_seconds=15):
            return self._remove_project_unlocked(project_id, confirmed=confirmed)

    def _remove_project_unlocked(
        self, project_id: str, *, confirmed: bool
    ) -> dict[str, Any]:
        project_id = _safe_id(project_id, "project_id")
        if not confirmed:
            raise DesktopControlError(
                "CONFIRMATION_REQUIRED",
                "project removal requires confirmed=true",
                status=409,
            )
        registry = FileProjectRegistry(self.project_registry_path)
        projects = registry.load()
        if not any(item.project_id == project_id for item in projects):
            raise DesktopControlError("PROJECT_NOT_FOUND", project_id, status=404)
        registry.save([item for item in projects if item.project_id != project_id])
        receipt = self._receipt(
            "project.removed",
            project_id,
            {"files_deleted": False, "workspace_deleted": False},
        )
        return {"project_id": project_id, "removed": True, "receipt": receipt}

    def update_conversation(
        self, conversation_id: str, action: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        conversation_id = safe_conversation_id(conversation_id)
        action = str(action or "").strip().lower()
        if action not in {"rename", "pin", "unpin", "archive", "restore", "delete", "bind_project"}:
            raise DesktopControlError("UNSUPPORTED_CONVERSATION_ACTION", action)
        if action == "delete" and not bool(body.get("confirmed")):
            raise DesktopControlError(
                "CONFIRMATION_REQUIRED",
                "conversation delete requires confirmed=true",
                status=409,
            )
        lock = conversation_lock_path(self.root, conversation_id)
        with _FileLock(lock, timeout_seconds=10):
            registry = load_conversation_registry(self.root)
            conversations = list(registry.get("conversations") or [])
            item = next(
                (
                    candidate
                    for candidate in conversations
                    if str(candidate.get("conversation_id") or "") == conversation_id
                ),
                None,
            )
            if item is None:
                raise DesktopControlError(
                    "CONVERSATION_NOT_FOUND", conversation_id, status=404
                )
            if action == "rename":
                title = str(body.get("title") or "").strip()
                if not title:
                    raise DesktopControlError("INVALID_TITLE", "title is required")
                item["title"] = title[:200]
            elif action in {"pin", "unpin"}:
                item["pinned"] = action == "pin"
            elif action in {"archive", "restore"}:
                item["archived"] = action == "archive"
                item["status_bucket"] = "archived" if action == "archive" else "active"
            elif action == "delete":
                item["deleted"] = True
                item["archived"] = True
                item["status_bucket"] = "deleted"
            elif action == "bind_project":
                project_id = _safe_id(str(body.get("project_id") or ""), "project_id")
                known = {
                    project.project_id
                    for project in FileProjectRegistry(self.project_registry_path).load()
                }
                if project_id not in known:
                    raise DesktopControlError(
                        "PROJECT_NOT_FOUND", project_id, status=404
                    )
                item["project_id"] = project_id
            item["updated_at"] = _utc_now()
            registry["conversations"] = conversations
            _atomic_json(conversation_registry_path(self.root), registry)
            session_path = conversation_session_path(self.root, conversation_id)
            if session_path.exists():
                session = self._read_json(session_path, {})
                session.update(
                    {
                        "title": item.get("title", ""),
                        "project_id": item.get("project_id", ""),
                        "status": item.get("status_bucket", "active"),
                        "pinned": bool(item.get("pinned")),
                        "archived": bool(item.get("archived")),
                        "deleted": bool(item.get("deleted")),
                        "updated_at": item["updated_at"],
                    }
                )
                _atomic_json(session_path, session)
        receipt = self._receipt(
            f"conversation.{action}", conversation_id, {"conversation": item}
        )
        return {"conversation": item, "receipt": receipt}

    def task_action(
        self, task_id: str, action: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        with _FileLock(self.global_lock_path, timeout_seconds=15):
            return self._task_action_unlocked(task_id, action, body)

    def _task_action_unlocked(
        self, task_id: str, action: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        task_id = _safe_id(task_id, "task_id")
        action = str(action or "").lower()
        if action not in self.TASK_ACTIONS:
            raise DesktopControlError("UNSUPPORTED_TASK_ACTION", action)
        if not self.task_store.exists(task_id):
            raise DesktopControlError("TASK_NOT_FOUND", task_id, status=404)
        task = self.task_store.load(task_id)
        before = {
            "status": task.status.value,
            "current_stage": task.current_stage,
            "lifecycle_state": str(task.metadata.get("desktop_lifecycle_state") or ""),
        }
        queue_record = next(
            (record for record in self.queue.list_records() if record.task_id == task_id),
            None,
        )
        queue_status = queue_record.status if queue_record is not None else ""
        if action == "pause":
            if queue_status not in {QUEUE_STATUS_QUEUED, QUEUE_STATUS_RUNNING}:
                raise DesktopControlError(
                    "TASK_ACTION_NOT_ALLOWED",
                    f"pause is not allowed from queue state {queue_status or 'none'}",
                    status=409,
                )
            self._write_control_signal(task_id, "pause")
            try:
                terminated = self._terminate_registered_workers(task_id)
            except Exception:
                self._clear_control_signal(task_id)
                raise
            if queue_record is not None:
                self.queue.mark(
                    task_id,
                    QUEUE_STATUS_WAITING,
                    error="pause requested by desktop user",
                )
            task.status = TaskStatus.NEEDS_HUMAN
            task.metadata["desktop_lifecycle_state"] = "paused"
            task.metadata["terminated_worker_pids"] = terminated
        elif action == "resume":
            if queue_status == QUEUE_STATUS_WAITING:
                self.queue.resume_waiting(
                    task_id,
                    stage=task.current_stage,
                    metadata={"source": "desktop_ui"},
                )
            elif queue_status != QUEUE_STATUS_QUEUED:
                raise DesktopControlError(
                    "TASK_ACTION_NOT_ALLOWED",
                    f"resume is not allowed from queue state {queue_status or 'none'}",
                    status=409,
                )
            task.status = TaskStatus.PENDING
            task.metadata["desktop_lifecycle_state"] = "queued"
            self._clear_control_signal(task_id)
        elif action in {"stop", "cancel"}:
            if queue_status not in {
                QUEUE_STATUS_QUEUED,
                QUEUE_STATUS_RUNNING,
                QUEUE_STATUS_WAITING,
            }:
                raise DesktopControlError(
                    "TASK_ACTION_NOT_ALLOWED",
                    f"{action} is not allowed from queue state {queue_status or 'none'}",
                    status=409,
                )
            self._write_control_signal(task_id, action)
            try:
                terminated = self._terminate_registered_workers(task_id)
            except Exception:
                self._clear_control_signal(task_id)
                raise
            if queue_record is not None:
                self.queue.mark(task_id, QUEUE_STATUS_FAILED, error=f"{action} requested by desktop user")
            task.status = TaskStatus.FAILED
            task.metadata["desktop_lifecycle_state"] = (
                "stopped" if action == "stop" else "cancelled"
            )
            task.metadata["terminated_worker_pids"] = terminated
        elif action == "retry":
            if queue_status not in {QUEUE_STATUS_FAILED, QUEUE_STATUS_COMPLETED, ""}:
                raise DesktopControlError(
                    "TASK_ACTION_NOT_ALLOWED",
                    f"retry is not allowed from queue state {queue_status}",
                    status=409,
                )
            retry_id = f"{task_id}-retry-{int(time.time())}"
            retry_task = type(task).from_dict(task.to_dict())
            retry_task.task_id = retry_id
            retry_task.status = TaskStatus.PENDING
            retry_task.current_stage = "desktop_conversation_agent"
            for key in (
                "scheduler_error",
                "scheduler_claim",
                "scheduler_owner_pid",
                "scheduler_child_process_registry",
                "workspace_change_approval_id",
                "workspace_change_proposal_artifact_id",
                "workspace_write_receipt_artifact_id",
                "approval_required",
                "backend_selected",
                "backend_used",
                "sdk_call_attempted",
                "sdk_call_succeeded",
                "fallback_used",
                "fake_backend_used",
                "model_input_ref",
                "provider_trace_path",
                "provider_trace_sha256",
                "provider_actual_model_field_path",
                "actual_model",
                "worker_pid",
                "worker_argv",
                "worker_executable",
                "worker_exit_code",
                "worker_stdout_ref",
                "worker_stderr_ref",
                "worker_registry_ref",
                "start_at",
                "end_at",
                "duration_seconds",
                "final_status",
                "accepted",
                "workspace_change_count",
                "workspace_write_performed",
                "report_path",
                "before_sha256",
                "after_sha256",
                "diff_ref",
                "checkpoint_ref",
            ):
                retry_task.metadata.pop(key, None)
            retry_task.metadata.update(
                {
                    "retry_of_task_id": task_id,
                    "desktop_lifecycle_state": "queued",
                    "workflow_stage_run_id": (
                        f"{retry_id}-stage-{uuid.uuid4().hex[:8]}"
                    ),
                    "model_invocation_id": (
                        f"{retry_id}-model-{uuid.uuid4().hex[:8]}"
                    ),
                    "updated_at": _utc_now(),
                }
            )
            self.task_store.create(retry_task)
            self.queue.enqueue(
                retry_task,
                dedupe_key=f"desktop-retry-{retry_id}",
                project_key=str(task.metadata.get("conversation_id") or ""),
                integration_serial=True,
                metadata={
                    "retry_of_task_id": task_id,
                    "source": "desktop_ui",
                    "conversation_id": str(
                        retry_task.metadata.get("conversation_id") or ""
                    ),
                    "idempotency_key": str(
                        retry_task.metadata.get("idempotency_key") or ""
                    ),
                    "user_turn_id": str(
                        retry_task.metadata.get("current_user_turn_id") or ""
                    ),
                },
            )
            self._event(
                retry_id,
                "task.retry_created",
                "desktop user created a retry task",
                {"retry_of_task_id": task_id},
            )
            receipt = self._receipt(
                "task.retry", task_id, {"retry_task_id": retry_id}
            )
            return {
                "task": retry_task.to_dict(),
                "retry_task_id": retry_id,
                "receipt": receipt,
            }
        elif action == "repair":
            repairs = []
            for path in (
                self.root
                / "_scheduler"
                / "resume-repair-required"
                / f"{task_id}.json",
                self.root / task_id / "artifact-repair-required.json",
            ):
                if path.exists():
                    repairs.append(str(path))
            if not repairs:
                raise DesktopControlError(
                    "TASK_ACTION_NOT_ALLOWED",
                    "repair is only available when a repair marker is present",
                    status=409,
                )
            task.metadata["desktop_lifecycle_state"] = "repair_requested"
            task.metadata["repair_markers"] = repairs
        elif action in {"approve", "reject", "allow_same_type"}:
            return self._resolve_task_approval(
                task,
                approved=action in {"approve", "allow_same_type"},
                decision=action,
                body=body,
            )
        task.metadata["updated_at"] = _utc_now()
        self.task_store.save(task)
        self._event(
            task_id,
            f"task.{action}_requested",
            f"desktop user requested {action}",
            {"before": before, "queue_status_before": queue_status},
        )
        receipt = self._receipt(
            f"task.{action}",
            task_id,
            {"before": before, "after": task.to_dict()},
        )
        return {"task": task.to_dict(), "receipt": receipt}

    def search(self, query: str) -> dict[str, Any]:
        needle = str(query or "").strip().lower()
        if len(needle) < 2:
            return {"query": query, "results": [], "count": 0}
        results: list[dict[str, Any]] = []
        registry = load_conversation_registry(self.root)
        for item in registry.get("conversations", []):
            conversation_id = str(item.get("conversation_id") or "")
            if bool(item.get("deleted")):
                continue
            fields = [conversation_id, str(item.get("title") or "")]
            entries = read_transcript_entries(self.root, conversation_id)
            fields.extend(str(entry.get("message") or "") for entry in entries[-100:])
            if needle in "\n".join(fields).lower():
                results.append(
                    {
                        "kind": "conversation",
                        "id": conversation_id,
                        "title": str(item.get("title") or conversation_id),
                        "subtitle": f"{len(entries)} transcript entries",
                    }
                )
        for task in self.task_store.list():
            fields = [
                task.task_id,
                str(task.metadata.get("title") or ""),
                str(task.current_stage),
                str(task.status.value),
            ]
            if needle in "\n".join(fields).lower():
                results.append(
                    {
                        "kind": "task",
                        "id": task.task_id,
                        "title": str(task.metadata.get("title") or task.task_id),
                        "subtitle": f"{task.status.value} · {task.current_stage}",
                    }
                )
            try:
                artifacts = self.artifact_store.list_artifacts(task.task_id)
            except ArtifactStoreError:
                artifacts = []
            for artifact in artifacts:
                fields = [
                    artifact.artifact_id,
                    artifact.name,
                    artifact.kind,
                    artifact.schema,
                    json.dumps(artifact.content, ensure_ascii=False)[:100_000],
                ]
                if needle in "\n".join(fields).lower():
                    results.append(
                        {
                            "kind": "artifact",
                            "id": artifact.artifact_id,
                            "task_id": task.task_id,
                            "title": artifact.name,
                            "subtitle": f"{task.task_id} - {artifact.schema}",
                        }
                    )
            for metadata_key in ("report_path", "diff_ref"):
                raw_path = str(task.metadata.get(metadata_key) or "")
                path = Path(raw_path) if raw_path else None
                if path is None or not path.is_file():
                    continue
                searchable = path.name
                if path.stat().st_size <= 200_000:
                    try:
                        searchable += "\n" + path.read_text(
                            encoding="utf-8", errors="replace"
                        )
                    except OSError:
                        pass
                if needle in searchable.lower():
                    results.append(
                        {
                            "kind": "file",
                            "id": str(path.resolve()),
                            "task_id": task.task_id,
                            "title": path.name,
                            "subtitle": f"{task.task_id} - {metadata_key}",
                        }
                    )
        for project in FileProjectRegistry(self.project_registry_path).load():
            fields = [project.project_id, project.name, *project.aliases]
            fields.extend(workspace.root for workspace in project.workspaces)
            if needle in "\n".join(fields).lower():
                results.append(
                    {
                        "kind": "project",
                        "id": project.project_id,
                        "title": project.name or project.project_id,
                        "subtitle": project.workspaces[0].root
                        if project.workspaces
                        else "",
                    }
                )
        return {"query": query, "results": results[:100], "count": len(results[:100])}

    def terminals(self) -> dict[str, Any]:
        payload = self._read_json(
            self.terminals_path, {"schema_version": 1, "sessions": []}
        )
        # Terminal history can contain multi-megabyte stdout. The list endpoint is
        # a UI summary path; keep the renderable tail and exact byte counters here.
        sessions = []
        for raw_session in payload.get("sessions", []):
            session = dict(raw_session)
            commands = []
            for raw_command in raw_session.get("commands", []):
                command = dict(raw_command)
                for stream_name in ("stdout", "stderr"):
                    if stream_name not in raw_command and not raw_command.get(f"{stream_name}_bytes"):
                        continue
                    value = str(raw_command.get(stream_name) or "")
                    byte_count = int(raw_command.get(f"{stream_name}_bytes") or len(value.encode("utf-8")))
                    command[f"{stream_name}_bytes"] = byte_count
                    command[f"{stream_name}_truncated"] = byte_count > TERMINAL_PREVIEW_LIMIT
                    command[stream_name] = value[-TERMINAL_PREVIEW_LIMIT:]
                commands.append(command)
            session["commands"] = commands
            sessions.append(session)
        return {"sessions": sessions, "count": len(sessions)}

    def create_terminal(self, body: dict[str, Any]) -> dict[str, Any]:
        with _FileLock(self.global_lock_path, timeout_seconds=15):
            return self._create_terminal_unlocked(body)

    def _create_terminal_unlocked(self, body: dict[str, Any]) -> dict[str, Any]:
        project_id = _safe_id(str(body.get("project_id") or ""), "project_id")
        project = next(
            (
                item
                for item in FileProjectRegistry(self.project_registry_path).load()
                if item.project_id == project_id
            ),
            None,
        )
        if project is None or not project.workspaces:
            raise DesktopControlError("PROJECT_NOT_FOUND", project_id, status=404)
        cwd = Path(str(body.get("cwd") or project.workspaces[0].root)).resolve()
        workspace = Path(project.workspaces[0].root).resolve()
        try:
            cwd.relative_to(workspace)
        except ValueError as exc:
            raise DesktopControlError(
                "TERMINAL_CWD_OUTSIDE_PROJECT",
                "terminal cwd must remain inside the selected project",
            ) from exc
        if not cwd.is_dir():
            raise DesktopControlError("TERMINAL_CWD_INVALID", str(cwd))
        payload = self._read_json(
            self.terminals_path, {"schema_version": 1, "sessions": []}
        )
        session = {
            "terminal_id": f"terminal-{uuid.uuid4().hex[:12]}",
            "project_id": project_id,
            "cwd": str(cwd),
            "status": "ready",
            "commands": [],
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
        payload.setdefault("sessions", []).append(session)
        self._save_terminal_payload(payload)
        receipt = self._receipt("terminal.created", session["terminal_id"], session)
        return {"session": session, "receipt": receipt}

    def request_terminal_command(
        self, terminal_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        with _FileLock(self.global_lock_path, timeout_seconds=15):
            return self._request_terminal_command_unlocked(terminal_id, body)

    def _request_terminal_command_unlocked(
        self, terminal_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        terminal_id = _safe_id(terminal_id, "terminal_id")
        command = str(body.get("command") or "").strip()
        if not command:
            raise DesktopControlError("EMPTY_COMMAND", "command is required")
        payload, session = self._terminal_session(terminal_id)
        approval_id = f"approval-{uuid.uuid4().hex[:12]}"
        approvals = self._read_json(
            self.approvals_path, {"schema_version": 1, "approvals": []}
        )
        approval = {
            "approval_id": approval_id,
            "kind": "terminal_command",
            "state": "pending",
            "terminal_id": terminal_id,
            "project_id": session["project_id"],
            "cwd": session["cwd"],
            "command": command,
            "stream": bool(body.get("stream", False)),
            "risk": "Runs a local process in the selected project workspace.",
            "created_at": _utc_now(),
        }
        approvals.setdefault("approvals", []).append(approval)
        _atomic_json(self.approvals_path, approvals)
        session["commands"].append(
            {
                "command_id": f"command-{uuid.uuid4().hex[:12]}",
                "command": command,
                "approval_id": approval_id,
                "status": "waiting_approval",
                "streaming": bool(body.get("stream", False)),
                "created_at": _utc_now(),
            }
        )
        session["updated_at"] = _utc_now()
        self._save_terminal_payload(payload)
        receipt = self._receipt(
            "terminal.command_requested", terminal_id, approval
        )
        return {"approval": approval, "session": session, "receipt": receipt}

    def approvals(self) -> dict[str, Any]:
        payload = self._read_json(
            self.approvals_path, {"schema_version": 1, "approvals": []}
        )
        return {
            "approvals": payload.get("approvals", []),
            "count": len(payload.get("approvals", [])),
        }

    def resolve_approval(
        self, approval_id: str, *, decision: str, decided_by: str = "desktop-user"
    ) -> dict[str, Any]:
        with _FileLock(self.global_lock_path, timeout_seconds=15):
            return self._resolve_approval_unlocked(
                approval_id,
                decision=decision,
                decided_by=decided_by,
            )

    def _resolve_approval_unlocked(
        self, approval_id: str, *, decision: str, decided_by: str = "desktop-user"
    ) -> dict[str, Any]:
        approval_id = _safe_id(approval_id, "approval_id")
        normalized = str(decision or "").lower()
        if normalized not in {"approve", "reject", "allow_same_type"}:
            raise DesktopControlError(
                "INVALID_APPROVAL_DECISION",
                "decision must be approve, reject, or allow_same_type",
            )
        payload = self._read_json(
            self.approvals_path, {"schema_version": 1, "approvals": []}
        )
        approval = next(
            (
                item
                for item in payload.get("approvals", [])
                if item.get("approval_id") == approval_id
            ),
            None,
        )
        if approval is None:
            raise DesktopControlError("APPROVAL_NOT_FOUND", approval_id, status=404)
        if approval.get("state") != "pending":
            raise DesktopControlError(
                "APPROVAL_ALREADY_RESOLVED", approval_id, status=409
            )
        approval.update(
            {
                "state": "approved" if normalized in {"approve", "allow_same_type"} else "rejected",
                "decision": normalized,
                "decided_by": decided_by,
                "decided_at": _utc_now(),
                "approval_scope": "current_task_same_type" if normalized == "allow_same_type" else "current_operation",
            }
        )
        result: dict[str, Any] = {}
        if normalized in {"approve", "allow_same_type"} and approval.get("kind") == "terminal_command":
            result = self._execute_terminal_approval(approval)
        elif approval.get("kind") == "terminal_command":
            terminal_payload, session = self._terminal_session(
                str(approval.get("terminal_id") or "")
            )
            command = next(
                (
                    item
                    for item in session["commands"]
                    if item.get("approval_id") == approval_id
                ),
                None,
            )
            if command is not None:
                command.update({"status": "rejected", "ended_at": _utc_now()})
            session["updated_at"] = _utc_now()
            self._save_terminal_payload(terminal_payload)
            result = {"session": session}
        elif approval.get("kind") == "workspace_change":
            result = self._resolve_workspace_change_approval(
                approval, approved=normalized in {"approve", "allow_same_type"}
            )
        _atomic_json(self.approvals_path, payload)
        receipt = self._receipt(
            "approval.resolved",
            approval_id,
            {"approval": approval, "result": result},
        )
        return {"approval": approval, "result": result, "receipt": receipt}

    def task_files(self, task_id: str, *, summary: bool = False) -> dict[str, Any]:
        if summary:
            return self.task_files_summary(task_id)
        task_id = _safe_id(task_id, "task_id")
        if not self.task_store.exists(task_id):
            raise DesktopControlError("TASK_NOT_FOUND", task_id, status=404)
        task = self.task_store.load(task_id)
        artifacts = []
        for artifact in self.artifact_store.list_artifacts(task_id):
            receipt = self.artifact_store.read_receipt(task_id, artifact.artifact_id)
            artifacts.append(
                {
                    "artifact_id": artifact.artifact_id,
                    "name": artifact.name,
                    "kind": artifact.kind,
                    "schema": artifact.schema,
                    "content": artifact.content,
                    "receipt": receipt,
                }
            )
        files = []
        report_path = str(task.metadata.get("report_path") or "")
        for raw_path, source in (
            (report_path, "report"),
            (str(task.metadata.get("diff_ref") or ""), "diff"),
        ):
            if not raw_path:
                continue
            path = Path(raw_path)
            if path.is_file():
                files.append(self._file_payload(path, source=source))
        raw_workspace_root = str(task.metadata.get("workspace_root") or "")
        workspace_root = Path(raw_workspace_root) if raw_workspace_root else None
        if workspace_root is not None and workspace_root.is_dir():
            known_paths = {str(Path(item["path"]).resolve()) for item in files}
            for item in self._workspace_changes(workspace_root):
                if item["path"] not in known_paths:
                    files.append(item)
        return {
            "task_id": task_id,
            "workspace_root": str(workspace_root.resolve())
            if workspace_root is not None and workspace_root.is_dir()
            else "",
            "files": files,
            "artifacts": artifacts,
        }

    def task_files_summary(self, task_id: str) -> dict[str, Any]:
        """Return file/artifact metadata without blocking on large content."""
        task_id = _safe_id(task_id, "task_id")
        if not self.task_store.exists(task_id):
            raise DesktopControlError("TASK_NOT_FOUND", task_id, status=404)
        task = self.task_store.load(task_id)
        # Artifact JSON is intentionally not opened here. The file name is a
        # stable selectable identity; the full artifact and receipt are loaded
        # only after the user selects an item.
        artifact_dir = self.root / task_id / "artifacts"
        artifacts = [
            {
                "artifact_id": path.stem,
                "name": path.stem,
                "kind": "artifact",
                "schema": "",
                "content": {},
                "content_loaded": False,
            }
            for path in sorted(artifact_dir.glob("*.json"))
        ] if artifact_dir.exists() else []
        files = []
        report_path = str(task.metadata.get("report_path") or "")
        diff_path = str(task.metadata.get("diff_ref") or "")
        for raw_path, source in ((report_path, "report"), (diff_path, "diff")):
            path = Path(raw_path) if raw_path else None
            if path is not None and path.is_file():
                files.append(self._file_metadata(path, source=source))
        raw_workspace_root = str(task.metadata.get("workspace_root") or "")
        workspace_root = Path(raw_workspace_root) if raw_workspace_root else None
        if workspace_root is not None and workspace_root.is_dir():
            known_paths = {str(Path(item["path"]).resolve()) for item in files}
            for item in self._workspace_changes(
                workspace_root, include_content=False, include_diff=False
            ):
                if item["path"] not in known_paths:
                    files.append(item)
        return {
            "task_id": task_id,
            "summary": True,
            "workspace_root": str(workspace_root.resolve())
            if workspace_root is not None and workspace_root.is_dir()
            else "",
            "files": files,
            "artifacts": artifacts,
            "artifact_count": len(artifacts),
        }

    def task_file_content(
        self,
        task_id: str,
        raw_path: str,
        *,
        offset: int = 0,
        limit: int = 200_000,
    ) -> dict[str, Any]:
        """Read one approved task file after the user selects it in the UI."""
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 200_000))
        task_id = _safe_id(task_id, "task_id")
        if not self.task_store.exists(task_id):
            raise DesktopControlError("TASK_NOT_FOUND", task_id, status=404)
        task = self.task_store.load(task_id)
        candidate = Path(raw_path).expanduser().resolve()
        allowed_exact = {
            Path(str(task.metadata.get("report_path") or "")).resolve(),
            Path(str(task.metadata.get("diff_ref") or "")).resolve(),
        }
        workspace_raw = str(task.metadata.get("workspace_root") or "")
        workspace_root = Path(workspace_raw).resolve() if workspace_raw else None
        allowed = candidate in {item for item in allowed_exact if str(item) != "."}
        if workspace_root is not None:
            try:
                candidate.relative_to(workspace_root)
                allowed = True
            except ValueError:
                pass
        if not allowed or not candidate.is_file():
            raise DesktopControlError("TASK_FILE_NOT_FOUND", raw_path, status=404)
        source = "diff" if candidate == Path(str(task.metadata.get("diff_ref") or "")).resolve() else "report"
        relative_path = ""
        git_status = ""
        if workspace_root is not None:
            try:
                relative_path = str(candidate.relative_to(workspace_root))
                source = "workspace_change"
                git_status = self._workspace_file_status(workspace_root, relative_path)
            except ValueError:
                pass
        payload = self._file_payload(candidate, source=source)
        full_content = str(payload.get("content") or "")
        total_length = len(full_content)
        payload["content"] = full_content[offset : offset + limit]
        payload["content_offset"] = offset
        payload["content_total_length"] = total_length
        payload["content_complete"] = offset + len(payload["content"]) >= total_length
        payload["content_loaded"] = True
        if relative_path:
            payload["relative_path"] = relative_path
            payload["git_status"] = git_status
            payload["diff"] = self._git_diff(workspace_root, relative_path)
        return {"task_id": task_id, "file": payload}

    def task_artifact_content(self, task_id: str, artifact_id: str) -> dict[str, Any]:
        task_id = _safe_id(task_id, "task_id")
        artifact_id = _safe_id(artifact_id, "artifact_id")
        if not self.task_store.exists(task_id):
            raise DesktopControlError("TASK_NOT_FOUND", task_id, status=404)
        artifact = self.artifact_store.read_artifact(task_id, artifact_id)
        receipt = self.artifact_store.read_receipt(task_id, artifact_id)
        return {
            "task_id": task_id,
            "artifact": {
                "artifact_id": artifact.artifact_id,
                "name": artifact.name,
                "kind": artifact.kind,
                "schema": artifact.schema,
                "content": artifact.content,
                "content_loaded": True,
                "receipt": receipt,
            },
        }

    def _resolve_task_approval(
        self,
        task: Any,
        *,
        approved: bool,
        decision: str = "approve",
        body: dict[str, Any],
    ) -> dict[str, Any]:
        task_id = task.task_id
        approvals_payload = self._read_json(
            self.approvals_path, {"schema_version": 1, "approvals": []}
        )
        pending_workspace_approval = next(
            (
                item
                for item in approvals_payload.get("approvals", [])
                if item.get("task_id") == task_id
                and item.get("kind") == "workspace_change"
                and item.get("state") == "pending"
            ),
            None,
        )
        if pending_workspace_approval is not None:
            return self._resolve_approval_unlocked(
                str(pending_workspace_approval["approval_id"]),
                decision=decision if decision in {"approve", "reject", "allow_same_type"} else ("approve" if approved else "reject"),
                decided_by=str(body.get("decided_by") or "desktop-user"),
            )
        approval_state = "APPROVED" if approved else "REJECTED"
        artifact = Artifact(
            task_id=task_id,
            artifact_id=f"desktop-approval-{uuid.uuid4().hex[:12]}",
            stage_id="desktop_approval",
            name="desktop approval decision",
            kind="approval_decision",
            schema="approval_decision",
            content={
                "status": approval_state,
                "decision": "ALLOW_SAME_TYPE" if decision == "allow_same_type" else approval_state,
                "approval_scope": "current_task_same_type" if decision == "allow_same_type" else "current_operation",
                "approval_id": str(body.get("approval_id") or ""),
                "decided_by": str(body.get("decided_by") or "desktop-user"),
                "reason": str(body.get("reason") or ""),
                "decided_at": _utc_now(),
                "auto_execute_after_approval": False,
            },
        )
        self.artifact_store.write_artifact(artifact)
        if approved:
            queue_record = next(
                (
                    record
                    for record in self.queue.list_records()
                    if record.task_id == task_id
                ),
                None,
            )
            if queue_record and queue_record.status == QUEUE_STATUS_WAITING:
                self.queue.resume_waiting(
                    task_id,
                    stage=task.current_stage,
                    metadata={"approval_artifact_id": artifact.artifact_id},
                )
                task.status = TaskStatus.PENDING
        else:
            task.status = TaskStatus.FAILED
            task.metadata["desktop_lifecycle_state"] = "rejected"
            queue_record = next(
                (
                    record
                    for record in self.queue.list_records()
                    if record.task_id == task_id
                ),
                None,
            )
            if queue_record is not None:
                self.queue.mark(
                    task_id,
                    QUEUE_STATUS_FAILED,
                    error="rejected by desktop user",
                )
        task.metadata["updated_at"] = _utc_now()
        self.task_store.save(task)
        self._event(
            task_id,
            "approval.resolved",
            f"approval {approval_state.lower()} by desktop user",
            {"artifact_id": artifact.artifact_id, "decision": approval_state},
        )
        receipt = self._receipt(
            "task.approval_resolved",
            task_id,
            {"artifact_id": artifact.artifact_id, "decision": approval_state},
        )
        return {
            "task": task.to_dict(),
            "approval_artifact": artifact.to_dict(),
            "receipt": receipt,
        }

    def _resolve_workspace_change_approval(
        self, approval: dict[str, Any], *, approved: bool
    ) -> dict[str, Any]:
        task_id = _safe_id(str(approval.get("task_id") or ""), "task_id")
        if not self.task_store.exists(task_id):
            raise DesktopControlError("TASK_NOT_FOUND", task_id, status=404)
        task = self.task_store.load(task_id)
        task_mode = str(task.metadata.get("task_mode") or "readonly").strip().lower()
        if approved and task_mode != "modify":
            raise DesktopControlError(
                "READONLY_WORKSPACE_WRITE_BLOCKED",
                f"{task_mode} task cannot write workspace files",
                status=409,
            )
        proposal_id = str(
            approval.get("proposal_artifact_id")
            or task.metadata.get("workspace_change_proposal_artifact_id")
            or ""
        )
        if not proposal_id:
            raise DesktopControlError(
                "WORKSPACE_CHANGE_PROPOSAL_MISSING",
                "workspace change approval has no proposal",
                status=409,
            )
        proposal = self.artifact_store.read_artifact(task_id, proposal_id)
        if proposal.schema != "workspace_change_proposal":
            raise DesktopControlError(
                "WORKSPACE_CHANGE_PROPOSAL_INVALID", proposal.schema, status=409
            )
        conversation_id = str(task.metadata.get("conversation_id") or "")
        if not approved:
            task.status = TaskStatus.FAILED
            task.current_stage = "desktop_workspace_change_rejected"
            task.metadata.update(
                {
                    "desktop_lifecycle_state": "rejected",
                    "workspace_write_performed": False,
                    "approval_required": False,
                    "updated_at": _utc_now(),
                }
            )
            self.task_store.save(task)
            queue_record = next(
                (
                    record
                    for record in self.queue.list_records()
                    if record.task_id == task_id
                ),
                None,
            )
            if queue_record is not None:
                self.queue.mark(
                    task_id,
                    QUEUE_STATUS_FAILED,
                    error="workspace change rejected by desktop user",
                )
            self._event(
                task_id,
                "workspace_change.rejected",
                "workspace change proposal rejected; no files written",
                {"proposal_artifact_id": proposal_id},
            )
            return {
                "task": task.to_dict(),
                "workspace_write_performed": False,
                "changed_files": [],
            }

        workspace_root = Path(
            str(
                proposal.content.get("workspace_root")
                or task.metadata.get("workspace_root")
                or ""
            )
        ).resolve()
        if not workspace_root.is_dir():
            raise DesktopControlError(
                "WORKSPACE_ROOT_INVALID", str(workspace_root), status=409
            )
        changed_files: list[dict[str, Any]] = []
        combined_diff: list[str] = []
        for change in list(proposal.content.get("changes") or []):
            relative = Path(str(change.get("path") or ""))
            if (
                not str(relative)
                or relative.is_absolute()
                or ".." in relative.parts
            ):
                raise DesktopControlError(
                    "WORKSPACE_CHANGE_PATH_INVALID", str(relative), status=409
                )
            target = (workspace_root / relative).resolve()
            try:
                target.relative_to(workspace_root)
            except ValueError as exc:
                raise DesktopControlError(
                    "WORKSPACE_CHANGE_OUTSIDE_ROOT", str(relative), status=409
                ) from exc
            if target.is_symlink():
                raise DesktopControlError(
                    "WORKSPACE_CHANGE_SYMLINK_BLOCKED", str(relative), status=409
                )
            before = ""
            if target.exists():
                if not target.is_file() or target.stat().st_size > 1024 * 1024:
                    raise DesktopControlError(
                        "WORKSPACE_CHANGE_TARGET_INVALID",
                        str(relative),
                        status=409,
                    )
                before = target.read_text(encoding="utf-8")
            content = str(change.get("content") or "")
            expected_sha = str(change.get("content_sha256") or "")
            actual_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if expected_sha and expected_sha != actual_sha:
                raise DesktopControlError(
                    "WORKSPACE_CHANGE_CONTENT_MISMATCH",
                    str(relative),
                    status=409,
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(target, content)
            before_sha = hashlib.sha256(before.encode("utf-8")).hexdigest()
            diff = "".join(
                difflib.unified_diff(
                    before.splitlines(keepends=True),
                    content.splitlines(keepends=True),
                    fromfile=f"a/{relative.as_posix()}",
                    tofile=f"b/{relative.as_posix()}",
                )
            )
            combined_diff.append(diff)
            changed_files.append(
                {
                    "path": relative.as_posix(),
                    "absolute_path": str(target),
                    "before_sha256": before_sha,
                    "after_sha256": actual_sha,
                    "changed": before_sha != actual_sha,
                }
            )
        diff_path = self.root / task_id / "workspace-change.diff"
        _atomic_write_text(diff_path, "\n".join(combined_diff))
        receipt_artifact = Artifact(
            task_id=task_id,
            artifact_id=f"desktop-workspace-write-{uuid.uuid4().hex[:12]}",
            stage_id="desktop_workspace_write",
            name="workspace change receipt",
            kind="workspace_write_receipt",
            schema="workspace_write_receipt",
            content={
                "status": "APPLIED",
                "proposal_artifact_id": proposal_id,
                "approval_id": str(approval.get("approval_id") or ""),
                "workspace_root": str(workspace_root),
                "workspace_write_performed": True,
                "changed_files": changed_files,
                "diff_ref": str(diff_path),
                "applied_at": _utc_now(),
            },
        )
        self.artifact_store.write_artifact(receipt_artifact)
        resume_stage = "desktop_conversation_agent"
        task.metadata.update(
            {
                "desktop_lifecycle_state": "queued",
                "workspace_approval_continuation": "queued",
                "workspace_write_performed": True,
                "approval_required": False,
                "workspace_change_approval_id": str(approval.get("approval_id") or ""),
                "workspace_change_proposal_artifact_id": proposal_id,
                "workspace_write_receipt_artifact_id": receipt_artifact.artifact_id,
                "workspace_change_approval_consumed": True,
                "workspace_write_consumed": True,
                "queue_status": QUEUE_STATUS_QUEUED,
                "resume_stage": resume_stage,
                "changed_files": changed_files,
                "report_path": changed_files[0]["absolute_path"]
                if changed_files
                else "",
                "before_sha256": changed_files[0]["before_sha256"]
                if changed_files
                else "",
                "after_sha256": changed_files[0]["after_sha256"]
                if changed_files
                else "",
                "diff_ref": str(diff_path),
                "updated_at": _utc_now(),
            }
        )
        task.status = TaskStatus.PENDING
        task.current_stage = resume_stage
        self.task_store.save(task)
        queue_record = next(
            (
                record
                for record in self.queue.list_records()
                if record.task_id == task_id
            ),
            None,
        )
        if queue_record is not None and queue_record.status == QUEUE_STATUS_WAITING:
            self.queue.resume_waiting(
                task_id,
                stage=resume_stage,
                metadata={
                    "approval_id": str(approval.get("approval_id") or ""),
                    "proposal_artifact_id": proposal_id,
                    "workspace_write_receipt_artifact_id": receipt_artifact.artifact_id,
                    "resume_reason": "workspace_approval_consumed",
                },
            )
        existing_checkpoint = None
        checkpoint_store = FileCheckpointStore(self.root)
        if checkpoint_store.exists(task_id):
            existing_checkpoint = checkpoint_store.load(task_id)
        FileCheckpointStore(self.root).save(
            TaskCheckpoint(
                task_id=task_id,
                workflow_id="desktop-conversation-command-plane",
                current_stage=resume_stage,
                status=TaskStatus.PENDING,
                stage_run_count=len(task.stage_runs),
                last_stage_run_id=f"{task_id}-workspace-write",
                metadata={
                    **(existing_checkpoint.metadata if existing_checkpoint else {}),
                    "approval_id": str(approval.get("approval_id") or ""),
                    "proposal_artifact_id": proposal_id,
                    "workspace_write_receipt_artifact_id": receipt_artifact.artifact_id,
                    "resume_stage": resume_stage,
                    "workspace_change_approval_consumed": True,
                },
            )
        )
        self._event(
            task_id,
            "workspace_change.applied",
            "approved workspace change applied inside the bound workspace",
            {
                "proposal_artifact_id": proposal_id,
                "receipt_artifact_id": receipt_artifact.artifact_id,
                "changed_files": changed_files,
            },
        )
        if conversation_id:
            append_transcript_entry(
                self.root,
                conversation_id,
                task_id=task_id,
                role="assistant",
                message=(
                    "Approved workspace changes applied: "
                    + ", ".join(item["path"] for item in changed_files)
                ),
                event_type="workspace_change_applied",
                metadata={
                    "approval_id": str(approval.get("approval_id") or ""),
                    "receipt_artifact_id": receipt_artifact.artifact_id,
                },
            )
            ConversationCommandService(self.root)._save_conversation_session(
                conversation_id,
                task_id,
                read_transcript_entries(self.root, conversation_id),
                status="active",
            )
        return {
            "task": task.to_dict(),
            "workspace_write_performed": True,
            "changed_files": changed_files,
            "receipt_artifact": receipt_artifact.to_dict(),
        }

    def _workspace_status(self, root: Path) -> dict[str, Any]:
        try:
            result = subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain=v1", "--branch"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {
                "git_repository": False,
                "branch": "",
                "dirty": False,
                "changed_file_count": 0,
                "status_error": "git status unavailable",
            }
        lines = result.stdout.splitlines()
        branch = lines[0].removeprefix("## ").split("...")[0] if lines else ""
        changed = [line for line in lines[1:] if line.strip()]
        return {
            "git_repository": result.returncode == 0,
            "branch": branch,
            "dirty": bool(changed),
            "changed_file_count": len(changed),
            "status_error": result.stderr.strip() if result.returncode else "",
        }

    def _write_control_signal(self, task_id: str, action: str) -> None:
        path = self.control_root / f"{task_id}.json"
        _atomic_json(
            path,
            {
                "schema_version": 1,
                "task_id": task_id,
                "action": action,
                "requested_at": _utc_now(),
                "source": "desktop_ui",
            },
        )

    def _clear_control_signal(self, task_id: str) -> None:
        path = self.control_root / f"{task_id}.json"
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def _terminate_registered_workers(self, task_id: str) -> list[int]:
        registry = WorkerProcessRegistry(self.root)
        try:
            payload = registry.read_payload()
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            raise DesktopControlError(
                "WORKER_REGISTRY_REPAIR_REQUIRED",
                f"cannot validate worker registry: {exc}",
                status=409,
            ) from exc
        terminated: list[int] = []
        for record in payload.get("records", []):
            if (
                str(record.get("task_id") or "") != task_id
                or str(record.get("status") or record.get("lifecycle_state") or "")
                not in {"running", "started"}
            ):
                continue
            pid = int(record.get("pid") or 0)
            argv = [str(item) for item in (record.get("argv") or [])]
            process_role = str(record.get("process_role") or "")
            is_codex_worker = process_role == "codex_worker" or (
                "--internal-codex-worker" in argv
                or (
                    "-m" in argv
                    and "agent_workflow_sdk.desktop.codex_worker" in argv
                )
            )
            if pid <= 0 or pid == os.getpid() or not is_codex_worker:
                continue
            if os.name == "nt":
                result = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                if result.returncode == 0:
                    terminated.append(pid)
                    registry.mark_terminal(
                        str(record.get("attempt_id") or ""),
                        lifecycle_state="terminated",
                        exit_code=result.returncode,
                        exit_reason=f"desktop control for {task_id}",
                    )
            else:
                try:
                    os.kill(pid, 15)
                    terminated.append(pid)
                    registry.mark_terminal(
                        str(record.get("attempt_id") or ""),
                        lifecycle_state="terminated",
                        exit_code=None,
                        exit_reason=f"desktop control for {task_id}",
                    )
                except ProcessLookupError:
                    pass
        return terminated

    def _event(
        self, task_id: str, event_type: str, message: str, metadata: dict[str, Any]
    ) -> None:
        self.event_store.append(
            RunEvent(
                task_id=task_id,
                stage_id="desktop_control",
                stage_run_id="",
                event_type=event_type,
                message=message,
                lifecycle_source="desktop_control_service",
                metadata=metadata,
            )
        )

    def _receipt(
        self, action: str, subject_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        receipt = {
            "schema_version": 1,
            "receipt_id": f"receipt-{uuid.uuid4().hex}",
            "action": action,
            "subject_id": subject_id,
            "created_at": _utc_now(),
            "payload": payload,
        }
        receipt["receipt_sha256"] = __import__("hashlib").sha256(
            json.dumps(
                receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        self.receipts_path.parent.mkdir(parents=True, exist_ok=True)
        with _FileLock(self.receipts_path.with_suffix(".lock")):
            with self.receipts_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
        return receipt

    @staticmethod
    def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.exists():
            return json.loads(json.dumps(default))
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DesktopControlError(
                "DESKTOP_STORE_REPAIR_REQUIRED",
                f"cannot read {path}: {exc}",
                status=500,
            ) from exc
        if not isinstance(payload, dict):
            raise DesktopControlError(
                "DESKTOP_STORE_REPAIR_REQUIRED",
                f"{path} must contain a JSON object",
                status=500,
            )
        return payload

    def _save_terminal_payload(self, payload: dict[str, Any]) -> None:
        with _FileLock(self.terminals_path.with_suffix(".lock")):
            _atomic_json(self.terminals_path, payload)

    def _terminal_session(
        self, terminal_id: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        payload = self._read_json(
            self.terminals_path, {"schema_version": 1, "sessions": []}
        )
        session = next(
            (
                item
                for item in payload.get("sessions", [])
                if item.get("terminal_id") == terminal_id
            ),
            None,
        )
        if session is None:
            raise DesktopControlError("TERMINAL_NOT_FOUND", terminal_id, status=404)
        return payload, session

    def _execute_terminal_approval(
        self, approval: dict[str, Any]
    ) -> dict[str, Any]:
        terminal_id = str(approval.get("terminal_id") or "")
        payload, session = self._terminal_session(terminal_id)
        command = next(
            (
                item
                for item in session["commands"]
                if item.get("approval_id") == approval.get("approval_id")
            ),
            None,
        )
        if command is None:
            raise DesktopControlError(
                "TERMINAL_COMMAND_NOT_FOUND",
                str(approval.get("approval_id") or ""),
                status=404,
            )
        argv = shlex.split(str(approval.get("command") or ""), posix=os.name != "nt")
        if not argv:
            raise DesktopControlError("EMPTY_COMMAND", "command is required")
        started = time.monotonic()
        streaming = bool(approval.get("stream", False))
        command.update(
            {
                "status": "running",
                "started_at": _utc_now(),
                "argv": argv,
                "streaming": streaming,
                "stdout": "" if streaming else command.get("stdout", ""),
                "stderr": "" if streaming else command.get("stderr", ""),
                "stdout_bytes": 0 if streaming else command.get("stdout_bytes", 0),
                "stderr_bytes": 0 if streaming else command.get("stderr_bytes", 0),
                "output_loss_count": 0,
                "output_order_error_count": 0,
                "terminal_buffer_is_bounded": True,
            }
        )
        self._save_terminal_payload(payload)
        if streaming:
            worker = threading.Thread(
                target=self._run_streaming_terminal_command,
                args=(
                    terminal_id,
                    str(command.get("command_id") or ""),
                    argv,
                    str(session.get("cwd") or ""),
                    started,
                ),
                name=f"terminal-stream-{command.get('command_id', 'unknown')}",
                daemon=True,
            )
            worker.start()
            return {"session": session, "command": command}
        try:
            result = subprocess.run(
                argv,
                cwd=session["cwd"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
                shell=False,
            )
            command.update(
                {
                    "status": "completed" if result.returncode == 0 else "failed",
                    "exit_code": result.returncode,
                    "stdout": result.stdout[-20000:],
                    "stderr": result.stderr[-20000:],
                    "stdout_bytes": len(result.stdout.encode("utf-8")),
                    "stderr_bytes": len(result.stderr.encode("utf-8")),
                    "output_loss_count": 0,
                    "output_order_error_count": 0,
                    "terminal_buffer_is_bounded": True,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
                    "ended_at": _utc_now(),
                }
            )
        except subprocess.TimeoutExpired as exc:
            command.update(
                {
                    "status": "timeout",
                    "exit_code": None,
                    "stdout": str(exc.stdout or "")[-20000:],
                    "stderr": str(exc.stderr or "")[-20000:],
                    "stdout_bytes": len(str(exc.stdout or "").encode("utf-8")),
                    "stderr_bytes": len(str(exc.stderr or "").encode("utf-8")),
                    "output_loss_count": 0,
                    "output_order_error_count": 0,
                    "terminal_buffer_is_bounded": True,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
                    "ended_at": _utc_now(),
                }
            )
        session["status"] = "ready"
        session["updated_at"] = _utc_now()
        self._save_terminal_payload(payload)
        return {"session": session, "command": command}

    def _run_streaming_terminal_command(
        self,
        terminal_id: str,
        command_id: str,
        argv: list[str],
        cwd: str,
        started: float,
    ) -> None:
        """Run a UI terminal command without making approval resolution wait for output."""
        state: dict[str, Any] = {
            "stdout_tail": bytearray(),
            "stderr_tail": bytearray(),
            "stdout_bytes": 0,
            "stderr_bytes": 0,
        }
        state_lock = threading.Lock()
        readers: list[threading.Thread] = []
        process: subprocess.Popen[bytes] | None = None

        def read_stream(name: str, stream: Any) -> None:
            try:
                while True:
                    chunk = stream.read(64 * 1024)
                    if not chunk:
                        return
                    with state_lock:
                        tail = state[f"{name}_tail"]
                        tail.extend(chunk)
                        del tail[:-TERMINAL_PREVIEW_LIMIT]
                        state[f"{name}_bytes"] += len(chunk)
            finally:
                stream.close()

        def snapshot(status: str, *, exit_code: int | None = None) -> None:
            with state_lock:
                stdout = bytes(state["stdout_tail"]).decode("utf-8", errors="replace")
                stderr = bytes(state["stderr_tail"]).decode("utf-8", errors="replace")
                values = {
                    "status": status,
                    "stdout": stdout,
                    "stderr": stderr,
                    "stdout_bytes": state["stdout_bytes"],
                    "stderr_bytes": state["stderr_bytes"],
                    "output_loss_count": 0,
                    "output_order_error_count": 0,
                    "duplicated_output_chunk_count": 0,
                    "terminal_buffer_is_bounded": True,
                }
            if exit_code is not None or status in {"completed", "failed", "timeout"}:
                values["exit_code"] = exit_code
                values["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
                values["ended_at"] = _utc_now()
            try:
                with _FileLock(self.terminals_path.with_suffix(".lock")):
                    payload = self._read_json(
                        self.terminals_path, {"schema_version": 1, "sessions": []}
                    )
                    session = next(
                        (
                            item
                            for item in payload.get("sessions", [])
                            if item.get("terminal_id") == terminal_id
                        ),
                        None,
                    )
                    if session is None:
                        return
                    command = next(
                        (
                            item
                            for item in session.get("commands", [])
                            if item.get("command_id") == command_id
                        ),
                        None,
                    )
                    if command is None:
                        return
                    command.update(values)
                    session["status"] = "ready" if status != "running" else "running"
                    session["updated_at"] = _utc_now()
                    _atomic_json(self.terminals_path, payload)
            except (OSError, DesktopControlError):
                # A later poll can recover the final state; never keep the worker alive
                # solely because a transient snapshot write failed.
                return

        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                shell=False,
                creationflags=creationflags,
            )
            assert process.stdout is not None
            assert process.stderr is not None
            readers = [
                threading.Thread(
                    target=read_stream,
                    args=("stdout", process.stdout),
                    name=f"terminal-stream-{command_id}-stdout",
                    daemon=True,
                ),
                threading.Thread(
                    target=read_stream,
                    args=("stderr", process.stderr),
                    name=f"terminal-stream-{command_id}-stderr",
                    daemon=True,
                ),
            ]
            for reader in readers:
                reader.start()
            snapshot("running")
            last_publish = time.monotonic()
            while True:
                if time.monotonic() - last_publish >= 0.05:
                    snapshot("running")
                    last_publish = time.monotonic()
                if process.poll() is not None and not any(reader.is_alive() for reader in readers):
                    break
                if time.monotonic() - started >= 120:
                    process.kill()
                    process.wait(timeout=5)
                    for reader in readers:
                        reader.join(timeout=2)
                    snapshot("timeout", exit_code=None)
                    return
                time.sleep(0.02)
            return_code = process.wait(timeout=5)
            for reader in readers:
                reader.join(timeout=2)
            snapshot("completed" if return_code == 0 else "failed", exit_code=return_code)
        except Exception:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            snapshot("failed", exit_code=None)

    @staticmethod
    def _file_payload(path: Path, *, source: str) -> dict[str, Any]:
        try:
            text = path.read_text(encoding="utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            text = ""
            encoding = "binary"
        return {
            "name": path.name,
            "path": str(path.resolve()),
            "source": source,
            "size": path.stat().st_size,
            "encoding": encoding,
            "content": text[:2_000_000],
            "truncated": len(text) > 2_000_000,
        }

    @staticmethod
    def _file_metadata(path: Path, *, source: str) -> dict[str, Any]:
        return {
            "name": path.name,
            "path": str(path.resolve()),
            "source": source,
            "size": path.stat().st_size,
            "encoding": "utf-8",
            "content": "",
            "content_loaded": False,
            "truncated": path.stat().st_size > 2_000_000,
        }

    @staticmethod
    def _workspace_file_status(workspace_root: Path, relative_path: str) -> str:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(workspace_root),
                    "status",
                    "--porcelain=v1",
                    "--",
                    relative_path,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return result.stdout[:2] if result.returncode == 0 else ""

    def _workspace_changes(
        self,
        workspace_root: Path,
        *,
        include_content: bool = True,
        include_diff: bool = True,
    ) -> list[dict[str, Any]]:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(workspace_root),
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                ],
                capture_output=True,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if result.returncode != 0:
            return []
        records = []
        entries = result.stdout.decode("utf-8", errors="replace").split("\0")
        index = 0
        while index < len(entries) and len(records) < 500:
            entry = entries[index]
            index += 1
            if len(entry) < 4:
                continue
            state = entry[:2]
            relative = entry[3:]
            if state[0] in {"R", "C"} and index < len(entries):
                relative = entries[index]
                index += 1
            path = (workspace_root / relative).resolve()
            try:
                path.relative_to(workspace_root.resolve())
            except ValueError:
                continue
            if not path.is_file():
                continue
            payload = (
                self._file_payload(path, source="workspace_change")
                if include_content
                else self._file_metadata(path, source="workspace_change")
            )
            payload["git_status"] = state
            payload["relative_path"] = relative
            if include_diff:
                payload["diff"] = self._git_diff(workspace_root, relative)
            records.append(payload)
        return records

    @staticmethod
    def _git_diff(workspace_root: Path, relative_path: str) -> str:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(workspace_root),
                    "diff",
                    "--no-ext-diff",
                    "--unified=3",
                    "--",
                    relative_path,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return result.stdout[:200000] if result.returncode == 0 else ""
