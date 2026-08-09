from __future__ import annotations

import hashlib
import base64
import json
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent_workflow_sdk.core.enums import StageResultStatus, TaskStatus
from agent_workflow_sdk.core.models import Artifact, ContextPackage, RunEvent, StageResult, TaskCheckpoint, TaskSession
from agent_workflow_sdk.desktop.agent_loop import AgentLoopOrchestrator
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.task_store import FileTaskStore
from agent_workflow_sdk.memory.artifact_store import _FileLock, _atomic_write_text
from agent_workflow_sdk.project_resolver import FileProjectRegistry
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.codex_python_executor import CodexPythonSdkExecutor
from agent_workflow_sdk.scheduler import FilePersistentTaskQueue, WorkerProcessRegistry


class ConversationBackendUnavailable(RuntimeError):
    pass


def _normalize_task_context(value: dict | None) -> dict:
    raw = value if isinstance(value, dict) else {}
    mode = str(raw.get('mode') or 'readonly').strip().lower()
    if mode not in {'readonly', 'modify', 'review'}:
        mode = 'readonly'
    project_id = str(raw.get('project_id') or '').strip()
    return {'mode': mode, 'project_id': project_id}


class ConversationExecutionBackend(Protocol):
    name: str

    def execute(self, *, prompt: str, task_id: str, metadata: dict) -> dict:
        ...


def safe_conversation_id(value: str) -> str:
    cleaned = "".join(char if char.isalnum() or char in {"-", "_", "."} else "-" for char in str(value or "").strip())
    cleaned = cleaned.strip("-._")
    return cleaned or f"desktop-conv-{uuid.uuid4().hex[:12]}"


def conversation_dir(root: Path, conversation_id: str) -> Path:
    return root / "chat_sessions" / "conversations" / safe_conversation_id(conversation_id)


def conversation_transcript_path(root: Path, conversation_id: str) -> Path:
    return conversation_dir(root, conversation_id) / "transcript.jsonl"


def conversation_session_path(root: Path, conversation_id: str) -> Path:
    return root / "chat_sessions" / f"{safe_conversation_id(conversation_id)}.json"


def conversation_registry_path(root: Path) -> Path:
    return root / "chat_sessions" / "conversation_registry.json"


def conversation_lock_path(root: Path, conversation_id: str) -> Path:
    return conversation_dir(root, conversation_id) / "conversation.lock"


def read_transcript_entries(root: Path, conversation_id: str) -> list[dict]:
    path = conversation_transcript_path(root, conversation_id)
    if not path.exists():
        return []
    entries: list[dict] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if raw_line.strip():
            entries.append(json.loads(raw_line))
    return entries


def read_transcript_page(
    root: Path,
    conversation_id: str,
    *,
    limit: int,
    total_count: int,
    before_sequence: int | None = None,
    after_sequence: int | None = None,
) -> tuple[list[dict], dict]:
    if limit <= 0:
        raise ValueError("transcript page limit must be positive")
    path = conversation_transcript_path(root, conversation_id)
    total = max(0, total_count)
    if not path.exists() or total == 0:
        return [], {
            "total": total,
            "limit": limit,
            "first_sequence": 0,
            "last_sequence": 0,
            "has_more_before": False,
            "before_cursor": None,
        }

    if before_sequence is not None and after_sequence is not None:
        raise ValueError("before_sequence and after_sequence are mutually exclusive")
    if after_sequence is not None:
        start_sequence = min(total + 1, after_sequence + 1)
        end_sequence = min(total, start_sequence + limit - 1)
    else:
        end_sequence = total if before_sequence is None else min(total, before_sequence - 1)
        start_sequence = max(1, end_sequence - limit + 1)
    tail_count = total - start_sequence + 1
    with path.open("rb") as handle:
        position = handle.seek(0, os.SEEK_END)
        buffer = b""
        lines: list[bytes] = []
        while position > 0 and len(lines) <= tail_count:
            chunk_size = min(64 * 1024, position)
            position -= chunk_size
            handle.seek(position)
            buffer = handle.read(chunk_size) + buffer
            lines = [line for line in buffer.splitlines() if line.strip()]
    selected_lines = lines[-tail_count:][:limit]
    entries = [json.loads(line.decode("utf-8")) for line in selected_lines]
    first_sequence = int(entries[0].get("sequence") or start_sequence) if entries else 0
    last_sequence = int(entries[-1].get("sequence") or end_sequence) if entries else 0
    return entries, {
        "total": total,
        "limit": limit,
        "first_sequence": first_sequence,
        "last_sequence": last_sequence,
            "has_more_before": first_sequence > 1,
            "before_cursor": first_sequence if first_sequence > 1 else None,
            "has_more_after": last_sequence < total,
            "after_cursor": last_sequence if last_sequence < total else None,
        }


def load_conversation_registry(root: Path) -> dict:
    path = conversation_registry_path(root)
    if not path.exists():
        return {"schema_version": "1.0", "conversations": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": "1.0", "conversations": []}
    if data.get("schema_version") != "1.0":
        return {"schema_version": "1.0", "conversations": []}
    if not isinstance(data.get("conversations"), list):
        data["conversations"] = []
    return data


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _entry_hash(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def append_transcript_entry(root: Path, conversation_id: str, *, task_id: str, role: str, message: str, event_type: str, metadata: dict | None = None) -> dict:
    path = conversation_transcript_path(root, conversation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _FileLock(conversation_lock_path(root, conversation_id), timeout_seconds=10):
        entries = read_transcript_entries(root, conversation_id)
        previous_hash = str(entries[-1].get("entry_hash") or "") if entries else ""
        sequence = len(entries) + 1
        entry = {
            "conversation_id": conversation_id,
            "created_at": _utc_now(),
            "event_type": event_type,
            "message": message,
            "metadata": dict(metadata or {}),
            "previous_entry_hash": previous_hash,
            "project_id": "common-park",
            "role": role,
            "sequence": sequence,
            "session_id": conversation_id,
            "task_id": task_id,
            "turn_id": f"{conversation_id}-{sequence:06d}",
        }
        entry["idempotency_key"] = hashlib.sha256(
            json.dumps({key: entry[key] for key in ("conversation_id", "role", "event_type", "message", "sequence")}, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        entry["entry_hash"] = _entry_hash(entry)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return entry


def conversation_summary_from_entries(entries: list[dict]) -> str:
    for entry in entries:
        if entry.get("role") == "user" and str(entry.get("message") or "").strip():
            return str(entry["message"]).strip()[:160]
    return "Desktop conversation"


def _is_internal_conversation_title(title: str, conversation_id: str = "") -> bool:
    value = str(title or "").strip()
    identifier = str(conversation_id or "").strip()
    if not value:
        return True
    if identifier and value == identifier:
        return True
    return bool(re.fullmatch(r"(?:conversation|desktop-conv)[-_][A-Za-z0-9-]+", value))


def conversation_title_from_entries(entries: list[dict], conversation_id: str = "") -> str:
    summary = conversation_summary_from_entries(entries)
    if _is_internal_conversation_title(summary, conversation_id):
        return "Desktop conversation"
    return summary


def _configured_conversation_backend(root: Path) -> "CodexConversationExecutionBackend":
    path = root / "_desktop" / "config" / "settings.json"
    settings: dict[str, object] = {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        settings = dict(payload.get("settings") or {})
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        settings = {}
    return CodexConversationExecutionBackend(
        model=str(settings.get("model") or "gpt-5.3-codex-spark"),
        reasoning_effort=str(settings.get("reasoning_effort") or "low"),
    )


@dataclass(slots=True)
class CodexConversationExecutionBackend:
    name: str = "codex"
    model: str = "gpt-5.3-codex-spark"
    reasoning_effort: str = "low"
    timeout_seconds: int = 600

    @staticmethod
    def _parse_response_envelope(raw_text: str) -> tuple[str, list[dict]]:
        text = str(raw_text or "").strip()
        candidate = text
        fenced = re.fullmatch(
            r"```(?:json)?\s*(\{.*\})\s*```",
            text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if fenced:
            candidate = fenced.group(1)
        try:
            payload = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            return text, []
        if not isinstance(payload, dict):
            return text, []
        assistant_message = str(
            payload.get("assistant_message") or payload.get("message") or ""
        ).strip()
        raw_changes = payload.get("workspace_changes")
        changes = [
            {
                "path": str(item.get("path") or ""),
                "content": str(item.get("content") or ""),
                "operation": str(item.get("operation") or "create_or_update"),
            }
            for item in (raw_changes if isinstance(raw_changes, list) else [])
            if isinstance(item, dict)
        ]
        return assistant_message or text, changes

    @staticmethod
    def _terminate_worker(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                check=False,
            )
        else:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def execute(self, *, prompt: str, task_id: str, metadata: dict) -> dict:
        task_mode = str(metadata.get("task_mode") or "readonly").strip().lower()
        modify_mode = task_mode == "modify"
        agent_role = str(metadata.get("agent_role") or "actor").strip().lower()
        loop_phase = str(metadata.get("loop_phase") or "desktop_conversation_agent").strip()
        sandbox = "workspace_write" if modify_mode else "read_only"
        diagnostics = {
            "backend_selected": "codex",
            "backend_used": "codex",
            "sdk_call_attempted": True,
            "sdk_call_succeeded": False,
            "fallback_used": False,
            "fake_backend_used": False,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "workflow_stage_run_id": str(metadata.get("workflow_stage_run_id") or ""),
            "model_invocation_id": str(metadata.get("model_invocation_id") or ""),
        }
        context = ContextPackage(
            task_id=task_id,
            stage_id=f"agent_loop_{loop_phase}" if loop_phase else "desktop_conversation_agent",
            role=agent_role,
            runner="codex_sdk",
            sandbox=sandbox,
            expected_outputs=(
                ["assistant_message", "workspace_change_proposal"]
                if modify_mode
                else ["assistant_message"]
            ),
            requires_approval=modify_mode,
            role_allowed_actions=(
                ["inspect_context", "read_artifacts", "write_declared_outputs"]
                if modify_mode
                else []
            ),
            model=self.model,
            metadata={"conversation_id": metadata.get("conversation_id", ""), "model_invocation_id": diagnostics["model_invocation_id"]},
        )
        run_root = Path(str(metadata.get("run_root") or Path.cwd())).resolve()
        workspace_root = Path(
            str(metadata.get("workspace_root") or Path.cwd())
        ).resolve()
        invocation_dir = run_root / task_id / "model-invocations" / diagnostics["model_invocation_id"]
        invocation_dir.mkdir(parents=True, exist_ok=True)
        request_path = invocation_dir / "worker-request.json"
        result_path = invocation_dir / "worker-result.json"
        timeline_path = invocation_dir / "execution-timeline.jsonl"
        stdout_path = invocation_dir / "worker.stdout.log"
        stderr_path = invocation_dir / "worker.stderr.log"
        config = {
            "web_search": "disabled",
            # The current Codex Spark runtime treats string-valued tool
            # switches as unspecified and still advertises image_generation.
            # Use the runtime feature flag so unsupported tools are omitted
            # from the request; keep the tool fields for diagnostics/compat.
            "features.image_generation": False,
            "tools.image_generation": False,
            "tools.image_generation.enabled": False,
        }
        mode_instructions = (
            "This is modify mode. Do not apply file changes directly. Return bounded "
            "UTF-8 create_or_update entries in workspace_changes with relative paths "
            "and complete content; the desktop approval gate and safe writer apply "
            "proposals only after explicit approval."
            if modify_mode
            else "workspace_changes must be [] for readonly or ordinary conversation."
        )
        request_payload = {
            "task_id": task_id,
            "prompt": prompt,
            "cwd": str(workspace_root),
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "config": config,
            "thread_config": dict(metadata.get("thread_config") or {}),
            "context": context.to_dict(),
            "base_instructions": (
                "You are answering through Agent Workflow Desktop's formal conversation command plane. "
                f"You are the {agent_role} role in the {loop_phase} phase. "
                "Use the provided conversation context, readable workspace context, and task policy. "
                "When the user asks you to inspect this project, perform a bounded read-only investigation "
                "of the configured cwd instead of guessing from the prompt. You may inspect workspace files "
                "and use bounded local inspection commands when needed. Do not use a browser, "
                "touch production, or call external systems. Return exactly one JSON object with "
                "assistant_message and workspace_changes. "
                + mode_instructions
            ),
        }
        _atomic_write_text(request_path, json.dumps(request_payload, ensure_ascii=False, indent=2, sort_keys=True))
        if getattr(sys, "frozen", False):
            argv = [
                sys.executable,
                "--internal-codex-worker",
                "--request",
                str(request_path),
                "--result",
                str(result_path),
                "--timeline",
                str(timeline_path),
            ]
        else:
            argv = [
                sys.executable,
                "-m",
                "agent_workflow_sdk.desktop.codex_worker",
                "--request",
                str(request_path),
                "--result",
                str(result_path),
                "--timeline",
                str(timeline_path),
            ]
        attempt_id = f"{diagnostics['model_invocation_id']}-codex-worker"
        worker_id = f"codex-worker-{os.getpid()}"
        started = time.monotonic()
        with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
            process = subprocess.Popen(
                argv,
                cwd=workspace_root,
                stdout=stdout,
                stderr=stderr,
                text=True,
            )
            registry = WorkerProcessRegistry(run_root)
            registry.register_running(
                task_id=task_id,
                worker_id=worker_id,
                worker_instance_id=worker_id,
                attempt_id=attempt_id,
                pid=process.pid,
                server_instance_id=str(metadata.get("server_instance_id") or f"desktop-{os.getpid()}"),
                lease_generation=int(metadata.get("lease_generation") or 0),
                queue_generation=int(metadata.get("queue_generation") or 0),
                argv=argv,
                executable=sys.executable,
                process_role="codex_worker",
            )
            deadline = started + int(os.environ.get("AGENT_WORKFLOW_CODEX_WORKER_TIMEOUT_SECONDS", self.timeout_seconds))
            try:
                while process.poll() is None:
                    if time.monotonic() >= deadline:
                        self._terminate_worker(process)
                        raise ConversationBackendUnavailable(
                            f"Codex SDK conversation backend unavailable: worker timed out after {round(time.monotonic() - started, 3)}s"
                        )
                    registry.heartbeat(attempt_id)
                    time.sleep(1)
            finally:
                exit_code = process.poll()
                registry.mark_terminal(
                    attempt_id,
                    lifecycle_state="completed" if exit_code == 0 else "crashed",
                    exit_code=exit_code,
                    exit_reason="completed" if exit_code == 0 else "worker_failed_or_timed_out",
                )
        if not result_path.exists():
            raise ConversationBackendUnavailable("Codex SDK conversation backend unavailable: worker produced no result")
        worker_result = json.loads(result_path.read_text(encoding="utf-8"))
        diagnostics.update(worker_result.get("diagnostics") or {})
        diagnostics.update(
            {
                "worker_pid": process.pid,
                "worker_argv": argv,
                "worker_executable": sys.executable,
                "worker_exit_code": process.returncode,
                "worker_stdout_ref": str(stdout_path),
                "worker_stderr_ref": str(stderr_path),
                "execution_timeline_ref": str(timeline_path),
                "worker_registry_ref": str(registry.registry_path),
            }
        )
        if not worker_result.get("ok"):
            raise ConversationBackendUnavailable(
                "Codex SDK conversation backend unavailable: " + str(worker_result.get("error") or "worker failed")
            )
        answer, workspace_changes = self._parse_response_envelope(
            str(worker_result.get("text") or "")
        )
        diagnostics.update(
            {
                "backend_selected": "codex",
                "backend_used": "codex",
                "sdk_call_attempted": True,
                "sdk_call_succeeded": True,
                "fallback_used": False,
                "fake_backend_used": False,
                "model": self.model,
                "reasoning_effort": self.reasoning_effort,
                "workflow_stage_run_id": str(metadata.get("workflow_stage_run_id") or ""),
                "model_invocation_id": str(metadata.get("model_invocation_id") or ""),
                "workspace_change_count": len(workspace_changes),
            }
        )
        return {
            "text": answer,
            "metadata": diagnostics,
            "workspace_changes": workspace_changes,
        }

    def _executor(self, extra_config: dict[str, object] | None = None) -> CodexPythonSdkExecutor:
        config: dict[str, object] = {
            "web_search": "disabled",
            "features.image_generation": False,
            "tools.image_generation": False,
            "tools.image_generation.enabled": False,
        }
        if extra_config:
            config.update(extra_config)
        return CodexPythonSdkExecutor(
            codex_process_cwd=Path.cwd(),
            codex_config_overrides=config,
            model=self.model,
            reasoning_effort=self.reasoning_effort,
            base_instructions=(
                "You are answering through Agent Workflow Desktop's formal conversation command plane. "
                "Use the provided conversation context, readable workspace context, and task policy. "
                "When the user asks you to inspect this project, perform a bounded read-only investigation "
                "of the configured cwd instead of guessing from the prompt. You may inspect workspace files "
                "and use read-only local inspection commands when needed. Do not modify files, use a browser, "
                "touch production, or call external systems. Return exactly one JSON object with "
                "assistant_message and workspace_changes. workspace_changes must be [] for readonly or ordinary "
                "conversation. For an explicit file-change request, propose bounded UTF-8 create_or_update "
                "entries using relative paths and complete content; the approval gate applies them later."
            ),
        )


@dataclass(slots=True)
class TestConversationExecutionBackend:
    name: str = "test"

    def execute(self, *, prompt: str, task_id: str, metadata: dict) -> dict:
        if os.environ.get("AGENT_WORKFLOW_DESKTOP_ENABLE_TEST_BACKEND") != "1":
            raise ConversationBackendUnavailable("Codex SDK conversation backend unavailable: test backend disabled")
        turn = int(metadata.get("turn_index") or 1)
        response = (
            "Formal test backend result for turn 1 from the service layer."
            if turn == 1
            else "Formal test backend result for turn 2 in the same conversation with parent task linkage."
        )
        return {
            "text": response,
            "metadata": {
                "backend_selected": "test",
                "backend_used": "test",
                "sdk_call_attempted": False,
                "sdk_call_succeeded": False,
                "fallback_used": False,
                "fake_backend_used": True,
                "workflow_stage_run_id": str(metadata.get("workflow_stage_run_id") or ""),
                "model_invocation_id": str(metadata.get("model_invocation_id") or ""),
                "model_input_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            },
        }


class ConversationCommandService:
    def __init__(self, root: Path, *, backend: ConversationExecutionBackend | None = None) -> None:
        self.root = Path(root)
        self.backend = backend or _configured_conversation_backend(self.root)
        self.task_store = FileTaskStore(self.root)
        self.event_store = FileEventStore(self.root)

    def create_conversation(
        self,
        *,
        conversation_id: str = "",
        message: str = "",
        idempotency_key: str = "",
        attachments: list[dict] | None = None,
        task_context: dict | None = None,
    ) -> dict:
        return self.append_user_message(
            conversation_id=safe_conversation_id(conversation_id),
            message=message,
            idempotency_key=idempotency_key,
            attachments=attachments,
            task_context=task_context,
        )

    def append_user_message(
        self,
        *,
        conversation_id: str,
        message: str,
        idempotency_key: str = "",
        attachments: list[dict] | None = None,
        task_context: dict | None = None,
    ) -> dict:
        conversation_id = safe_conversation_id(conversation_id)
        attachments = list(attachments or [])
        if attachments and not message.strip():
            message = "Please inspect the attached files."
        client_idempotency_key = str(idempotency_key or "").strip()
        if client_idempotency_key:
            existing = self._find_existing_idempotent_receipt(conversation_id, client_idempotency_key)
            if existing:
                return existing
        self._validate_attachments(attachments)
        if not message.strip():
            self._save_conversation_session(conversation_id, self._latest_task_id(conversation_id), read_transcript_entries(self.root, conversation_id), status="active")
            return self.read_detail(conversation_id)
        entries = read_transcript_entries(self.root, conversation_id)
        task_context = _normalize_task_context(task_context)
        task = self._create_or_resume_task_for_turn(conversation_id, message.strip(), entries, task_context=task_context)
        attachment_records = self._store_attachments(
            conversation_id,
            task.task_id,
            attachments,
        )
        task.metadata["attachments"] = attachment_records
        self.task_store.save(task)
        workflow_stage_run_id = f"{task.task_id}-stage-{uuid.uuid4().hex[:8]}"
        model_invocation_id = f"{task.task_id}-model-{uuid.uuid4().hex[:8]}"
        self._append_event(task.task_id, "task.created" if not task.metadata.get("parent_task_id") else "task.followup_created", message="desktop conversation task prepared", metadata=task.metadata)
        user_entry = append_transcript_entry(
            self.root,
            conversation_id,
            task_id=task.task_id,
            role="user",
            message=message.strip(),
            event_type="user_message",
            metadata={
                "workflow_stage_run_id": workflow_stage_run_id,
                "attachments": attachment_records,
            },
        )
        self._append_event(task.task_id, "conversation.user", message.strip(), transcript_entry=user_entry)
        model_input = self._model_input(
            conversation_id,
            task.task_id,
            message.strip(),
            attachments=attachment_records,
            task_context=task_context,
        )
        invocation_ref = self._write_model_invocation(task.task_id, model_invocation_id, model_input, workflow_stage_run_id)
        computed_idempotency_key = hashlib.sha256(
            json.dumps(
                {"conversation_id": conversation_id, "message": message.strip(), "user_turn_id": user_entry["turn_id"]},
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        effective_idempotency_key = client_idempotency_key or computed_idempotency_key
        task.status = TaskStatus.PENDING
        task.current_stage = "desktop_conversation_agent"
        task.metadata.update(
            {
                "conversation_id": conversation_id,
                "current_user_message": message.strip(),
                "current_user_turn_id": user_entry["turn_id"],
                "workflow_stage_run_id": workflow_stage_run_id,
                "model_invocation_id": model_invocation_id,
                "model_input_ref": invocation_ref,
                "model_input": model_input,
                "idempotency_key": effective_idempotency_key,
                "computed_idempotency_key": computed_idempotency_key,
                "status_url": f"/api/tasks/{task.task_id}",
                "task_action": "create" if not task.metadata.get("parent_task_id") else "followup",
                "queue_status": "queued",
                "accepted": True,
                "updated_at": _utc_now(),
            }
        )
        self.task_store.save(task)
        record, _created = FilePersistentTaskQueue(self.root).enqueue(
            task,
            dedupe_key=effective_idempotency_key,
            project_key=conversation_id,
            integration_serial=True,
            metadata={"conversation_id": conversation_id, "user_turn_id": user_entry["turn_id"], "idempotency_key": effective_idempotency_key},
        )
        self._save_conversation_session(conversation_id, task.task_id, read_transcript_entries(self.root, conversation_id), status="queued")
        detail = self.read_detail(conversation_id)
        detail.update(
            {
                "accepted": True,
                "user_turn_id": user_entry["turn_id"],
                "task_action": str(task.metadata.get("task_action") or ""),
                "queue_status": record.status,
                "idempotency_key": effective_idempotency_key,
                "status_url": f"/api/tasks/{task.task_id}",
            }
        )
        return detail

    def regenerate_last_turn(
        self, conversation_id: str, *, idempotency_key: str = ""
    ) -> dict:
        conversation_id = safe_conversation_id(conversation_id)
        latest_user = next(
            (
                entry
                for entry in reversed(
                    read_transcript_entries(self.root, conversation_id)
                )
                if entry.get("role") == "user"
                and str(entry.get("message") or "").strip()
            ),
            None,
        )
        if latest_user is None:
            raise ValueError("conversation has no user turn to regenerate")
        return self.append_user_message(
            conversation_id=conversation_id,
            message=str(latest_user["message"]),
            idempotency_key=idempotency_key,
        )

    def _find_existing_idempotent_receipt(self, conversation_id: str, idempotency_key: str) -> dict:
        for task in self.task_store.list():
            if str(task.metadata.get("conversation_id") or "") != conversation_id:
                continue
            if str(task.metadata.get("idempotency_key") or "") != idempotency_key:
                continue
            detail = self.read_detail(conversation_id)
            detail.update(
                {
                    "accepted": True,
                    "idempotent_replay": True,
                    "user_turn_id": str(task.metadata.get("current_user_turn_id") or ""),
                    "task_action": str(task.metadata.get("task_action") or ""),
                    "queue_status": str(task.metadata.get("queue_status") or task.status.value),
                    "idempotency_key": idempotency_key,
                    "status_url": f"/api/tasks/{task.task_id}",
                    "task_id": task.task_id,
                    "parent_task_id": str(task.metadata.get("parent_task_id") or ""),
                }
            )
            return detail
        return {}

    def read_detail(
        self,
        conversation_id: str,
        *,
        message_limit: int | None = None,
        before_sequence: int | None = None,
        after_sequence: int | None = None,
        task_limit: int | None = None,
    ) -> dict:
        conversation_id = safe_conversation_id(conversation_id)
        registry = load_conversation_registry(self.root)
        registry_item = next(
            (
                item
                for item in registry.get("conversations", [])
                if str(item.get("conversation_id") or "") == conversation_id
            ),
            {},
        )
        total_count = int(registry_item.get("transcript_turn_count") or 0)
        message_window = None
        if message_limit is None:
            entries = read_transcript_entries(self.root, conversation_id)
            total_count = len(entries)
        else:
            if total_count <= 0:
                total_count = sum(
                    1
                    for line in conversation_transcript_path(
                        self.root, conversation_id
                    ).open("rb")
                    if line.strip()
                ) if conversation_transcript_path(self.root, conversation_id).exists() else 0
            entries, message_window = read_transcript_page(
                self.root,
                conversation_id,
                limit=message_limit,
                total_count=total_count,
                before_sequence=before_sequence,
                after_sequence=after_sequence,
            )
        registry_task_ids = registry_item.get("task_ids")
        if isinstance(registry_task_ids, list):
            task_ids = [str(task_id) for task_id in registry_task_ids if task_id]
        else:
            task_ids = sorted(
                {
                    str(entry.get("task_id") or "")
                    for entry in entries
                    if entry.get("task_id")
                }
            )
        latest_task_id = str(registry_item.get("task_id") or self._latest_task_id(conversation_id))
        if task_limit is not None:
            task_ids = task_ids[-max(1, task_limit):]
            if latest_task_id and latest_task_id not in task_ids:
                task_ids.append(latest_task_id)
        task_summary = {}
        tasks = []
        for task_id in task_ids:
            if self.task_store.exists(task_id):
                task = self.task_store.load(task_id)
                item = {
                    "task_id": task.task_id,
                    "status": task.status.value,
                    "current_stage": task.current_stage,
                    "parent_task_id": str(task.metadata.get("parent_task_id") or ""),
                    "conversation_id": str(task.metadata.get("conversation_id") or conversation_id),
                    "backend_selected": str(task.metadata.get("backend_selected") or ""),
                    "backend_used": str(task.metadata.get("backend_used") or ""),
                    "sdk_call_attempted": bool(task.metadata.get("sdk_call_attempted", False)),
                    "sdk_call_succeeded": bool(task.metadata.get("sdk_call_succeeded", False)),
                    "fallback_used": bool(task.metadata.get("fallback_used", False)),
                    "fake_backend_used": bool(task.metadata.get("fake_backend_used", False)),
                    "workflow_stage_run_id": str(task.metadata.get("workflow_stage_run_id") or ""),
                    "model_invocation_id": str(task.metadata.get("model_invocation_id") or ""),
                    "model_input_ref": str(task.metadata.get("model_input_ref") or ""),
                    "report_path": str(task.metadata.get("report_path") or ""),
                    "before_sha256": str(task.metadata.get("before_sha256") or ""),
                    "after_sha256": str(task.metadata.get("after_sha256") or ""),
                    "diff_ref": str(task.metadata.get("diff_ref") or ""),
                    "workspace_write_performed": bool(task.metadata.get("workspace_write_performed", False)),
                    "agent_loop_enabled": bool(task.metadata.get("agent_loop_enabled", False)),
                    "agent_loop_status": str(task.metadata.get("agent_loop_status") or ""),
                    "agent_loop_stage": str(task.metadata.get("agent_loop_stage") or ""),
                    "goal_contract_id": str(task.metadata.get("goal_contract_id") or ""),
                    "goal_contract_version": int(task.metadata.get("goal_contract_version") or 0),
                    "revision_round": int(task.metadata.get("revision_round") or 0),
                    "total_model_calls": int(task.metadata.get("total_model_calls") or 0),
                    "final_response_gate": str(task.metadata.get("final_response_gate") or ""),
                }
                try:
                    for artifact in FileArtifactStore(self.root).list_artifacts(task_id):
                        if artifact.schema == "desktop_conversation_result":
                            content = artifact.content
                            item.update(
                                {
                                    "backend_selected": item["backend_selected"] or str(content.get("backend_selected") or ""),
                                    "backend_used": item["backend_used"] or str(content.get("backend_used") or ""),
                                    "sdk_call_attempted": item["sdk_call_attempted"] or bool(content.get("sdk_call_attempted", False)),
                                    "sdk_call_succeeded": item["sdk_call_succeeded"] or bool(content.get("sdk_call_succeeded", False)),
                                    "fallback_used": item["fallback_used"] or bool(content.get("fallback_used", False)),
                                    "fake_backend_used": item["fake_backend_used"] or bool(content.get("fake_backend_used", False)),
                                    "report_path": item["report_path"] or str(content.get("report_path") or ""),
                                    "before_sha256": item["before_sha256"] or str(content.get("before_sha256") or ""),
                                    "after_sha256": item["after_sha256"] or str(content.get("after_sha256") or ""),
                                    "diff_ref": item["diff_ref"] or str(content.get("diff_ref") or ""),
                                    "workspace_write_performed": item["workspace_write_performed"] or bool(content.get("workspace_write_performed", False)),
                                    "agent_loop_enabled": item["agent_loop_enabled"] or bool(content.get("agent_loop_enabled", False)),
                                    "agent_loop_status": item["agent_loop_status"] or str(content.get("agent_loop_status") or ""),
                                    "agent_loop_stage": item["agent_loop_stage"] or str(content.get("agent_loop_stage") or ""),
                                    "goal_contract_id": item["goal_contract_id"] or str(content.get("goal_contract_id") or ""),
                                    "goal_contract_version": item["goal_contract_version"] or int(content.get("goal_contract_version") or 0),
                                    "revision_round": item["revision_round"] or int(content.get("revision_round") or 0),
                                    "total_model_calls": item["total_model_calls"] or int(content.get("total_model_calls") or 0),
                                    "final_response_gate": item["final_response_gate"] or str(content.get("final_response_gate") or ""),
                                }
                            )
                            break
                except Exception:
                    pass
                tasks.append(item)
                if task_id == latest_task_id:
                    task_summary = item
        result = {
            "conversation_id": conversation_id,
            "session_id": conversation_id,
            "task_id": latest_task_id,
            "project_id": str(registry_item.get("project_id") or "common-park"),
            "title": (
                str(registry_item.get("title"))
                if not _is_internal_conversation_title(str(registry_item.get("title") or ""), conversation_id)
                else conversation_title_from_entries(entries, conversation_id)
            ),
            "status": str(registry_item.get("status_bucket") or "active"),
            "pinned": bool(registry_item.get("pinned")),
            "archived": bool(registry_item.get("archived")),
            "deleted": bool(registry_item.get("deleted")),
            "turn_count": total_count,
            "messages": entries,
            "transcript_ref": str(conversation_transcript_path(self.root, conversation_id)),
            "task": task_summary,
            "tasks": tasks,
            "latest_task_id": latest_task_id,
            "parent_task_id": str(task_summary.get("parent_task_id") or ""),
            "backend_selected": str(task_summary.get("backend_selected") or ""),
            "backend_used": str(task_summary.get("backend_used") or ""),
            "sdk_call_attempted": bool(task_summary.get("sdk_call_attempted", False)),
            "sdk_call_succeeded": bool(task_summary.get("sdk_call_succeeded", False)),
            "fallback_used": bool(task_summary.get("fallback_used", False)),
            "fake_backend_used": bool(task_summary.get("fake_backend_used", False)),
        }
        if message_window is not None:
            result["message_window"] = message_window
        return result

    def read_conversations(
        self, *, limit: int | None = None, cursor: int = 0
    ) -> dict:
        registry = load_conversation_registry(self.root)
        conversations = []
        registry_items = registry.get("conversations", [])
        start = max(0, cursor)
        selected = (
            registry_items[start : start + limit]
            if limit is not None
            else registry_items[start:]
        )
        for item in selected:
            conversation_id = str(item.get("conversation_id") or "")
            if not conversation_id:
                continue
            task_id = str(item.get("task_id") or "")
            backend_used = str(item.get("backend_used") or "")
            sdk_call_succeeded = bool(item.get("sdk_call_succeeded", False))
            if task_id and (not backend_used or not sdk_call_succeeded) and self.task_store.exists(task_id):
                task = self.task_store.load(task_id)
                backend_used = backend_used or str(task.metadata.get("backend_used") or "")
                sdk_call_succeeded = sdk_call_succeeded or bool(
                    task.metadata.get("sdk_call_succeeded", False)
                )
            title = str(item.get("title") or "")
            if _is_internal_conversation_title(title, conversation_id):
                title = conversation_title_from_entries(
                    read_transcript_entries(self.root, conversation_id), conversation_id
                )
            conversations.append(
                {
                    "conversation_id": conversation_id,
                    "task_id": task_id,
                    "parent_task_id": str(item.get("parent_task_id") or ""),
                    "project_id": str(item.get("project_id") or ""),
                    "title": title or "Desktop conversation",
                    "status": str(item.get("status_bucket") or "active"),
                    "turn_count": int(item.get("transcript_turn_count") or 0),
                    "backend_used": backend_used,
                    "sdk_call_succeeded": sdk_call_succeeded,
                    "agent_loop_enabled": bool(item.get("agent_loop_enabled", False)),
                    "agent_loop_status": str(item.get("agent_loop_status") or ""),
                    "goal_contract_version": int(item.get("goal_contract_version") or 0),
                    "pinned": bool(item.get("pinned")),
                    "archived": bool(item.get("archived")),
                    "deleted": bool(item.get("deleted")),
                    "updated_at": str(item.get("updated_at") or ""),
                }
            )
        next_cursor = start + len(selected)
        return {
            "conversations": conversations,
            "count": len(registry_items),
            "cursor": start,
            "next_cursor": next_cursor if next_cursor < len(registry_items) else None,
            "registry_ref": str(conversation_registry_path(self.root)),
        }

    def _latest_task_id(self, conversation_id: str) -> str:
        registry = load_conversation_registry(self.root)
        for item in registry.get("conversations", []):
            if str(item.get("conversation_id") or "") == conversation_id:
                return str(item.get("task_id") or "")
        entries = read_transcript_entries(self.root, conversation_id)
        for entry in reversed(entries):
            task_id = str(entry.get("task_id") or "")
            if task_id:
                return task_id
        return ""

    def _conversation_project_context(self, conversation_id: str, requested_project_id: str = '') -> tuple[str, str]:
        registry = load_conversation_registry(self.root)
        item = next(
            (
                candidate
                for candidate in registry.get("conversations", [])
                if str(candidate.get("conversation_id") or "") == conversation_id
            ),
            {},
        )
        project_id = requested_project_id or str(item.get("project_id") or "")
        settings_path = self.root / "_desktop" / "config" / "settings.json"
        if not project_id and settings_path.exists():
            try:
                settings_payload = json.loads(settings_path.read_text(encoding="utf-8"))
                project_id = str(
                    (settings_payload.get("settings") or {}).get("default_project")
                    or ""
                )
            except (OSError, json.JSONDecodeError, AttributeError):
                project_id = ""
        projects = FileProjectRegistry(
            self.root / "_desktop" / "config" / "project-registry.json"
        ).load()
        project = next(
            (candidate for candidate in projects if candidate.project_id == project_id),
            None,
        )
        if project is None and not project_id and len(projects) == 1:
            project = projects[0]
            project_id = project.project_id
        workspace_root = (
            str(project.workspaces[0].root)
            if project is not None and project.workspaces
            else ""
        )
        return project_id, workspace_root

    def _create_or_resume_task_for_turn(self, conversation_id: str, message: str, entries: list[dict], *, task_context: dict | None = None) -> TaskSession:
        user_turns = len([entry for entry in entries if entry.get("role") == "user"]) + 1
        latest_task_id = self._latest_task_id(conversation_id)
        parent_task_id = ""
        if latest_task_id and self.task_store.exists(latest_task_id):
            latest = self.task_store.load(latest_task_id)
            parent_task_id = latest.task_id
        task_id = f"{conversation_id}-turn-{user_turns:03d}"
        if self.task_store.exists(task_id):
            task_id = f"{task_id}-{uuid.uuid4().hex[:6]}"
        task_context = _normalize_task_context(task_context)
        project_id, workspace_root = self._conversation_project_context(conversation_id, task_context['project_id'])
        task = TaskSession(task_id=task_id, current_stage="desktop_conversation_running", status=TaskStatus.RUNNING)
        task.metadata.update(
            {
                "title": message[:160] if message else "Desktop conversation command plane",
                "conversation_id": conversation_id,
                "parent_task_id": parent_task_id,
                "project_id": project_id,
                "task_mode": task_context['mode'],
                "task_context": task_context,
                "workspace_root": workspace_root,
                "turn_index": user_turns,
                "workspace_write_performed": False,
                "desktop_command_plane": True,
                # Real desktop Codex conversations use the durable planner ->
                # actor -> validator -> independent reviewer loop.  Injected
                # test backends retain the legacy single-call path unless a
                # test explicitly opts into the loop.
                "agent_loop_enabled": isinstance(self.backend, CodexConversationExecutionBackend)
                or os.environ.get("AGENT_WORKFLOW_DESKTOP_ENABLE_AGENT_LOOP") == "1",
                "created_from": "desktop_conversation_service",
                "updated_at": _utc_now(),
            }
        )
        self.task_store.save(task)
        return task

    def _model_input(
        self,
        conversation_id: str,
        task_id: str,
        current_message: str,
        *,
        attachments: list[dict] | None = None,
        task_context: dict | None = None,
    ) -> str:
        prior_entries = read_transcript_entries(self.root, conversation_id)[-12:]
        context_lines = []
        for entry in prior_entries:
            line = f"{entry.get('role')}: {entry.get('message')}"
            names = [
                str(item.get("name") or "")
                for item in (entry.get("metadata") or {}).get("attachments", [])
            ]
            if names:
                line += f"\nattachments: {', '.join(names)}"
            context_lines.append(line)
        task_context = _normalize_task_context(task_context)
        project_id, workspace_root = self._conversation_project_context(conversation_id, task_context['project_id'])
        attachment_context = self._attachment_context(attachments or [])
        return (
            "Agent Workflow Desktop conversation turn.\n"
            f"conversation_id: {conversation_id}\n"
            f"task_id: {task_id}\n"
            f"project_profile: {project_id or 'unbound'}\n"
            f"workspace_root: {workspace_root or '<unbound>'}\n"
            f"task_mode: {task_context['mode']}\n"
            f"task_context_project: {project_id or 'unbound'}\n"
            "Use the prior transcript as context and execute the newest user request according to task policy.\n\n"
            "Prior transcript:\n"
            + ("\n".join(context_lines) if context_lines else "<empty>")
            + "\n\nNewest user request:\n"
            + current_message
            + attachment_context
        )

    def _store_attachments(
        self,
        conversation_id: str,
        task_id: str,
        attachments: list[dict],
    ) -> list[dict]:
        if len(attachments) > 4:
            raise ValueError("at most 4 attachments are allowed per turn")
        records = []
        total_size = 0
        target_root = conversation_dir(
            self.root, conversation_id
        ) / "attachments" / task_id
        for index, item in enumerate(attachments):
            name = Path(str(item.get("name") or f"attachment-{index + 1}")).name
            encoded = str(item.get("data_base64") or "")
            try:
                content = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"attachment {name} is not valid base64") from exc
            if len(content) > 5 * 1024 * 1024:
                raise ValueError(f"attachment {name} exceeds the 5 MiB limit")
            total_size += len(content)
            if total_size > 12 * 1024 * 1024:
                raise ValueError("attachments exceed the 12 MiB turn limit")
            attachment_id = f"attachment-{index + 1:02d}-{uuid.uuid4().hex[:8]}"
            safe_name = "".join(
                character
                if character.isalnum() or character in {"-", "_", "."}
                else "-"
                for character in name
            ).strip("-.") or f"attachment-{index + 1}"
            path = target_root / f"{attachment_id}-{safe_name}"
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_bytes(content)
            os.replace(temporary, path)
            records.append(
                {
                    "attachment_id": attachment_id,
                    "name": name,
                    "media_type": str(
                        item.get("media_type")
                        or "application/octet-stream"
                    ),
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "path": str(path.resolve()),
                }
            )
        return records

    @staticmethod
    def _validate_attachments(attachments: list[dict]) -> None:
        if len(attachments) > 4:
            raise ValueError("at most 4 attachments are allowed per turn")
        total_size = 0
        for index, item in enumerate(attachments):
            name = Path(str(item.get("name") or f"attachment-{index + 1}")).name
            try:
                content = base64.b64decode(
                    str(item.get("data_base64") or ""),
                    validate=True,
                )
            except (ValueError, TypeError) as exc:
                raise ValueError(f"attachment {name} is not valid base64") from exc
            if len(content) > 5 * 1024 * 1024:
                raise ValueError(f"attachment {name} exceeds the 5 MiB limit")
            total_size += len(content)
            if total_size > 12 * 1024 * 1024:
                raise ValueError("attachments exceed the 12 MiB turn limit")

    @staticmethod
    def _attachment_context(attachments: list[dict]) -> str:
        if not attachments:
            return ""
        sections = ["\n\nAttachments:"]
        for item in attachments:
            path = Path(str(item.get("path") or ""))
            excerpt = ""
            try:
                if path.stat().st_size <= 200_000:
                    excerpt = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                excerpt = ""
            sections.append(
                f"\n- {item.get('name')} ({item.get('media_type')}, "
                f"{item.get('size')} bytes, sha256={item.get('sha256')})"
            )
            if excerpt:
                sections.append(f"\n```text\n{excerpt}\n```")
            else:
                sections.append(f"\nlocal_path: {path}")
        return "".join(sections)

    def _write_model_invocation(self, task_id: str, model_invocation_id: str, model_input: str, workflow_stage_run_id: str) -> str:
        path = self.root / task_id / "model-invocations" / f"{model_invocation_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "1.0",
            "task_id": task_id,
            "workflow_stage_run_id": workflow_stage_run_id,
            "model_invocation_id": model_invocation_id,
            "backend_selected": self.backend.name,
            "model_input": model_input,
            "model_input_sha256": hashlib.sha256(model_input.encode("utf-8")).hexdigest(),
            "created_at": _utc_now(),
        }
        _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return str(path.resolve())

    def _save_conversation_session(self, conversation_id: str, task_id: str, entries: list[dict], *, status: str) -> None:
        session_path = conversation_session_path(self.root, conversation_id)
        session_path.parent.mkdir(parents=True, exist_ok=True)
        existing_session = {}
        if session_path.exists():
            try:
                existing_session = json.loads(session_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing_session = {}
        task_ids = []
        for entry in entries:
            entry_task_id = str(entry.get("task_id") or "")
            if entry_task_id and entry_task_id not in task_ids:
                task_ids.append(entry_task_id)
        current_task = self.task_store.load(task_id) if task_id and self.task_store.exists(task_id) else None
        project_id, _workspace_root = self._conversation_project_context(conversation_id)
        payload = {
            "schema_version": "1.0",
            "conversation_id": conversation_id,
            "session_id": conversation_id,
            "task_id": task_id,
            "task_ids": task_ids,
            "parent_task_id": str(current_task.metadata.get("parent_task_id") or "") if current_task else "",
            "project_id": project_id,
            "run_root": str(self.root.resolve()),
            "current_run_root": str(self.root.resolve()),
            "current_task_id": task_id,
            "status": status,
            "conversation_summary": conversation_summary_from_entries(entries),
            "transcript": entries[-20:],
            "transcript_refs": [str(conversation_transcript_path(self.root, conversation_id))],
            "last_transcript_hash": str(entries[-1].get("entry_hash") or "") if entries else "",
            "workspace_write_performed": bool(current_task and current_task.metadata.get("workspace_write_performed")),
            "updated_at": _utc_now(),
            "pinned": bool(existing_session.get("pinned")),
            "archived": bool(existing_session.get("archived")),
            "deleted": bool(existing_session.get("deleted")),
        }
        with _FileLock(conversation_lock_path(self.root, conversation_id), timeout_seconds=10):
            registry = load_conversation_registry(self.root)
            existing_item = next(
                (
                    item
                    for item in registry.get("conversations", [])
                    if str(item.get("conversation_id") or "") == conversation_id
                ),
                {},
            )
            summary_title = conversation_title_from_entries(entries, conversation_id)
            existing_title = str(existing_item.get("title") or "").strip()
            payload.update(
                {
                    "project_id": str(
                        existing_item.get("project_id") or payload["project_id"]
                    ),
                    "title": (
                        existing_title
                        if not _is_internal_conversation_title(existing_title, conversation_id)
                        else summary_title
                    ),
                    "pinned": bool(existing_item.get("pinned", payload["pinned"])),
                    "archived": bool(
                        existing_item.get("archived", payload["archived"])
                    ),
                    "deleted": bool(existing_item.get("deleted", payload["deleted"])),
                }
            )
            if payload["deleted"]:
                payload["status"] = "deleted"
            elif payload["archived"]:
                payload["status"] = "archived"
            _atomic_write_text(session_path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
            conversations = [item for item in registry.get("conversations", []) if str(item.get("conversation_id") or "") != conversation_id]
            conversations.append(
                {
                    "conversation_id": conversation_id,
                    "session_id": conversation_id,
                    "task_id": task_id,
                    "parent_task_id": payload["parent_task_id"],
                    "task_ids": task_ids,
                    "project_id": payload["project_id"],
                    "run_root": str(self.root.resolve()),
                    "title": payload["title"],
                    "status_bucket": payload["status"],
                    "pinned": payload["pinned"],
                    "archived": payload["archived"],
                    "deleted": payload["deleted"],
                    "last_stage": str(current_task.current_stage if current_task else ""),
                    "pending_user_action": "",
                    "transcript_turn_count": len(entries),
                    "last_transcript_hash": payload["last_transcript_hash"],
                    "backend_used": str(
                        current_task.metadata.get("backend_used") or ""
                    ) if current_task else "",
                    "sdk_call_succeeded": bool(
                        current_task.metadata.get("sdk_call_succeeded", False)
                    ) if current_task else False,
                    "agent_loop_enabled": bool(current_task and current_task.metadata.get("agent_loop_enabled", False)),
                    "agent_loop_status": str(current_task.metadata.get("agent_loop_status") or "") if current_task else "",
                    "goal_contract_version": int(current_task.metadata.get("goal_contract_version") or 0) if current_task else 0,
                    "updated_at": payload["updated_at"],
                }
            )
            registry["conversations"] = sorted(conversations, key=lambda item: str(item.get("updated_at") or ""), reverse=True)
            _atomic_write_text(conversation_registry_path(self.root), json.dumps(registry, ensure_ascii=False, indent=2, sort_keys=True))

    def _append_event(
        self,
        task_id: str,
        event_type: str,
        message: str,
        *,
        transcript_entry: dict | None = None,
        stage_run_id: str = "",
        metadata: dict | None = None,
    ) -> None:
        payload = dict(metadata or {})
        if transcript_entry:
            payload.update(
                {
                    "conversation_id": transcript_entry.get("conversation_id", ""),
                    "turn_id": transcript_entry.get("turn_id", ""),
                    "entry_hash": transcript_entry.get("entry_hash", ""),
                }
            )
            stage_run_id = stage_run_id or str(transcript_entry.get("turn_id") or "")
        self.event_store.append(
            RunEvent(
                task_id=task_id,
                stage_id="desktop_conversation",
                stage_run_id=stage_run_id,
                event_type=event_type,
                message=message[:500],
                lifecycle_source="desktop_conversation_service",
                metadata=payload,
            )
        )


class DesktopConversationWorkflowRunner(BaseRunner):
    name = "desktop_conversation_workflow"

    def __init__(self, root: Path, *, backend: ConversationExecutionBackend | None = None) -> None:
        self.root = Path(root)
        self.backend = backend or _configured_conversation_backend(self.root)

    def run(self, context: ContextPackage) -> StageResult:
        task_store = FileTaskStore(self.root)
        event_store = FileEventStore(self.root)
        task = task_store.load(context.task_id)
        conversation_id = str(task.metadata.get("conversation_id") or "")
        prompt = str(task.metadata.get("model_input") or "")
        model_invocation_id = str(task.metadata.get("model_invocation_id") or "")
        stage_run_id = str(task.metadata.get("workflow_stage_run_id") or context.stage_id)
        event_store.append(
            RunEvent(
                task_id=task.task_id,
                stage_id=context.stage_id,
                stage_run_id=stage_run_id,
                event_type="model.invocation_started",
                message="Codex SDK conversation invocation started",
                lifecycle_source="desktop_conversation_workflow_runner",
                metadata={"conversation_id": conversation_id, "model_invocation_id": model_invocation_id},
            )
        )
        scheduler_claim = dict(task.metadata.get("scheduler_claim") or {})
        try:
            if bool(task.metadata.get("agent_loop_enabled", False)):
                loop_result = AgentLoopOrchestrator(self.root, self.backend).run(
                    task,
                    context_stage_id=context.stage_id,
                )
                result = {
                    "text": loop_result.assistant_message,
                    "workspace_changes": loop_result.workspace_changes,
                    "metadata": loop_result.metadata,
                }
                if loop_result.status == "needs_human" and not loop_result.workspace_changes:
                    task = task_store.load(context.task_id)
                    task.status = TaskStatus.NEEDS_HUMAN
                    task.current_stage = "agent_loop_review"
                    task.metadata.update(loop_result.metadata)
                    task.metadata.update({"queue_status": "waiting", "updated_at": _utc_now()})
                    task_store.save(task)
                    FileCheckpointStore(self.root).save(
                        TaskCheckpoint(
                            task_id=task.task_id,
                            workflow_id="desktop-conversation-command-plane",
                            current_stage="agent_loop_review",
                            status=TaskStatus.NEEDS_HUMAN,
                            stage_run_count=int(loop_result.metadata.get("revision_round") or 0),
                            last_stage_run_id=str(loop_result.metadata.get("current_attempt_id") or stage_run_id),
                            metadata={"goal_contract_ref": loop_result.metadata.get("goal_contract_ref", ""), "state_ref": loop_result.metadata.get("agent_loop_state_ref", "")},
                        )
                    )
                    ConversationCommandService(self.root, backend=self.backend)._save_conversation_session(
                        conversation_id,
                        task.task_id,
                        read_transcript_entries(self.root, conversation_id),
                        status="needs_human",
                    )
                    return StageResult(
                        task_id=task.task_id,
                        stage_id=context.stage_id,
                        status=StageResultStatus.NEEDS_HUMAN,
                        message=str(loop_result.metadata.get("needs_human_reason") or "Agent loop needs human review"),
                        metadata=loop_result.metadata,
                    )
            else:
                result = self.backend.execute(
                    prompt=prompt,
                    task_id=task.task_id,
                    metadata={
                        "conversation_id": conversation_id,
                        "turn_index": int(task.metadata.get("turn_index") or 1),
                        "workflow_stage_run_id": stage_run_id,
                        "model_invocation_id": model_invocation_id,
                        "run_root": str(self.root),
                        "workspace_root": str(task.metadata.get("workspace_root") or ""),
                        "task_mode": str(task.metadata.get("task_mode") or "readonly"),
                        "server_instance_id": scheduler_claim.get("server_instance_id", ""),
                        "lease_generation": scheduler_claim.get("lease_generation", 0),
                        "queue_generation": scheduler_claim.get("queue_generation", 0),
                    },
                )
        except Exception as exc:
            error = str(exc).strip() or type(exc).__name__
            control_action = ""
            control_path = (
                self.root
                / "_desktop"
                / "controls"
                / f"{task.task_id}.json"
            )
            if control_path.exists():
                try:
                    control_action = str(
                        json.loads(control_path.read_text(encoding="utf-8")).get(
                            "action"
                        )
                        or ""
                    )
                except (OSError, ValueError, json.JSONDecodeError):
                    control_action = ""
            failure_metadata = {
                "conversation_id": conversation_id,
                "model_invocation_id": model_invocation_id,
                "error": error,
                "error_type": type(exc).__name__,
                "failed_at": _utc_now(),
            }
            for event_type in ("model.invocation_failed", "conversation.turn_failed", "workflow.stage_failed"):
                event_store.append(
                    RunEvent(
                        task_id=task.task_id,
                        stage_id=context.stage_id,
                        stage_run_id=stage_run_id,
                        event_type=event_type,
                        message=error[:500],
                        lifecycle_source="desktop_conversation_workflow_runner",
                        metadata=failure_metadata,
                    )
                )
            task = task_store.load(context.task_id)
            controlled_state = str(
                task.metadata.get("desktop_lifecycle_state") or ""
            )
            if control_action in {"pause", "stop", "cancel"}:
                controlled_state = {
                    "pause": "paused",
                    "stop": "stopped",
                    "cancel": "cancelled",
                }[control_action]
                task.metadata["desktop_lifecycle_state"] = controlled_state
            if controlled_state == "paused":
                task.status = TaskStatus.NEEDS_HUMAN
                queue_status = "waiting"
            elif controlled_state == "queued":
                task.status = TaskStatus.PENDING
                queue_status = "queued"
            else:
                task.status = TaskStatus.FAILED
                queue_status = "failed"
            task.current_stage = context.stage_id
            task.metadata.update(
                {
                    **failure_metadata,
                    "queue_status": queue_status,
                    "updated_at": _utc_now(),
                }
            )
            task_store.save(task)
            if controlled_state not in {
                "paused",
                "queued",
                "stopped",
                "cancelled",
                "repair_requested",
            }:
                FileCheckpointStore(self.root).save(
                    TaskCheckpoint(
                        task_id=task.task_id,
                        workflow_id="desktop-conversation-command-plane",
                        current_stage=context.stage_id,
                        status=TaskStatus.FAILED,
                        stage_run_count=1,
                        last_stage_run_id=stage_run_id,
                        metadata=failure_metadata,
                    )
                )
            ConversationCommandService(self.root, backend=self.backend)._save_conversation_session(
                conversation_id,
                task.task_id,
                read_transcript_entries(self.root, conversation_id),
                status=(
                    "active"
                    if controlled_state in {"paused", "queued"}
                    else "failed"
                ),
            )
            raise
        assistant_message = str(result.get("text") or "").strip()
        backend_metadata = dict(result.get("metadata") or {})
        workspace_changes = self._validate_workspace_changes(
            task, list(result.get("workspace_changes") or [])
        )
        task_mode = str(task.metadata.get("task_mode") or "readonly").strip().lower()
        if workspace_changes and task_mode != "modify":
            raise ConversationBackendUnavailable(
                f"{task_mode} task cannot propose workspace changes; use modify mode for approved writes"
            )
        report_info = {
            "workspace_write_performed": False,
            "report_path": "",
            "before_sha256": "",
            "after_sha256": "",
            "diff_ref": "",
        }
        assistant_entry = None
        # A modify-mode loop may have a valid proposal but no reviewer-approved
        # final response yet.  Keep that intermediate result out of the user
        # transcript until the approval/revalidation path is complete.
        if assistant_message:
            assistant_entry = append_transcript_entry(
                self.root,
                conversation_id,
                task_id=task.task_id,
                role="assistant",
                message=assistant_message,
                event_type="agent_result",
                metadata={**backend_metadata, **report_info},
            )
            event_store.append(
                RunEvent(
                    task_id=task.task_id,
                    stage_id=context.stage_id,
                    stage_run_id=stage_run_id,
                    event_type="conversation.assistant",
                    message=assistant_message[:500],
                    lifecycle_source="desktop_conversation_workflow_runner",
                    metadata={"conversation_id": conversation_id, "turn_id": assistant_entry["turn_id"], **backend_metadata, **report_info},
                )
            )
        event_store.append(
            RunEvent(
                task_id=task.task_id,
                stage_id=context.stage_id,
                stage_run_id=stage_run_id,
                event_type="model.invocation_completed",
                message="Codex SDK conversation invocation completed",
                lifecycle_source="desktop_conversation_workflow_runner",
                metadata=backend_metadata,
            )
        )
        artifacts = [
            Artifact(
                task_id=task.task_id,
                artifact_id=f"{context.stage_id}-desktop_conversation_result",
                stage_id=context.stage_id,
                name="desktop_conversation_result",
                kind="json",
                schema="desktop_conversation_result",
                content={
                    "assistant_message": assistant_message,
                    **backend_metadata,
                    **report_info,
                },
            )
        ]
        if workspace_changes:
            proposal_token = str(
                (result.get("metadata") or {}).get("current_attempt_id")
                or task.metadata.get("current_attempt_id")
                or stage_run_id
            )
            proposal_token = "".join(
                character if character.isalnum() or character in "-_" else "-"
                for character in proposal_token
            ).strip("-_") or "attempt"
            proposal = Artifact(
                task_id=task.task_id,
                artifact_id=f"{context.stage_id}-workspace_change_proposal-{proposal_token}",
                stage_id=context.stage_id,
                name="workspace change proposal",
                kind="change_plan",
                schema="workspace_change_proposal",
                content={
                    "status": "WAITING_APPROVAL",
                    "workspace_root": str(task.metadata.get("workspace_root") or ""),
                    "changes": workspace_changes,
                    "workspace_write_performed": False,
                    "generated_by": "codex_sdk",
                    "model_invocation_id": model_invocation_id,
                },
            )
            artifacts.append(proposal)
            approval = self._create_workspace_change_approval(task, proposal)
            task.status = TaskStatus.NEEDS_HUMAN
            task.current_stage = "desktop_workspace_approval"
            task.metadata.update(
                {
                    **backend_metadata,
                    **report_info,
                    "assistant_message": assistant_message,
                    "result_summary": assistant_message,
                    "workspace_change_proposal_artifact_id": proposal.artifact_id,
                    "workspace_change_approval_id": approval["approval_id"],
                    "approval_required": True,
                    "desktop_lifecycle_state": "waiting_approval",
                    "turn_count": assistant_entry["sequence"] if assistant_entry else len(read_transcript_entries(self.root, conversation_id)),
                    "updated_at": _utc_now(),
                }
            )
            task_store.save(task)
            FileCheckpointStore(self.root).save(
                TaskCheckpoint(
                    task_id=task.task_id,
                    workflow_id="desktop-conversation-command-plane",
                    current_stage=task.current_stage,
                    status=TaskStatus.NEEDS_HUMAN,
                    stage_run_count=1,
                    last_stage_run_id=stage_run_id,
                    metadata={
                        "conversation_id": conversation_id,
                        "approval_id": approval["approval_id"],
                        "proposal_artifact_id": proposal.artifact_id,
                    },
                )
            )
            ConversationCommandService(
                self.root, backend=self.backend
            )._save_conversation_session(
                conversation_id,
                task.task_id,
                read_transcript_entries(self.root, conversation_id),
                status="needs_human",
            )
            return StageResult(
                task_id=task.task_id,
                stage_id=context.stage_id,
                status=StageResultStatus.NEEDS_HUMAN,
                artifacts=artifacts,
                message=assistant_message,
                metadata={
                    **backend_metadata,
                    "approval_id": approval["approval_id"],
                    "workspace_change_approval_id": approval["approval_id"],
                    "workspace_change_proposal_artifact_id": proposal.artifact_id,
                    "approval_required": True,
                    "desktop_lifecycle_state": "waiting_approval",
                    "workspace_write_performed": False,
                },
            )
        checkpoint = TaskCheckpoint(
            task_id=task.task_id,
            workflow_id="desktop-conversation-command-plane",
            current_stage=context.stage_id,
            status=TaskStatus.COMPLETED,
            stage_run_count=1,
            last_stage_run_id=stage_run_id,
            metadata={
                "conversation_id": conversation_id,
                **report_info,
                "state_ref": str(task.metadata.get("agent_loop_state_ref") or ""),
                "goal_contract_ref": str(task.metadata.get("goal_contract_ref") or ""),
                "final_response_gate": str(task.metadata.get("final_response_gate") or ""),
            },
        )
        FileCheckpointStore(self.root).save(checkpoint)
        task.status = TaskStatus.COMPLETED
        task.current_stage = "desktop_conversation_agent"
        task.metadata.update(
            {
                **backend_metadata,
                **report_info,
                "assistant_message": assistant_message,
                "result_summary": assistant_message,
                "desktop_lifecycle_state": "completed",
                "turn_count": assistant_entry["sequence"],
                "checkpoint_ref": str(
                    (self.root / task.task_id / "checkpoint.json").resolve()
                ),
                "updated_at": _utc_now(),
            }
        )
        task_store.save(task)
        ConversationCommandService(self.root, backend=self.backend)._save_conversation_session(
            conversation_id, task.task_id, read_transcript_entries(self.root, conversation_id), status="active"
        )
        return StageResult(
            task_id=task.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=artifacts,
            message=assistant_message,
            metadata={
                **backend_metadata,
                "assistant_message": assistant_message,
                "result_summary": assistant_message,
                "desktop_lifecycle_state": "completed",
            },
        )

    def _validate_workspace_changes(
        self, task: TaskSession, raw_changes: list[dict]
    ) -> list[dict]:
        if not raw_changes:
            return []
        workspace_root = Path(
            str(task.metadata.get("workspace_root") or "")
        ).resolve()
        if not workspace_root.is_dir():
            raise ConversationBackendUnavailable(
                "Codex SDK proposed workspace changes without a bound workspace"
            )
        changes: list[dict] = []
        total_size = 0
        for item in raw_changes:
            operation = str(item.get("operation") or "create_or_update")
            if operation != "create_or_update":
                raise ConversationBackendUnavailable(
                    f"unsupported workspace change operation: {operation}"
                )
            relative = Path(str(item.get("path") or ""))
            if not str(relative) or relative.is_absolute() or ".." in relative.parts:
                raise ConversationBackendUnavailable(
                    f"unsafe workspace change path: {relative}"
                )
            target = (workspace_root / relative).resolve()
            try:
                target.relative_to(workspace_root)
            except ValueError as exc:
                raise ConversationBackendUnavailable(
                    f"workspace change escapes bound workspace: {relative}"
                ) from exc
            content = str(item.get("content") or "")
            size = len(content.encode("utf-8"))
            total_size += size
            if size > 512 * 1024 or total_size > 1024 * 1024:
                raise ConversationBackendUnavailable(
                    "workspace change proposal exceeds the bounded size limit"
                )
            changes.append(
                {
                    "path": relative.as_posix(),
                    "operation": operation,
                    "content": content,
                    "content_sha256": hashlib.sha256(
                        content.encode("utf-8")
                    ).hexdigest(),
                }
            )
        return changes

    def _create_workspace_change_approval(
        self, task: TaskSession, proposal: Artifact
    ) -> dict:
        path = self.root / "_desktop" / "data" / "desktop-approvals.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        approval = {
            "approval_id": f"approval-{uuid.uuid4().hex[:12]}",
            "kind": "workspace_change",
            "state": "pending",
            "task_id": task.task_id,
            "conversation_id": str(task.metadata.get("conversation_id") or ""),
            "project_id": str(task.metadata.get("project_id") or ""),
            "workspace_root": str(task.metadata.get("workspace_root") or ""),
            "proposal_artifact_id": proposal.artifact_id,
            "workspace_write": True,
            "reason": "Codex proposed file changes; approval is required before writing the isolated workspace.",
            "affected_paths": [
                str(change.get("path") or "")
                for change in list(proposal.content.get("changes") or [])
                if str(change.get("path") or "")
            ],
            "risk": "Writes Codex-proposed files inside the isolated bound workspace.",
            "created_at": _utc_now(),
        }
        with _FileLock(path.with_suffix(".lock"), timeout_seconds=10):
            payload = {"schema_version": 1, "approvals": []}
            if path.exists():
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    payload = {"schema_version": 1, "approvals": []}
            existing = next(
                (
                    item
                    for item in list(payload.get("approvals") or [])
                    if str(item.get("task_id") or "") == task.task_id
                    and str(item.get("kind") or "") == "workspace_change"
                    and str(item.get("proposal_artifact_id") or "") == proposal.artifact_id
                ),
                None,
            )
            if existing is not None:
                return dict(existing)
            payload.setdefault("approvals", []).append(approval)
            _atomic_write_text(
                path,
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            )
        return approval

    def _write_report(self, task: TaskSession, assistant_message: str) -> dict:
        report_path = self.root / "qa-worktree" / "docs" / "qa" / "desktop-command-plane-report.md"
        before = report_path.read_text(encoding="utf-8") if report_path.exists() else ""
        before_sha = hashlib.sha256(before.encode("utf-8")).hexdigest()
        parent = str(task.metadata.get("parent_task_id") or "")
        content = before
        if not content:
            content = "# Desktop Command Plane Report\n\n"
        content += f"\n## {task.task_id}\n\nParent: {parent or 'none'}\n\n{assistant_message.strip()}\n"
        after_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with _FileLock(self.root / "qa-worktree" / "desktop-report.lock", timeout_seconds=10):
            _atomic_write_text(report_path, content)
        diff_path = self.root / task.task_id / "desktop-command-plane-report.diff"
        diff_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(diff_path, f"before_sha256={before_sha}\nafter_sha256={after_sha}\nchanged={before_sha != after_sha}\n")
        return {
            "workspace_write_performed": True,
            "report_path": str(report_path.resolve()),
            "before_sha256": before_sha,
            "after_sha256": after_sha,
            "diff_ref": str(diff_path.resolve()),
            "workspace_write_receipt": {
                "path": str(report_path.resolve()),
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "changed": before_sha != after_sha,
                "scope": "qa-worktree-only",
            },
        }
