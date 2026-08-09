from __future__ import annotations

import argparse
from bisect import bisect_right
import ctypes
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.core.models import RunEvent, TaskCheckpoint, TaskSession
from agent_workflow_sdk.desktop.conversation_service import (
    ConversationBackendUnavailable,
    ConversationCommandService,
    DesktopConversationWorkflowRunner,
    TestConversationExecutionBackend,
)
from agent_workflow_sdk.desktop.control_service import (
    DesktopControlError,
    DesktopControlService,
)
from agent_workflow_sdk.desktop.protocol import PROTOCOL_VERSION, error_envelope, ok_envelope
from agent_workflow_sdk.memory.artifact_store import ArtifactStoreError, _FileLock, _atomic_write_text
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.checkpoint_store import CheckpointNotFound, FileCheckpointStore
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.task_store import FileTaskStore
from agent_workflow_sdk.project_resolver import FileProjectRegistry, FileWorktreeSessionStore
from agent_workflow_sdk.runners.registry import RunnerRegistry
from agent_workflow_sdk.scheduler import FilePersistentTaskQueue, _command_hash, _registry_checksum
from agent_workflow_sdk.scheduler import SchedulerConfig, WorkflowScheduler


@dataclass(slots=True)
class AppServerConfig:
    run_root: Path
    host: str = "127.0.0.1"
    port: int = 8765
    readonly: bool = True


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
EVENT_INDEX_FILE = ".desktop-event-index.json"
EVENT_INDEX_LOCK = ".desktop-event-index.lock"
EVENT_INDEX_REPAIR = "desktop-event-index-repair-required.json"
EVENT_INDEX_PERSIST_INTERVAL_SECONDS = 0.25
EVENT_REPLAY_CACHE_MAX_EVENTS = 4096
SSE_HEARTBEAT_INTERVAL_SECONDS = 5.0
DESKTOP_DIR = "_desktop"
BOOTSTRAP_FILE = "bootstrap.json"
PROCESS_HEARTBEAT_STALE_SECONDS = 60.0


class EventIndexRepairRequired(RuntimeError):
    pass


@dataclass(slots=True)
class _EventReplayCache:
    index: dict[str, int]
    generation: int
    index_mtime_ns: int
    file_offsets: dict[str, int]
    events_by_seq: list[dict]
    event_seqs: list[int]
    event_ids: set[str]
    event_paths: set[str]
    root_mtime_ns: int
    last_discovery: float
    last_index_persist: float
    index_dirty: bool


_EVENT_REPLAY_CACHES: dict[str, _EventReplayCache] = {}
_EVENT_REPLAY_CACHE_LOCK = threading.RLock()


def _desktop_paths(root: Path) -> dict:
    base = root / DESKTOP_DIR
    paths = {
        "config_dir": base / "config",
        "data_dir": base / "data",
        "log_dir": base / "logs",
        "session_dir": base / "sessions",
        "chat_session_dir": root / "chat_sessions",
        "worktree_session_dir": base / "worktree-sessions",
        "process_dir": base / "processes",
        "project_registry": base / "config" / "project-registry.json",
        "bootstrap_record": base / "bootstrap.json",
    }
    return {key: str(value.resolve()) for key, value in paths.items()}


def _checksum_payload(payload: dict) -> str:
    clean = dict(payload)
    clean.pop("checksum", None)
    return hashlib.sha256(json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _bootstrap_desktop_root(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    paths = _desktop_paths(root)
    for key, value in paths.items():
        path = Path(value)
        if key.endswith("_dir"):
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "schema_version": 1,
        "run_root": str(root.resolve()),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "directories": {
            key: value
            for key, value in paths.items()
            if key.endswith("_dir")
        },
    }
    record["checksum"] = _checksum_payload(record)
    bootstrap_path = Path(paths["bootstrap_record"])
    if bootstrap_path.exists():
        existing = json.loads(bootstrap_path.read_text(encoding="utf-8"))
        if existing.get("schema_version") != 1:
            raise ValueError("desktop bootstrap schema_version must be 1")
        if Path(str(existing.get("run_root") or "")).resolve() != root.resolve():
            raise ValueError("desktop bootstrap run_root mismatch")
        if existing.get("checksum") != _checksum_payload(existing):
            raise ValueError("desktop bootstrap checksum mismatch")
        if existing.get("directories") != record["directories"]:
            raise ValueError("desktop bootstrap directories mismatch")
    else:
        _atomic_write_text(bootstrap_path, json.dumps(record, indent=2, sort_keys=True))


def _normalized_command_hash(argv: list) -> str:
    normalized = [str(item) for item in argv]
    return hashlib.sha256(json.dumps(normalized, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _parse_iso_timestamp(value: str) -> float | None:
    if not value:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _trusted_server_instance_ids(root: Path) -> set[str]:
    registry = Path(_desktop_paths(root)["process_dir"]) / "server-instances.json"
    if not registry.exists():
        return set()
    payload = json.loads(registry.read_text(encoding="utf-8"))
    if payload.get("schema_version") != 1:
        raise ValueError("server instance registry schema_version must be 1")
    if Path(str(payload.get("run_root") or "")).resolve() != root.resolve():
        raise ValueError("server instance registry run_root mismatch")
    if payload.get("checksum") != _checksum_payload(payload):
        raise ValueError("server instance registry checksum mismatch")
    return {str(item.get("server_instance_id") or "") for item in payload.get("server_instances", [])}


def _read_projects(root: Path) -> dict:
    paths = _desktop_paths(root)
    registry_path = Path(paths["project_registry"])
    projects = FileProjectRegistry(registry_path).load()
    return {
        "registry_path": str(registry_path),
        "projects": [project.to_dict() for project in projects],
        "count": len(projects),
    }


def _read_sessions(root: Path) -> dict:
    paths = _desktop_paths(root)
    chat_session_dir = Path(paths["chat_session_dir"])
    worktree_session_dir = Path(paths["worktree_session_dir"])
    sessions_by_key: dict[str, dict] = {}
    projects = {project.project_id for project in FileProjectRegistry(Path(paths["project_registry"])).load()}
    tasks = {task.task_id for task in FileTaskStore(root).list()}
    link_path = worktree_session_dir / "worktree-session-links.json"
    links_by_task: dict[str, dict] = {}
    if link_path.exists():
        try:
            links = json.loads(link_path.read_text(encoding="utf-8"))
            if links.get("schema_version") != 1:
                raise ValueError("worktree session link schema_version must be 1")
            for item in links.get("links", []):
                task_id = str(item.get("task_id") or "")
                if task_id:
                    links_by_task[task_id] = item
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            sessions_by_key["invalid-worktree-session-links"] = {
                "session_id": "invalid-worktree-session-links",
                "conversation_id": "",
                "task_id": "",
                "project_id": "",
                "worktree_session_id": "",
                "branch": "",
                "worktree_path": "",
                "base_workspace": "",
                "status": "invalid",
                "schema_version": "",
                "source_stores": ["worktree_session_link_store"],
                "source_refs": [str(link_path.resolve())],
                "validation_state": "invalid",
                "error": str(exc),
            }

    def ensure_session(key: str) -> dict:
        if key not in sessions_by_key:
            sessions_by_key[key] = {
                "session_id": key,
                "conversation_id": "",
                "task_id": "",
                "project_id": "",
                "worktree_session_id": "",
                "branch": "",
                "worktree_path": "",
                "base_workspace": "",
                "status": "recorded",
                "schema_version": "desktop-session-aggregate.v1",
                "source_stores": [],
                "source_refs": [],
                "validation_state": "valid",
                "error": "",
            }
        return sessions_by_key[key]

    def merge_source(key: str, source_store: str, source_ref: Path, values: dict) -> None:
        session = ensure_session(key)
        for field in ("conversation_id", "task_id", "project_id", "worktree_session_id", "branch", "worktree_path", "base_workspace", "status"):
            value = str(values.get(field) or "")
            if value and not session.get(field):
                session[field] = value
            elif value and session.get(field) and session[field] != value and field in {"task_id", "project_id", "conversation_id"}:
                session["validation_state"] = "invalid"
                session["error"] = f"{field} mismatch across session sources"
        if source_store not in session["source_stores"]:
            session["source_stores"].append(source_store)
        ref = str(source_ref.resolve())
        if ref not in session["source_refs"]:
            session["source_refs"].append(ref)
    registry_path = chat_session_dir / "conversation_registry.json"
    if registry_path.exists():
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
            if registry.get("schema_version") != "1.0":
                raise ValueError("conversation registry schema_version must be 1.0")
            for item in registry.get("conversations", []):
                conversation_id = str(item.get("conversation_id") or "")
                task_id = str(item.get("task_id") or "")
                if not conversation_id or not task_id:
                    raise ValueError("conversation registry entry missing conversation_id/task_id")
                item_run_root = str(item.get("run_root") or "")
                if not item_run_root or Path(item_run_root).resolve() != root.resolve():
                    raise ValueError("conversation registry entry run_root mismatch")
                merge_source(
                    conversation_id,
                    "conversation_registry",
                    registry_path,
                    {
                        "conversation_id": conversation_id,
                        "task_id": task_id,
                        "project_id": str(item.get("project_id") or ""),
                        "status": str(item.get("status_bucket") or item.get("status") or "recorded"),
                    },
                )
        except (OSError, json.JSONDecodeError) as exc:
            merge_source("invalid-conversation-registry", "conversation_registry", registry_path, {"status": "invalid"})
            sessions_by_key["invalid-conversation-registry"]["validation_state"] = "invalid"
            sessions_by_key["invalid-conversation-registry"]["error"] = str(exc)
        except ValueError as exc:
            merge_source("invalid-conversation-registry", "conversation_registry", registry_path, {"status": "invalid"})
            sessions_by_key["invalid-conversation-registry"]["validation_state"] = "invalid"
            sessions_by_key["invalid-conversation-registry"]["error"] = str(exc)
    for path in sorted(chat_session_dir.glob("*.json")):
        if path.name == "conversation_registry.json":
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("schema_version") != "1.0":
                raise ValueError("chat session schema_version must be 1.0")
            conversation_id = str(payload.get("conversation_id") or payload.get("session_id") or "")
            task_id = str(payload.get("task_id") or "")
            if not conversation_id or not task_id:
                raise ValueError("chat session missing conversation_id/session_id or task_id")
            session_run_root = str(payload.get("run_root") or "")
            if not session_run_root or Path(session_run_root).resolve() != root.resolve():
                raise ValueError("chat session run_root mismatch")
            merge_source(
                conversation_id,
                "chat_session_store",
                path,
                {
                    "conversation_id": conversation_id,
                    "task_id": task_id,
                    "project_id": str(payload.get("project_id") or ""),
                    "status": str(payload.get("status") or "recorded"),
                },
            )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            merge_source(f"invalid-{path.stem}", "chat_session_store", path, {"status": "invalid"})
            sessions_by_key[f"invalid-{path.stem}"]["validation_state"] = "invalid"
            sessions_by_key[f"invalid-{path.stem}"]["error"] = str(exc)
    for path in sorted(worktree_session_dir.glob("*.json")):
        if path.name == "worktree-session-links.json":
            continue
        try:
            task_id = path.stem
            session = FileWorktreeSessionStore(worktree_session_dir).load(task_id)
            link = links_by_task.get(session.task_id, {})
            conversation_id = str(link.get("conversation_id") or "")
            project_id = str(link.get("project_id") or "")
            if not conversation_id or not project_id:
                raise ValueError("worktree session missing validated conversation/project link")
            link_run_root = str(link.get("run_root") or "")
            if not link_run_root or Path(link_run_root).resolve() != root.resolve():
                raise ValueError("worktree session link run_root mismatch")
            merge_source(
                conversation_id,
                "worktree_session_store",
                path,
                {
                    "conversation_id": conversation_id,
                    "task_id": session.task_id,
                    "project_id": project_id,
                    "worktree_session_id": session.task_id,
                    "branch": session.branch,
                    "worktree_path": session.worktree_path,
                    "base_workspace": session.base_workspace,
                    "status": "recorded",
                },
            )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            merge_source(f"invalid-{path.stem}", "worktree_session_store", path, {"status": "invalid"})
            sessions_by_key[f"invalid-{path.stem}"]["validation_state"] = "invalid"
            sessions_by_key[f"invalid-{path.stem}"]["error"] = str(exc)
    sessions = list(sessions_by_key.values())
    for session in sessions:
        if session["validation_state"] == "valid":
            if session["task_id"] not in tasks:
                session["validation_state"] = "invalid"
                session["error"] = "task_id not found in FileTaskStore"
            elif session["project_id"] not in projects:
                session["validation_state"] = "invalid"
                session["error"] = "project_id not found in project registry"
    sessions.sort(key=lambda item: (item.get("project_id", ""), item.get("conversation_id", ""), item.get("task_id", ""), item.get("session_id", "")))
    return {
        "chat_session_dir": str(chat_session_dir),
        "worktree_session_dir": str(worktree_session_dir),
        "sessions": sessions,
        "count": len(sessions),
    }


def _safe_conversation_id(value: str) -> str:
    cleaned = "".join(char if char.isalnum() or char in {"-", "_", "."} else "-" for char in str(value or "").strip())
    cleaned = cleaned.strip("-._")
    return cleaned or f"desktop-conv-{uuid.uuid4().hex[:12]}"


def _conversation_dir(root: Path, conversation_id: str) -> Path:
    return Path(_desktop_paths(root)["chat_session_dir"]) / "conversations" / _safe_conversation_id(conversation_id)


def _conversation_transcript_path(root: Path, conversation_id: str) -> Path:
    return _conversation_dir(root, conversation_id) / "transcript.jsonl"


def _conversation_session_path(root: Path, conversation_id: str) -> Path:
    return Path(_desktop_paths(root)["chat_session_dir"]) / f"{_safe_conversation_id(conversation_id)}.json"


def _conversation_registry_path(root: Path) -> Path:
    return Path(_desktop_paths(root)["chat_session_dir"]) / "conversation_registry.json"


def _read_transcript_entries(root: Path, conversation_id: str) -> list[dict]:
    path = _conversation_transcript_path(root, conversation_id)
    if not path.exists():
        return []
    entries: list[dict] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        entries.append(json.loads(raw_line))
    return entries


def _load_conversation_registry(root: Path) -> dict:
    path = _conversation_registry_path(root)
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


def _create_or_continue_conversation(
    root: Path,
    *,
    conversation_id: str = "",
    message: str = "",
    idempotency_key: str = "",
    attachments: list[dict] | None = None,
    task_context: dict | None = None,
) -> dict:
    backend = None
    if os.environ.get("AGENT_WORKFLOW_DESKTOP_CONVERSATION_BACKEND") == "test":
        backend = TestConversationExecutionBackend()
    return ConversationCommandService(root, backend=backend).create_conversation(
        conversation_id=conversation_id,
        message=message,
        idempotency_key=idempotency_key,
        attachments=attachments,
        task_context=task_context,
    )


def _read_conversation_detail(
    root: Path,
    conversation_id: str,
    *,
    message_limit: int | None = None,
    before_sequence: int | None = None,
    after_sequence: int | None = None,
) -> dict:
    return ConversationCommandService(root).read_detail(
        conversation_id,
        message_limit=message_limit,
        before_sequence=before_sequence,
        after_sequence=after_sequence,
        task_limit=20 if message_limit is not None else None,
    )


def _read_conversations(
    root: Path, *, limit: int | None = None, cursor: int = 0
) -> dict:
    return ConversationCommandService(root).read_conversations(
        limit=limit, cursor=cursor
    )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        process_query_limited_information = 0x1000
        still_active = 259
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _os_process_identity(pid: int) -> dict:
    if pid <= 0 or not _pid_alive(pid):
        return {"executable": "", "command_line": ""}
    if sys.platform != "win32":
        try:
            command_line = " ".join(Path(f"/proc/{pid}/cmdline").read_text(encoding="utf-8").split("\0")).strip()
            executable = str(Path(f"/proc/{pid}/exe").resolve())
            return {"executable": executable, "command_line": command_line}
        except OSError:
            return {"executable": "", "command_line": ""}
    process_query_limited_information = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, pid)
    if handle:
        try:
            capacity = ctypes.c_ulong(32768)
            executable_buffer = ctypes.create_unicode_buffer(capacity.value)
            executable = ""
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(
                handle, 0, executable_buffer, ctypes.byref(capacity)
            ):
                executable = executable_buffer.value

            required = ctypes.c_ulong(0)
            ctypes.windll.ntdll.NtQueryInformationProcess(
                handle, 60, None, 0, ctypes.byref(required)
            )
            command_line = ""
            if required.value:
                raw = ctypes.create_string_buffer(required.value)
                status = ctypes.windll.ntdll.NtQueryInformationProcess(
                    handle, 60, raw, required.value, ctypes.byref(required)
                )
                if status == 0:
                    class _UnicodeString(ctypes.Structure):
                        _fields_ = [
                            ("Length", ctypes.c_ushort),
                            ("MaximumLength", ctypes.c_ushort),
                            ("Buffer", ctypes.c_void_p),
                        ]

                    value = _UnicodeString.from_buffer(raw)
                    if value.Buffer and value.Length:
                        command_line = ctypes.wstring_at(value.Buffer, value.Length // 2)
            if executable and command_line:
                return {"executable": executable, "command_line": command_line}
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' "
                "| Select-Object -Property ExecutablePath,CommandLine | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
        )
    except (OSError, subprocess.SubprocessError):
        return {"executable": "", "command_line": ""}
    if result.returncode != 0:
        return {"executable": "", "command_line": ""}
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return {"executable": "", "command_line": ""}
    return {
        "executable": str(payload.get("ExecutablePath") or ""),
        "command_line": str(payload.get("CommandLine") or ""),
    }


def _command_line_matches(argv: list, command_line: str) -> bool:
    if not command_line:
        return False
    if sys.platform == "win32":
        argc = ctypes.c_int()
        ctypes.windll.shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
        ctypes.windll.shell32.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
        argv_ptr = ctypes.windll.shell32.CommandLineToArgvW(command_line, ctypes.byref(argc))
        if not argv_ptr:
            return False
        try:
            parsed = [argv_ptr[index] for index in range(argc.value)]
        finally:
            ctypes.windll.kernel32.LocalFree(argv_ptr)
    else:
        import shlex

        try:
            parsed = shlex.split(command_line)
        except ValueError:
            return False
    expected = [str(item) for item in argv]
    if len(expected) != len(parsed):
        return False
    if expected:
        if os.path.normcase(str(Path(expected[0]).resolve())) != os.path.normcase(str(Path(parsed[0]).resolve())):
            return False
    return expected[1:] == parsed[1:]


def _read_processes(root: Path) -> dict:
    paths = _desktop_paths(root)
    process_dir = Path(paths["process_dir"])
    managed = []
    process_identity_cache: dict[int, dict] = {}
    try:
        trusted_server_ids = _trusted_server_instance_ids(root)
        server_registry_error = ""
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        trusted_server_ids = set()
        server_registry_error = str(exc)
    for path in sorted(process_dir.glob("*.json")):
        if path.name == "server-instances.json":
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if server_registry_error:
                raise ValueError(f"server instance registry invalid: {server_registry_error}")
            if payload.get("schema_version") != 1:
                raise ValueError("managed process schema_version must be 1")
            if payload.get("checksum") != _checksum_payload(payload):
                raise ValueError("managed process checksum mismatch")
            process_id = str(payload.get("process_id") or path.stem)
            pid = int(payload.get("pid") or 0)
            owner = str(payload.get("owner") or "")
            run_root = str(payload.get("run_root") or "")
            lifecycle_state = str(payload.get("lifecycle_state") or "")
            executable = str(payload.get("executable") or "")
            argv = payload.get("argv") or []
            if not process_id or not owner or not run_root or not lifecycle_state:
                raise ValueError("managed process missing process_id, owner, run_root, or lifecycle_state")
            if Path(run_root).resolve() != root.resolve():
                raise ValueError("managed process run_root mismatch")
            if not isinstance(argv, list) or payload.get("command_hash") != _normalized_command_hash(argv):
                raise ValueError("managed process command_hash mismatch")
            server_instance_id = str(payload.get("server_instance_id") or "")
            if not server_instance_id or not payload.get("last_seen"):
                raise ValueError("managed process missing server_instance_id or last_seen")
            if server_instance_id not in trusted_server_ids:
                raise ValueError("managed process server_instance_id is not trusted for this run_root")
            if lifecycle_state == "exited" and (not payload.get("ended_at") or payload.get("exit_code") is None):
                raise ValueError("exited process missing ended_at or exit_code")
            alive = _pid_alive(pid)
            if pid not in process_identity_cache:
                process_identity_cache[pid] = _os_process_identity(pid)
            os_identity = process_identity_cache[pid]
            os_command_line = os_identity["command_line"]
            os_executable = os_identity["executable"]
            os_command_line_matches = True
            os_executable_matches = True
            if alive:
                os_command_line_matches = _command_line_matches(argv, os_command_line)
                os_executable_matches = bool(os_executable) and (
                    not executable or Path(os_executable).resolve() == Path(executable).resolve()
                )
            last_seen_ts = _parse_iso_timestamp(str(payload.get("last_seen") or ""))
            heartbeat_age_seconds = time.time() - last_seen_ts if last_seen_ts is not None else None
            heartbeat_fresh = heartbeat_age_seconds is not None and heartbeat_age_seconds <= PROCESS_HEARTBEAT_STALE_SECONDS
            identity_matches = not alive or (os_command_line_matches and os_executable_matches)
            identity_validation_state = "verified"
            identity_validation_reason = ""
            if alive and (not os_command_line or not os_executable):
                identity_validation_state = "unverified"
                identity_validation_reason = "OS process identity unavailable"
            elif lifecycle_state == "exited" and alive:
                identity_validation_state = "mismatch"
                identity_validation_reason = "process record says exited while PID is alive"
            elif not identity_matches:
                identity_validation_state = "mismatch"
                identity_validation_reason = "process executable or command line mismatch"
            elif lifecycle_state == "running" and not heartbeat_fresh:
                identity_validation_state = "not_applicable"
                identity_validation_reason = "process heartbeat is stale"
            elif lifecycle_state == "running" and not alive:
                identity_validation_state = "not_applicable"
                identity_validation_reason = "process PID is not alive"
            if lifecycle_state == "exited" and alive:
                status = "identity_mismatch"
            elif lifecycle_state == "exited":
                status = "exited"
            elif identity_validation_state == "unverified":
                status = "running" if alive and heartbeat_fresh else "stale"
            elif not identity_matches:
                status = "identity_mismatch"
            elif not heartbeat_fresh:
                status = "stale"
            elif alive:
                status = "running"
            else:
                status = "stale"
            managed.append(
                {
                    **payload,
                    "process_id": process_id,
                    "pid": pid,
                    "owner": owner,
                    "pid_alive": alive,
                    "os_executable": os_executable,
                    "os_executable_matches": os_executable_matches,
                    "os_command_line": os_command_line,
                    "os_command_line_matches": os_command_line_matches,
                    "server_instance_trusted": server_instance_id in trusted_server_ids,
                    "heartbeat_age_seconds": heartbeat_age_seconds,
                    "heartbeat_fresh": heartbeat_fresh,
                    "identity_validation_state": identity_validation_state,
                    "identity_validation_reason": identity_validation_reason,
                    "status": status,
                    "source_store": "desktop_process_registry",
                    "path": str(path.resolve()),
                }
            )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            managed.append(
                {
                    "process_id": path.stem,
                    "status": "invalid",
                    "path": str(path.resolve()),
                    "error": str(exc),
                    "identity_validation_state": "invalid",
                    "identity_validation_reason": str(exc),
                }
            )
    current = {
        "process_id": "app-server",
        "pid": os.getpid(),
        "owner": "agent_workflow_desktop",
        "status": "running",
        "managed_by": "agent_workflow_app_server",
        "pid_alive": True,
        "source_store": "runtime_process",
    }
    return {"process_dir": str(process_dir), "current": current, "managed": managed, "count": len(managed) + 1}


def _read_scheduler(root: Path) -> dict:
    scheduler_dir = root / "_scheduler"
    queue = FilePersistentTaskQueue(root)
    queue_records: list[dict] = []
    queue_error = ""
    now = time.time()
    tasks_by_id = {task.task_id: task for task in FileTaskStore(root).list()}
    try:
        trusted_server_ids = _trusted_server_instance_ids(root)
    except Exception:
        trusted_server_ids = set()
    try:
        for record in queue.list_records():
            item = record.to_dict()
            item["source_store"] = "FilePersistentTaskQueue"
            item["source_ref"] = str(queue.queue_path.resolve())
            task = tasks_by_id.get(record.task_id)
            if task is not None:
                item["task_status"] = task.status.value
                item["current_stage"] = task.current_stage
                item["title"] = str(task.metadata.get("title") or task.task_id)
                item["task_source_store"] = "FileTaskStore"
                item["task_source_ref"] = str((root / record.task_id / "task.json").resolve())
            else:
                item["task_status"] = ""
                item["current_stage"] = ""
                item["title"] = ""
                item["task_source_store"] = ""
                item["task_source_ref"] = ""
            lease_remaining = max(0.0, float(record.lease_expires_at or 0.0) - now)
            if record.status == "running" and lease_remaining > 0:
                lease_state = "active"
            elif record.status == "running":
                lease_state = "expired"
            elif record.lease_owner:
                lease_state = "released"
            else:
                lease_state = "none"
            item["lease_state"] = lease_state
            item["lease_seconds_remaining"] = round(lease_remaining, 3)
            item["worker_id"] = record.lease_owner
            metadata = record.metadata if isinstance(record.metadata, dict) else {}
            item["worker_instance_id"] = str(metadata.get("worker_instance_id") or "")
            item["attempt_id"] = str(metadata.get("attempt_id") or "")
            queue_records.append(item)
    except Exception as exc:
        queue_error = str(exc)

    child_registry_path = scheduler_dir / "child-process-registry.json"
    child_processes: list[dict] = []
    process_identity_cache: dict[int, dict] = {}
    child_registry_error = ""
    if child_registry_path.exists():
        try:
            expected_root = str(root.resolve())
            payload = json.loads(child_registry_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("child process registry payload must be an object")
            if payload.get("schema_version") != "1.0":
                raise ValueError("child process registry schema_version must be 1.0")
            registry_root = str(payload.get("run_root") or "")
            if not registry_root or str(Path(registry_root).resolve()) != expected_root:
                raise ValueError("child process registry run_root mismatch")
            records = payload.get("records")
            if not isinstance(records, list):
                raise ValueError("child process registry records must be a list")
            if str(payload.get("checksum") or "") != _registry_checksum(payload):
                raise ValueError("child process registry checksum mismatch")
            for item in records:
                if not isinstance(item, dict):
                    continue
                child = {
                    **dict(item),
                    "source_store": "child_process_registry",
                    "source_ref": str(child_registry_path.resolve()),
                }
                validation_errors: list[str] = []
                for field in (
                    "schema_version",
                    "task_id",
                    "worker_id",
                    "worker_instance_id",
                    "attempt_id",
                    "pid",
                    "run_root",
                    "server_instance_id",
                    "executable",
                    "argv",
                    "command_hash",
                    "lease_generation",
                    "queue_generation",
                    "started_at",
                    "heartbeat_at",
                    "lifecycle_state",
                    "checksum",
                ):
                    if child.get(field) in (None, ""):
                        validation_errors.append(f"{field}_missing")
                if child.get("schema_version") != "1.0":
                    validation_errors.append("schema_version_mismatch")
                if str(child.get("server_instance_id") or "") not in trusted_server_ids:
                    validation_errors.append("server_instance_untrusted")
                argv = child.get("argv")
                if not isinstance(argv, list):
                    validation_errors.append("argv_invalid")
                    argv = []
                elif str(child.get("command_hash") or "") != _command_hash(argv):
                    validation_errors.append("command_hash_mismatch")
                record_root = str(child.get("run_root") or "")
                if record_root:
                    try:
                        if str(Path(record_root).resolve()) != expected_root:
                            validation_errors.append("run_root_mismatch")
                    except OSError:
                        validation_errors.append("run_root_invalid")
                lifecycle_state = str(child.get("lifecycle_state") or child.get("status") or "")
                terminal_state = lifecycle_state in {"completed", "crashed", "exited", "terminated", "termination_failed"}
                heartbeat_at = str(child.get("heartbeat_at") or "")
                if heartbeat_at:
                    heartbeat_ts = _parse_iso_timestamp(heartbeat_at)
                    if heartbeat_ts is None:
                        validation_errors.append("heartbeat_invalid")
                    elif not terminal_state and time.time() - heartbeat_ts > 300:
                        validation_errors.append("heartbeat_expired")
                pid = int(child.get("pid") or 0)
                child["pid_alive"] = _pid_alive(pid)
                if lifecycle_state == "running" and not child["pid_alive"]:
                    validation_errors.append("pid_not_alive")
                if terminal_state and (not child.get("ended_at") or child.get("exit_reason") in (None, "")):
                    validation_errors.append("terminal_metadata_missing")
                if pid not in process_identity_cache:
                    process_identity_cache[pid] = _os_process_identity(pid)
                os_identity = process_identity_cache[pid]
                child["os_executable"] = os_identity.get("executable", "")
                child["os_command_line"] = os_identity.get("command_line", "")
                os_command_matches = True
                os_executable_matches = True
                if child["pid_alive"]:
                    os_command_matches = _command_line_matches(argv, child["os_command_line"])
                    executable = str(child.get("executable") or "")
                    os_executable_matches = bool(child["os_executable"]) and (
                        not executable or Path(child["os_executable"]).resolve() == Path(executable).resolve()
                    )
                child["os_command_line_matches"] = os_command_matches
                child["os_executable_matches"] = os_executable_matches
                if lifecycle_state == "running" and child["pid_alive"] and (not os_command_matches or not os_executable_matches):
                    validation_errors.append("os_identity_mismatch")
                expected_checksum = child.get("checksum")
                if expected_checksum:
                    checksum_payload = {
                        key: value
                        for key, value in child.items()
                        if key
                        not in {
                            "source_store",
                            "source_ref",
                            "validation_state",
                            "validation_errors",
                            "active",
                            "pid_alive",
                            "os_executable",
                            "os_command_line",
                            "os_command_line_matches",
                            "os_executable_matches",
                        }
                    }
                    actual_checksum = _registry_checksum(checksum_payload)
                    if str(expected_checksum) != actual_checksum:
                        validation_errors.append("checksum_mismatch")
                status = lifecycle_state
                child["validation_state"] = "invalid" if validation_errors else "verified"
                child["validation_errors"] = validation_errors
                child["active"] = lifecycle_state == "running" and not validation_errors
                if validation_errors and status == "running":
                    child["status"] = "invalid"
                child_processes.append(child)
        except (OSError, json.JSONDecodeError) as exc:
            child_registry_error = str(exc)
        except ValueError as exc:
            child_registry_error = str(exc)

    scheduler_events: list[dict] = []
    for task_id in sorted(tasks_by_id):
        for event in FileEventStore(root).list(task_id):
            metadata = event.metadata if isinstance(event.metadata, dict) else {}
            event_type = event.event_type
            if (
                "scheduler" in event_type
                or "worker" in event_type
                or "lease" in event_type
                or metadata.get("worker_id")
                or metadata.get("lease_owner")
            ):
                scheduler_events.append(
                    {
                        "task_id": event.task_id,
                        "event_id": event.event_id,
                        "event_type": event_type,
                        "stage_id": event.stage_id,
                        "message": event.message,
                        "created_at": event.created_at,
                        "worker_id": str(metadata.get("worker_id") or ""),
                        "lease_owner": str(metadata.get("lease_owner") or ""),
                        "lease_generation": metadata.get("lease_generation", ""),
                        "queue_generation": metadata.get("queue_generation", ""),
                        "source_store": "FileEventStore",
                        "source_ref": str((root / event.task_id / "events" / "events.jsonl").resolve()),
                    }
                )
    scheduler_events.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("event_id") or "")))
    verified_child_workers = {
        (
            str(item.get("task_id") or ""),
            str(item.get("worker_id") or ""),
            str(item.get("worker_instance_id") or ""),
            str(item.get("attempt_id") or ""),
            int(item.get("lease_generation") or 0),
            int(item.get("queue_generation") or 0),
        )
        for item in child_processes
        if item.get("active") is True and item.get("validation_state") == "verified"
    }
    active_workers = sorted(
        {
            str(item.get("lease_owner") or "")
            for item in queue_records
            if item.get("status") == "running"
            and item.get("lease_owner")
            and (
                str(item.get("task_id") or ""),
                str(item.get("lease_owner") or ""),
                str(item.get("worker_instance_id") or ""),
                str(item.get("attempt_id") or ""),
                int(item.get("lease_generation") or 0),
                int(item.get("generation") or 0),
            )
            in verified_child_workers
        }
    )
    orphaned_leases = [
        {
            "task_id": str(item.get("task_id") or ""),
            "lease_owner": str(item.get("lease_owner") or ""),
            "lease_state": str(item.get("lease_state") or ""),
            "reason": "active_lease_without_verified_child_process_identity_match",
        }
        for item in queue_records
        if item.get("status") == "running"
        and item.get("lease_owner")
        and (
            str(item.get("task_id") or ""),
            str(item.get("lease_owner") or ""),
            str(item.get("worker_instance_id") or ""),
            str(item.get("attempt_id") or ""),
            int(item.get("lease_generation") or 0),
            int(item.get("generation") or 0),
        )
        not in verified_child_workers
    ]
    return {
        "scheduler_dir": str(scheduler_dir.resolve()),
        "queue_path": str(queue.queue_path.resolve()),
        "queue_records": queue_records,
        "queue_count": len(queue_records),
        "queue_error": queue_error,
        "queue_repair_required": bool(queue_error),
        "queue_recovery": queue.last_recovery_status or {},
        "active_workers": active_workers,
        "active_worker_count": len(active_workers),
        "orphaned_leases": orphaned_leases,
        "orphaned_lease_count": len(orphaned_leases),
        "child_process_registry": str(child_registry_path.resolve()),
        "child_processes": child_processes,
        "child_process_count": len(child_processes),
        "child_registry_error": child_registry_error,
        "scheduler_events": scheduler_events[-50:],
        "scheduler_event_count": len(scheduler_events),
    }


def _desktop_stage_label(stage: str) -> str:
    labels = {
        "desktop_conversation_agent": "正在分析项目",
        "desktop_workspace_approval": "等待工作区审批",
        "workspace_write": "正在应用工作区变更",
        "local_validation": "正在执行测试",
        "result_delivery": "正在整理结果",
    }
    return labels.get(str(stage or ""), str(stage or "准备开始").replace("_", " "))


def _human_task_text(value: object, *, limit: int = 1200) -> str:
    """Normalize persisted user text without exposing the internal model prompt."""
    text = str(value or "").strip()
    text = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t")
    return text[:limit]


def _task_project_name(task: TaskSession, root: Path) -> tuple[str, str]:
    metadata = task.metadata
    project_id = str(
        metadata.get("project_id")
        or (metadata.get("task_context") or {}).get("project_id")
        or ""
    ).strip()
    workspace = str(metadata.get("cwd") or metadata.get("workspace_root") or "").strip()
    try:
        projects = FileProjectRegistry(Path(_desktop_paths(root)["project_registry"])).load()
    except (OSError, ValueError, json.JSONDecodeError):
        projects = []
    selected = next((item for item in projects if item.project_id == project_id), None)
    if selected is None and workspace:
        try:
            workspace_path = Path(workspace).resolve()
            selected = next(
                (
                    item
                    for item in projects
                    for candidate in item.workspaces
                    if Path(candidate.root).resolve() == workspace_path
                ),
                None,
            )
        except OSError:
            selected = None
    if selected is not None:
        return selected.project_id, selected.name or selected.project_id
    return project_id, project_id


def _task_to_summary(
    task: TaskSession,
    root: Path,
    *,
    queue_status: str | None = None,
    fast: bool = False,
) -> dict:
    artifact_repair = _read_artifact_repair_state(root, task.task_id)
    resume_repair = _read_resume_repair_state(root, task.task_id)
    if fast:
        artifact_dir = root / task.task_id / "artifacts"
        event_path = root / task.task_id / "events" / "events.jsonl"
        artifact_count = sum(1 for path in artifact_dir.glob("*.json")) if artifact_dir.exists() else 0
        # Preserve repair visibility without deserializing every artifact in the fast list path.
        try:
            if FileArtifactStore(root)._has_pending_transaction(task.task_id):
                artifact_repair = _read_artifact_repair_state(root, task.task_id)
        except (OSError, json.JSONDecodeError, ArtifactStoreError):
            artifact_repair = _read_artifact_repair_state(root, task.task_id)
        try:
            with event_path.open("rb") as stream:
                event_count = sum(1 for _ in stream)
        except OSError:
            event_count = 0
        approval = {"state": "absent"}
    else:
        try:
            artifacts = FileArtifactStore(root).list_artifacts(task.task_id)
        except ArtifactStoreError:
            artifacts = []
            artifact_repair = _read_artifact_repair_state(root, task.task_id)
        events = FileEventStore(root).list(task.task_id)
        artifact_count = len(artifacts)
        event_count = len(events)
        approval = _approval_state([artifact.to_dict() for artifact in artifacts], [])
    repair_required = artifact_repair["state"] != "absent" or resume_repair["state"] != "absent"
    lifecycle_state = str(task.metadata.get("desktop_lifecycle_state") or "")
    if queue_status is None:
        queue_record = next(
            (
                record
                for record in FilePersistentTaskQueue(root).list_records()
                if record.task_id == task.task_id
            ),
            None,
        )
        queue_status = queue_record.status if queue_record is not None else ""
    user_goal = _human_task_text(
        task.metadata.get("current_user_message")
        or task.metadata.get("user_goal")
        or task.metadata.get("user_message")
        or task.metadata.get("model_input")
        or ""
    )
    if user_goal.startswith("Agent Workflow Desktop conversation turn."):
        user_goal = ""
    display_title = _human_task_text(
        task.metadata.get("display_title")
        or task.metadata.get("current_user_message")
        or task.metadata.get("title")
        or task.task_id,
        limit=180,
    )
    project_id, project_name = _task_project_name(task, root)
    assistant_message = _human_task_text(task.metadata.get("assistant_message"), limit=1600)
    changed_files = task.metadata.get("changed_files")
    display_stage = str(task.metadata.get("agent_loop_stage") or "") if task.metadata.get("agent_loop_enabled") else task.current_stage
    return {
        "task_id": task.task_id,
        "title": display_title[:180],
        "summary": user_goal or display_title,
        "user_goal": user_goal,
        "execution_mode": str(task.metadata.get("task_mode") or task.metadata.get("mode") or "readonly"),
        "result_summary": _human_task_text(task.metadata.get("result_summary") or assistant_message),
        "project_id": project_id,
        "project_name": str(task.metadata.get("project_name") or project_name),
        "changed_file_count": len(changed_files) if isinstance(changed_files, list) else 0,
        "status": lifecycle_state
        if lifecycle_state in {"cancelled", "stopped"}
        else task.status.value,
        "lifecycle_state": lifecycle_state,
        "queue_status": queue_status,
        "current_stage": _desktop_stage_label(display_stage),
        "artifact_count": artifact_count,
        "event_count": event_count,
        "artifact_repair_state": artifact_repair["state"],
        "resume_repair_state": resume_repair["state"],
        "repair_required": repair_required,
        "repair_reason": artifact_repair.get("reason") or resume_repair.get("reason", ""),
        "repair_source": artifact_repair.get("source") or resume_repair.get("source", ""),
        "approval_state": approval["state"],
        "approval_decision": approval.get("decision", ""),
        "agent_loop_enabled": bool(task.metadata.get("agent_loop_enabled", False)),
        "agent_loop_status": str(task.metadata.get("agent_loop_status") or ""),
        "agent_loop_stage": str(task.metadata.get("agent_loop_stage") or ""),
        "goal_contract_id": str(task.metadata.get("goal_contract_id") or ""),
        "goal_contract_version": int(task.metadata.get("goal_contract_version") or 0),
        "revision_round": int(task.metadata.get("revision_round") or 0),
        "total_model_calls": int(task.metadata.get("total_model_calls") or 0),
        "final_response_gate": str(task.metadata.get("final_response_gate") or ""),
        "updated_at": task.metadata.get("updated_at", ""),
        "source": "FileTaskStore",
    }


def _index_checksum(payload: dict) -> str:
    clean = dict(payload)
    clean.pop("checksum", None)
    return hashlib.sha256(json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _mark_event_index_repair_required(root: Path, reason: str) -> None:
    _atomic_write_text(
        root / EVENT_INDEX_REPAIR,
        json.dumps({"status": "desktop-event-index-repair-required", "reason": reason}, indent=2, sort_keys=True),
    )


def _load_event_index(root: Path) -> tuple[dict[str, int], int]:
    repair_path = root / EVENT_INDEX_REPAIR
    if repair_path.exists():
        raise EventIndexRepairRequired("desktop event index repair marker is present")
    path = root / EVENT_INDEX_FILE
    if not path.exists():
        return {}, 0
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("schema_version") != 1:
            raise ValueError("unsupported event index schema_version")
        if payload.get("checksum") != _index_checksum(payload):
            raise ValueError("event index checksum mismatch")
        return {str(key): int(value) for key, value in payload.get("event_seq_by_id", {}).items()}, int(payload.get("generation") or 0)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        _mark_event_index_repair_required(root, str(exc))
        raise EventIndexRepairRequired(str(exc)) from exc


def _save_event_index(root: Path, index: dict[str, int], generation: int) -> None:
    payload = {"schema_version": 1, "generation": generation, "event_seq_by_id": index}
    payload["checksum"] = _index_checksum(payload)
    _atomic_write_text(root / EVENT_INDEX_FILE, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _event_index_mtime(root: Path) -> int:
    try:
        return (root / EVENT_INDEX_FILE).stat().st_mtime_ns
    except OSError:
        return 0


def _flush_event_replay_cache(root: Path) -> None:
    """Persist a coalesced replay index before a stream request finishes."""
    with _FileLock(root / EVENT_INDEX_LOCK):
        cache_key = str(root.resolve())
        with _EVENT_REPLAY_CACHE_LOCK:
            cache = _EVENT_REPLAY_CACHES.get(cache_key)
            if cache is None:
                return
            _save_event_index(root, cache.index, cache.generation)
            cache.index_mtime_ns = _event_index_mtime(root)
            cache.last_index_persist = time.monotonic()
            cache.index_dirty = False


def _new_event_replay_cache(root: Path) -> _EventReplayCache:
    index, generation = _load_event_index(root)
    try:
        root_mtime_ns = root.stat().st_mtime_ns
    except OSError:
        root_mtime_ns = 0
    return _EventReplayCache(
        index=index,
        generation=generation,
        index_mtime_ns=_event_index_mtime(root),
        file_offsets={},
        events_by_seq=[],
        event_seqs=[],
        event_ids=set(),
        event_paths=set(),
        root_mtime_ns=root_mtime_ns,
        last_discovery=0.0,
        last_index_persist=0.0,
        index_dirty=False,
    )


def _refresh_event_replay_cache(
    root: Path, cache: _EventReplayCache
) -> _EventReplayCache:
    if (root / EVENT_INDEX_REPAIR).exists():
        raise EventIndexRepairRequired("desktop event index repair marker is present")
    current_index_mtime = _event_index_mtime(root)
    if current_index_mtime != cache.index_mtime_ns:
        cache = _new_event_replay_cache(root)

    now = time.monotonic()
    try:
        root_mtime_ns = root.stat().st_mtime_ns
    except OSError:
        root_mtime_ns = 0
    if (
        not cache.event_paths
        or root_mtime_ns != cache.root_mtime_ns
        or now - cache.last_discovery >= 1.0
    ):
        cache.event_paths.update(
            str(path)
            for path in root.glob("*/events/events.jsonl")
            if path.is_file()
        )
        cache.root_mtime_ns = root_mtime_ns
        cache.last_discovery = now

    changed = False
    events_dirty = False
    next_seq = max(cache.index.values(), default=0)
    for raw_path in sorted(cache.event_paths):
        path = Path(raw_path)
        try:
            size = path.stat().st_size
        except OSError:
            continue
        offset = cache.file_offsets.get(raw_path, 0)
        if size < offset:
            return _refresh_event_replay_cache(root, _new_event_replay_cache(root))
        if size == offset:
            continue
        with path.open("rb") as handle:
            handle.seek(offset)
            payload = handle.read()
        consumed = 0
        for raw_line in payload.splitlines(keepends=True):
            if not raw_line.endswith((b"\n", b"\r")):
                break
            consumed += len(raw_line)
            if not raw_line.strip():
                continue
            event = RunEvent.from_dict(json.loads(raw_line.decode("utf-8")))
            if event.task_id != path.parent.parent.name:
                raise ValueError(
                    f"event {event.event_id!r} belongs to {event.task_id!r}, "
                    f"not {path.parent.parent.name!r}"
                )
            if event.event_id not in cache.index:
                next_seq += 1
                cache.generation += 1
                cache.index[event.event_id] = next_seq
                changed = True
                cache.index_dirty = True
            if event.event_id not in cache.event_ids:
                cache.event_ids.add(event.event_id)
                cache.events_by_seq.append(
                    {
                        "event_seq": cache.index[event.event_id],
                        **event.to_dict(),
                    }
                )
                events_dirty = True
        cache.file_offsets[raw_path] = offset + consumed
    if changed or cache.index_dirty:
        # Keep live SSE delivery in memory and coalesce checksum/index writes. The
        # JSONL event log remains the recovery source if the process exits first.
        index_path = root / EVENT_INDEX_FILE
        persist_due = (
            not index_path.exists()
            or now - cache.last_index_persist >= EVENT_INDEX_PERSIST_INTERVAL_SECONDS
        )
        if persist_due:
            _save_event_index(root, cache.index, cache.generation)
            cache.index_mtime_ns = _event_index_mtime(root)
            cache.last_index_persist = now
            cache.index_dirty = False
    if events_dirty:
        cache.events_by_seq.sort(key=lambda item: int(item["event_seq"]))
        if len(cache.events_by_seq) > EVENT_REPLAY_CACHE_MAX_EVENTS:
            cache.events_by_seq = cache.events_by_seq[-EVENT_REPLAY_CACHE_MAX_EVENTS:]
        cache.event_seqs = [int(item["event_seq"]) for item in cache.events_by_seq]
    return cache


def _events_from_disk_since(root: Path, cache: _EventReplayCache, since: int) -> list[dict]:
    """Recover older replay payloads without retaining the whole history in RAM."""
    items: list[dict] = []
    for raw_path in sorted(cache.event_paths):
        path = Path(raw_path)
        try:
            with path.open("rb") as handle:
                for raw_line in handle:
                    if not raw_line.strip():
                        continue
                    event = RunEvent.from_dict(json.loads(raw_line.decode("utf-8")))
                    event_seq = cache.index.get(event.event_id)
                    if event_seq is not None and int(event_seq) > since:
                        items.append({"event_seq": int(event_seq), **event.to_dict()})
        except OSError:
            continue
    items.sort(key=lambda item: int(item["event_seq"]))
    return items


def _events_since(root: Path, since: int) -> tuple[list[dict], int]:
    with _FileLock(root / EVENT_INDEX_LOCK):
        cache_key = str(root.resolve())
        with _EVENT_REPLAY_CACHE_LOCK:
            cache = _EVENT_REPLAY_CACHES.get(cache_key)
            if cache is None:
                cache = _new_event_replay_cache(root)
            cache = _refresh_event_replay_cache(root, cache)
            _EVENT_REPLAY_CACHES[cache_key] = cache
            if cache.event_seqs and since < cache.event_seqs[0] - 1:
                items = _events_from_disk_since(root, cache, since)
            else:
                start = bisect_right(cache.event_seqs, since)
                items = [dict(event) for event in cache.events_by_seq[start:]]
            return items, max(cache.index.values(), default=0)


def _read_json_file(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"state": "unreadable", "path": str(path), "error": str(exc)}


def _read_resume_repair_state(root: Path, task_id: str) -> dict:
    repair_path = root / "_scheduler" / "resume-repair-required" / f"{task_id}.json"
    summary_path = root / "_scheduler" / "resume-repair-required.json"
    repair = _read_json_file(repair_path)
    summary = _read_json_file(summary_path)
    if repair is not None:
        return {
            "state": "present",
            "source": "per-task",
            "path": str(repair_path),
            "reason": str(repair.get("reason") or ""),
            "repair": repair,
        }
    if summary is not None and str(summary.get("task_id") or "") in {task_id, "*"}:
        return {
            "state": "present",
            "source": "global",
            "path": str(summary_path),
            "reason": str(summary.get("reason") or ""),
            "repair": summary,
        }
    return {"state": "absent"}


def _read_artifact_repair_state(root: Path, task_id: str) -> dict:
    repair_path = root / task_id / "artifact-repair-required.json"
    repair = _read_json_file(repair_path)
    if repair is None:
        return {"state": "absent"}
    return {
        "state": "present",
        "source": "artifact-store",
        "path": str(repair_path),
        "reason": str(repair.get("status") or repair.get("reason") or ""),
        **repair,
    }


def _approval_state(artifacts: list[dict], artifact_details: list[dict]) -> dict:
    candidates: list[dict] = []
    generation_by_id = {
        str(item.get("artifact", {}).get("artifact_id") or ""): int((item.get("manifest") or {}).get("generation") or 0)
        for item in artifact_details
    }
    for artifact in artifacts:
        schema = str(artifact.get("schema") or "")
        if schema not in {"approval_request", "approval_decision", "human_approval_record"}:
            continue
        content = artifact.get("content") or {}
        artifact_id = str(artifact.get("artifact_id") or "")
        raw_decision = str(content.get("decision") or content.get("status") or content.get("state") or "").upper()
        if schema == "approval_request" and raw_decision not in {"APPROVED", "REJECTED", "DENIED"}:
            state = "pending"
            decision = "PENDING"
        elif raw_decision in {"APPROVED", "APPROVE"}:
            state = "approved"
            decision = "APPROVED"
        elif raw_decision in {"REJECTED", "DENIED", "REJECT"}:
            state = "rejected"
            decision = "REJECTED"
        elif raw_decision:
            state = raw_decision.lower()
            decision = raw_decision
        else:
            state = "pending"
            decision = "PENDING"
        candidates.append(
            {
                "state": state,
                "decision": decision,
                "source_artifact_id": artifact_id,
                "approval_id": str(content.get("approval_id") or ""),
                "authorization_id": str(content.get("authorization_id") or ""),
                "authorization_state": str(content.get("authorization_state") or content.get("auth_state") or ""),
                "schema": schema,
                "generation": generation_by_id.get(artifact_id, 0),
            }
        )
    if not candidates:
        return {
            "state": "absent",
            "decision": "",
            "source_artifact_id": "",
            "approval_id": "",
            "authorization_id": "",
            "authorization_state": "",
            "artifact_ids": [],
        }
    latest = sorted(candidates, key=lambda item: (int(item.get("generation") or 0), item["source_artifact_id"]))[-1]
    latest["artifact_ids"] = [item["source_artifact_id"] for item in candidates]
    latest["selection_rule"] = "highest manifest generation, then artifact_id"
    return latest


def _read_task_detail(root: Path, task_id: str) -> dict:
    store = FileTaskStore(root)
    task = store.load(task_id)
    artifact_store = FileArtifactStore(root)
    artifact_repair = _read_artifact_repair_state(root, task_id)
    artifact_read_error = None
    try:
        artifacts = [artifact.to_dict() for artifact in artifact_store.list_artifacts(task_id)]
    except ArtifactStoreError as exc:
        artifacts = []
        artifact_read_error = str(exc)
        artifact_repair = _read_artifact_repair_state(root, task_id)
        if artifact_repair["state"] == "absent":
            artifact_repair = {"state": "present", "source": "artifact-store", "reason": str(exc)}
    artifact_details = []
    for artifact in artifacts:
        artifact_id = artifact["artifact_id"]
        receipt = None
        manifest = None
        read_error = None
        try:
            receipt = artifact_store.read_receipt(task_id, artifact_id)
            manifest = artifact_store.latest_manifest_entry(task_id, artifact_id)
        except (OSError, json.JSONDecodeError, ArtifactStoreError) as exc:
            read_error = str(exc)
        artifact_details.append({"artifact": artifact, "receipt": receipt, "manifest": manifest, "read_error": read_error})
    try:
        checkpoint = FileCheckpointStore(root).load(task_id).to_dict()
    except CheckpointNotFound:
        checkpoint = None
    events = [event.to_dict() for event in FileEventStore(root).list(task_id)]
    return {
        "task": task.to_dict(),
        "summary": _task_to_summary(task, root),
        "checkpoint": checkpoint,
        "artifacts": artifacts,
        "artifact_details": artifact_details,
        "events": events,
        "approval": _approval_state(artifacts, artifact_details),
        "artifact_repair": artifact_repair,
        "artifact_read_error": artifact_read_error,
        "resume_repair": _read_resume_repair_state(root, task_id),
    }


def _parse_int(value: str, *, name: str) -> tuple[int | None, dict | None]:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None, error_envelope("INVALID_CURSOR", f"{name} must be an integer", status=400)
    if parsed < 0:
        return None, error_envelope("INVALID_CURSOR", f"{name} must be >= 0", status=400)
    return parsed, None


def _parse_timeout(value: str) -> tuple[float | None, dict | None]:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None, error_envelope("INVALID_ARGUMENT", "timeout must be a number", status=400)
    if parsed <= 0:
        return None, error_envelope("INVALID_ARGUMENT", "timeout must be > 0", status=400)
    return max(0.1, min(parsed, 300.0)), None


def create_demo_task(root: Path, *, task_id: str = "desktop-demo-task") -> TaskSession:
    root = Path(root)
    store = FileTaskStore(root)
    if store.exists(task_id):
        return store.load(task_id)
    task = TaskSession(
        task_id=task_id,
        current_stage="desktop_phase1_demo",
        status=TaskStatus.PENDING,
        metadata={
            "title": "Desktop Phase 1 real persisted task",
            "created_by": "agent_workflow_desktop_app_server",
            "storage": "FileTaskStore",
        },
    )
    store.create(task)
    FileEventStore(root).append(
        RunEvent(
            task_id=task_id,
            stage_id="desktop_phase1_demo",
            stage_run_id="seed-demo-task",
            event_type="task_seeded",
            message="Desktop Phase 1 demo task persisted in SDK task store.",
            lifecycle_source="desktop_app_server",
        )
    )
    return task


class AgentWorkflowAppHandler(BaseHTTPRequestHandler):
    server_version = "AgentWorkflowAppServer/0.1"

    @property
    def config(self) -> AppServerConfig:
        return self.server.config  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        request_id = query.get("request_id", [""])[0]
        protocol_version = query.get("protocol_version", [PROTOCOL_VERSION])[0] or PROTOCOL_VERSION
        if protocol_version != PROTOCOL_VERSION:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                error_envelope(
                    "PROTOCOL_VERSION_MISMATCH",
                    f"expected {PROTOCOL_VERSION}, got {protocol_version}",
                    status=400,
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/health":
            paths = _desktop_paths(self.config.run_root)
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "health",
                    {
                        "status": "ok",
                        "server_name": "agent_workflow_app_server",
                        "protocol_version": PROTOCOL_VERSION,
                        "run_root": str(self.config.run_root.resolve()),
                        "readonly": self.config.readonly,
                        "bind_host": self.config.host,
                        "loopback_only": True,
                        "desktop_paths": paths,
                    },
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/desktop/paths":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope("desktop.paths", _desktop_paths(self.config.run_root), request_id=request_id),
            )
            return
        if parsed.path == "/api/desktop/lifecycle":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "desktop.lifecycle",
                    DesktopControlService(self.config.run_root).lifecycle(),
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/projects":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "project.list",
                    DesktopControlService(self.config.run_root).projects(),
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/settings":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "settings.detail",
                    DesktopControlService(self.config.run_root).settings(),
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/search":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "search.results",
                    DesktopControlService(self.config.run_root).search(
                        query.get("q", [""])[0]
                    ),
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/terminals":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "terminal.list",
                    DesktopControlService(self.config.run_root).terminals(),
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/approvals":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "approval.list",
                    DesktopControlService(self.config.run_root).approvals(),
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/sessions":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope("session.list", _read_sessions(self.config.run_root), request_id=request_id),
            )
            return
        if parsed.path == "/api/conversations":
            limit, error = _parse_int(
                query.get("limit", ["200"])[0] or "200", name="limit"
            )
            if error is not None:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {**error, "request_id": request_id or error["request_id"]},
                )
                return
            assert limit is not None
            cursor, error = _parse_int(
                query.get("cursor", ["0"])[0] or "0", name="cursor"
            )
            if error is not None:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {**error, "request_id": request_id or error["request_id"]},
                )
                return
            assert cursor is not None
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "conversation.list",
                    _read_conversations(
                        self.config.run_root,
                        limit=max(1, min(limit, 500)),
                        cursor=max(0, cursor),
                    ),
                    request_id=request_id,
                ),
            )
            return
        if parsed.path.startswith("/api/conversations/"):
            conversation_id = parsed.path.removeprefix("/api/conversations/").strip("/")
            if conversation_id.endswith("/messages"):
                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, error_envelope("METHOD_NOT_ALLOWED", "use POST for messages", status=405, request_id=request_id))
                return
            message_limit, error = _parse_int(
                query.get("message_limit", ["200"])[0] or "200",
                name="message_limit",
            )
            if error is not None:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {**error, "request_id": request_id or error["request_id"]},
                )
                return
            assert message_limit is not None
            before_sequence = None
            after_sequence = None
            if query.get("before"):
                before_sequence, error = _parse_int(
                    query["before"][0], name="before"
                )
                if error is not None:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {**error, "request_id": request_id or error["request_id"]},
                    )
                    return
            if query.get("after"):
                after_sequence, error = _parse_int(
                    query["after"][0], name="after"
                )
                if error is not None:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {**error, "request_id": request_id or error["request_id"]},
                    )
                    return
            if before_sequence is not None and after_sequence is not None:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    error_envelope(
                        "INVALID_ARGUMENT",
                        "before and after are mutually exclusive",
                        status=400,
                        request_id=request_id,
                    ),
                )
                return
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "conversation.detail",
                    _read_conversation_detail(
                        self.config.run_root,
                        conversation_id,
                        message_limit=max(1, min(message_limit, 500)),
                        before_sequence=before_sequence,
                        after_sequence=after_sequence,
                    ),
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/processes":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope("process.list", _read_processes(self.config.run_root), request_id=request_id),
            )
            return
        if parsed.path == "/api/scheduler":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope("scheduler.snapshot", _read_scheduler(self.config.run_root), request_id=request_id),
            )
            return
        if parsed.path == "/api/protocol":
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    "protocol.describe",
                    {
                        "event_cursor": {
                            "type": "append_only_event_seq",
                            "replay": "events with event_seq > since are delivered in ascending event_seq order",
                            "duplicate_suppression": "event_id maps to one permanent event_seq",
                        },
                        "approval_envelopes": {
                            "approval_requested": {
                                "kind": "approval.requested",
                                "required_fields": ["task_id", "request_id", "approval_id", "reason"],
                            },
                            "approval_resolved": {
                                "kind": "approval.resolved",
                                "required_fields": ["task_id", "request_id", "approval_id", "decision"],
                            },
                        },
                    },
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/tasks":
            queue_by_task = {
                record.task_id: record.status
                for record in FilePersistentTaskQueue(
                    self.config.run_root
                ).list_records()
            }
            tasks = [
                _task_to_summary(
                    task,
                    self.config.run_root,
                    queue_status=queue_by_task.get(task.task_id, ""),
                    fast=True,
                )
                for task in FileTaskStore(self.config.run_root).list()
            ]
            self._send_json(HTTPStatus.OK, ok_envelope("task.list", {"tasks": tasks, "count": len(tasks)}, request_id=request_id))
            return
        if parsed.path.startswith("/api/tasks/"):
            task_id = parsed.path.removeprefix("/api/tasks/").strip("/")
            if task_id.endswith("/files/content"):
                task_id = task_id.removesuffix("/files/content").strip("/")
                raw_path = query.get("path", [""])[0]
                offset, offset_error = _parse_int(query.get("offset", ["0"])[0] or "0", name="offset")
                limit, limit_error = _parse_int(query.get("limit", ["200000"])[0] or "200000", name="limit")
                if offset_error is not None or limit_error is not None:
                    self._send_json(HTTPStatus.BAD_REQUEST, offset_error or limit_error or {})
                    return
                try:
                    payload = DesktopControlService(
                        self.config.run_root
                    ).task_file_content(task_id, raw_path, offset=offset or 0, limit=limit or 200000)
                except DesktopControlError as exc:
                    self._send_json(
                        HTTPStatus(exc.status),
                        error_envelope(exc.code, str(exc), status=exc.status, request_id=request_id),
                    )
                    return
                self._send_json(HTTPStatus.OK, ok_envelope("task.file_content", payload, request_id=request_id))
                return
            if task_id.endswith("/artifacts/content"):
                task_id = task_id.removesuffix("/artifacts/content").strip("/")
                artifact_id = query.get("artifact_id", [""])[0]
                try:
                    payload = DesktopControlService(
                        self.config.run_root
                    ).task_artifact_content(task_id, artifact_id)
                except DesktopControlError as exc:
                    self._send_json(
                        HTTPStatus(exc.status),
                        error_envelope(exc.code, str(exc), status=exc.status, request_id=request_id),
                    )
                    return
                self._send_json(HTTPStatus.OK, ok_envelope("task.artifact_content", payload, request_id=request_id))
                return
            if task_id.endswith("/files"):
                task_id = task_id.removesuffix("/files").strip("/")
                try:
                    payload = DesktopControlService(
                        self.config.run_root
                    ).task_files(task_id, summary=query.get("mode", [""])[0] == "summary")
                except DesktopControlError as exc:
                    self._send_json(
                        HTTPStatus(exc.status),
                        error_envelope(
                            exc.code,
                            str(exc),
                            status=exc.status,
                            request_id=request_id,
                        ),
                    )
                    return
                self._send_json(
                    HTTPStatus.OK,
                    ok_envelope(
                        "task.files", payload, request_id=request_id
                    ),
                )
                return
            store = FileTaskStore(self.config.run_root)
            if not store.exists(task_id):
                self._send_json(HTTPStatus.NOT_FOUND, error_envelope("TASK_NOT_FOUND", task_id, status=404, request_id=request_id))
                return
            self._send_json(
                HTTPStatus.OK,
                ok_envelope("task.detail", _read_task_detail(self.config.run_root, task_id), request_id=request_id),
            )
            return
        if parsed.path == "/api/events":
            since, error = _parse_int(query.get("since", ["0"])[0] or "0", name="since")
            if error is not None:
                self._send_json(HTTPStatus.BAD_REQUEST, {**error, "request_id": request_id or error["request_id"]})
                return
            try:
                items, seq = _events_since(self.config.run_root, since)
            except EventIndexRepairRequired as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, error_envelope("DESKTOP_EVENT_INDEX_REPAIR_REQUIRED", str(exc), status=500, request_id=request_id))
                return
            self._send_json(HTTPStatus.OK, ok_envelope("event.replay", {"events": items, "next_since": seq}, request_id=request_id))
            return
        if parsed.path == "/api/events/stream":
            raw_since = query.get("since", ["latest"])[0] or "latest"
            since: int | None
            if raw_since == "latest":
                since = None
            else:
                since, error = _parse_int(raw_since, name="since")
                if error is not None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {**error, "request_id": request_id or error["request_id"]})
                    return
            timeout_seconds, error = _parse_timeout(query.get("timeout", ["30"])[0] or "30")
            if error is not None:
                self._send_json(HTTPStatus.BAD_REQUEST, {**error, "request_id": request_id or error["request_id"]})
                return
            try:
                if since is None:
                    # A new UI session already loads current conversations, tasks, and
                    # detail over HTTP. Start live updates at the connection snapshot
                    # instead of replaying the entire historical event log.
                    _, since = _events_since(self.config.run_root, 2**63 - 1)
                self._send_sse_stream(since=since, timeout_seconds=timeout_seconds)
            except EventIndexRepairRequired:
                return
            finally:
                _flush_event_replay_cache(self.config.run_root)
            return
        self._send_json(HTTPStatus.NOT_FOUND, error_envelope("NOT_FOUND", parsed.path, status=404, request_id=request_id))

    def do_OPTIONS(self) -> None:
        if not self._allowed_ui_origin():
            self.send_response(HTTPStatus.FORBIDDEN)
            self.end_headers()
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_ui_cors_headers()
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        request_id = query.get("request_id", [""])[0]
        if not self._is_json_post():
            self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, error_envelope("UNSUPPORTED_MEDIA_TYPE", "expected application/json", status=415, request_id=request_id))
            return
        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, error_envelope("INVALID_JSON", str(exc), status=400, request_id=request_id))
            return
        if parsed.path == "/api/conversations":
            conversation_id = _safe_conversation_id(str(body.get("conversation_id") or ""))
            message = str(body.get("message") or "")
            idempotency_key = str(body.get("idempotency_key") or "")
            attachments = list(body.get("attachments") or [])
            task_context = dict(body.get("task_context") or {})
            try:
                detail = _create_or_continue_conversation(
                    self.config.run_root,
                    conversation_id=conversation_id,
                    message=message,
                    idempotency_key=idempotency_key,
                    attachments=attachments,
                    task_context=task_context,
                )
            except ValueError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    error_envelope(
                        "ATTACHMENT_INVALID",
                        str(exc),
                        status=400,
                        request_id=request_id,
                    ),
                )
                return
            except ConversationBackendUnavailable as exc:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, error_envelope("CONVERSATION_BACKEND_UNAVAILABLE", str(exc), status=503, request_id=request_id))
                return
            self._send_json(HTTPStatus.ACCEPTED, ok_envelope("conversation.accepted", detail, request_id=request_id))
            return
        if parsed.path == "/api/settings":
            try:
                payload = DesktopControlService(
                    self.config.run_root
                ).update_settings(dict(body.get("settings") or body))
            except DesktopControlError as exc:
                self._send_control_error(exc, request_id)
                return
            self._send_json(
                HTTPStatus.OK,
                ok_envelope("settings.updated", payload, request_id=request_id),
            )
            return
        if parsed.path == "/api/projects":
            try:
                payload = DesktopControlService(
                    self.config.run_root
                ).create_project(body)
            except DesktopControlError as exc:
                self._send_control_error(exc, request_id)
                return
            self._send_json(
                HTTPStatus.CREATED,
                ok_envelope("project.created", payload, request_id=request_id),
            )
            return
        if parsed.path.startswith("/api/projects/"):
            remainder = parsed.path.removeprefix("/api/projects/").strip("/")
            parts = remainder.split("/")
            project_id = parts[0] if parts else ""
            action = parts[1] if len(parts) > 1 else "update"
            try:
                service = DesktopControlService(self.config.run_root)
                if action == "remove":
                    payload = service.remove_project(
                        project_id, confirmed=bool(body.get("confirmed"))
                    )
                elif action == "update":
                    payload = service.update_project(project_id, body)
                else:
                    raise DesktopControlError(
                        "UNSUPPORTED_PROJECT_ACTION", action
                    )
            except DesktopControlError as exc:
                self._send_control_error(exc, request_id)
                return
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    f"project.{action}", payload, request_id=request_id
                ),
            )
            return
        if (
            parsed.path.startswith("/api/conversations/")
            and "/actions/" in parsed.path
        ):
            remainder = parsed.path.removeprefix("/api/conversations/")
            conversation_id, action = remainder.split("/actions/", 1)
            if action.strip("/") == "regenerate":
                try:
                    payload = ConversationCommandService(
                        self.config.run_root
                    ).regenerate_last_turn(
                        conversation_id,
                        idempotency_key=str(
                            body.get("idempotency_key") or uuid.uuid4().hex
                        ),
                    )
                except (ConversationBackendUnavailable, ValueError) as exc:
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        error_envelope(
                            "CONVERSATION_REGENERATE_FAILED",
                            str(exc),
                            status=409,
                            request_id=request_id,
                        ),
                    )
                    return
                self._send_json(
                    HTTPStatus.ACCEPTED,
                    ok_envelope(
                        "conversation.regenerated",
                        payload,
                        request_id=request_id,
                    ),
                )
                return
            try:
                payload = DesktopControlService(
                    self.config.run_root
                ).update_conversation(conversation_id, action.strip("/"), body)
            except DesktopControlError as exc:
                self._send_control_error(exc, request_id)
                return
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    f"conversation.{action.strip('/')}",
                    payload,
                    request_id=request_id,
                ),
            )
            return
        if parsed.path.startswith("/api/conversations/") and parsed.path.endswith("/messages"):
            conversation_id = parsed.path.removeprefix("/api/conversations/").removesuffix("/messages").strip("/")
            if not conversation_id:
                self._send_json(HTTPStatus.BAD_REQUEST, error_envelope("MISSING_CONVERSATION_ID", "conversation_id is required", status=400, request_id=request_id))
                return
            message = str(body.get("message") or "")
            idempotency_key = str(body.get("idempotency_key") or "")
            attachments = list(body.get("attachments") or [])
            task_context = dict(body.get("task_context") or {})
            if not message.strip() and not attachments:
                self._send_json(HTTPStatus.BAD_REQUEST, error_envelope("EMPTY_MESSAGE", "message is required", status=400, request_id=request_id))
                return
            try:
                detail = _create_or_continue_conversation(
                    self.config.run_root,
                    conversation_id=conversation_id,
                    message=message,
                    idempotency_key=idempotency_key,
                    attachments=attachments,
                    task_context=task_context,
                )
            except ValueError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    error_envelope(
                        "ATTACHMENT_INVALID",
                        str(exc),
                        status=400,
                        request_id=request_id,
                    ),
                )
                return
            except ConversationBackendUnavailable as exc:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, error_envelope("CONVERSATION_BACKEND_UNAVAILABLE", str(exc), status=503, request_id=request_id))
                return
            self._send_json(HTTPStatus.ACCEPTED, ok_envelope("conversation.message.accepted", detail, request_id=request_id))
            return
        if parsed.path.startswith("/api/tasks/") and "/actions/" in parsed.path:
            remainder = parsed.path.removeprefix("/api/tasks/")
            task_id, action = remainder.split("/actions/", 1)
            try:
                payload = DesktopControlService(
                    self.config.run_root
                ).task_action(task_id, action.strip("/"), body)
            except DesktopControlError as exc:
                self._send_control_error(exc, request_id)
                return
            self._send_json(
                HTTPStatus.OK,
                ok_envelope(
                    f"task.{action.strip('/')}",
                    payload,
                    request_id=request_id,
                ),
            )
            return
        if parsed.path == "/api/terminals":
            try:
                payload = DesktopControlService(
                    self.config.run_root
                ).create_terminal(body)
            except DesktopControlError as exc:
                self._send_control_error(exc, request_id)
                return
            self._send_json(
                HTTPStatus.CREATED,
                ok_envelope("terminal.created", payload, request_id=request_id),
            )
            return
        if (
            parsed.path.startswith("/api/terminals/")
            and parsed.path.endswith("/commands")
        ):
            terminal_id = (
                parsed.path.removeprefix("/api/terminals/")
                .removesuffix("/commands")
                .strip("/")
            )
            try:
                payload = DesktopControlService(
                    self.config.run_root
                ).request_terminal_command(terminal_id, body)
            except DesktopControlError as exc:
                self._send_control_error(exc, request_id)
                return
            self._send_json(
                HTTPStatus.ACCEPTED,
                ok_envelope(
                    "terminal.command.waiting_approval",
                    payload,
                    request_id=request_id,
                ),
            )
            return
        if (
            parsed.path.startswith("/api/approvals/")
            and parsed.path.endswith("/resolve")
        ):
            approval_id = (
                parsed.path.removeprefix("/api/approvals/")
                .removesuffix("/resolve")
                .strip("/")
            )
            try:
                payload = DesktopControlService(
                    self.config.run_root
                ).resolve_approval(
                    approval_id,
                    decision=str(body.get("decision") or ""),
                    decided_by=str(body.get("decided_by") or "desktop-user"),
                )
            except DesktopControlError as exc:
                self._send_control_error(exc, request_id)
                return
            self._send_json(
                HTTPStatus.OK,
                ok_envelope("approval.resolved", payload, request_id=request_id),
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, error_envelope("NOT_FOUND", parsed.path, status=404, request_id=request_id))

    def log_message(self, format: str, *args) -> None:
        return

    def _send_control_error(
        self, exc: DesktopControlError, request_id: str
    ) -> None:
        self._send_json(
            HTTPStatus(exc.status),
            error_envelope(
                exc.code,
                str(exc),
                status=exc.status,
                request_id=request_id,
            ),
        )

    def _is_json_post(self) -> bool:
        content_type = self.headers.get("Content-Type", "")
        return "application/json" in content_type.lower()

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object")
        return payload

    def _send_json(self, status: HTTPStatus, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_ui_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _allowed_ui_origin(self) -> bool:
        origin = self.headers.get("Origin", "")
        if not origin:
            return True
        parsed = urlparse(origin)
        return (
            (parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost"})
            or origin in {"tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"}
        )

    def _send_ui_cors_headers(self) -> None:
        origin = self.headers.get("Origin", "")
        if origin and self._allowed_ui_origin():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _write_sse_block(self, lines: list[str]) -> None:
        body = ("\n".join(lines) + "\n\n").encode("utf-8")
        self.wfile.write(body)
        self.wfile.flush()

    def _try_write_sse_block(self, lines: list[str]) -> bool:
        try:
            self._write_sse_block(lines)
            return True
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return False

    def _send_sse_stream(self, *, since: int, timeout_seconds: float) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self._send_ui_cors_headers()
        self.end_headers()
        if not self._try_write_sse_block([": agent-workflow-desktop event stream", "retry: 2000"]):
            return
        sent_since = since
        deadline = time.monotonic() + timeout_seconds
        last_heartbeat = 0.0
        while time.monotonic() < deadline:
            events, next_since = _events_since(self.config.run_root, sent_since)
            if events:
                for event in events:
                    if not self._try_write_sse_block(
                        [
                            f"id: {event['event_seq']}",
                            "event: run_event",
                            "data: " + json.dumps(event, ensure_ascii=False, sort_keys=True),
                        ]
                    ):
                        return
                    sent_since = int(event["event_seq"])
                continue
            now = time.monotonic()
            if now - last_heartbeat >= SSE_HEARTBEAT_INTERVAL_SECONDS:
                if not self._try_write_sse_block(
                    [
                        "event: heartbeat",
                        "data: " + json.dumps({"next_since": next_since}, sort_keys=True),
                    ]
                ):
                    return
                last_heartbeat = now
            # A bounded sleep keeps idle SSE connections cheap while still
            # picking up newly appended events well before the heartbeat.
            until_heartbeat = max(
                0.1,
                SSE_HEARTBEAT_INTERVAL_SECONDS - (time.monotonic() - last_heartbeat),
            )
            # Keep the replay cursor responsive between heartbeats; sleeping for the
            # full heartbeat interval would hide newly appended events from clients.
            poll_delay = min(0.1, until_heartbeat)
            time.sleep(poll_delay)


class AgentWorkflowHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def handle_error(self, request, client_address) -> None:
        exc_type, exc, _ = sys.exc_info()
        if exc_type in {ConnectionResetError, ConnectionAbortedError, BrokenPipeError}:
            return
        super().handle_error(request, client_address)


def _desktop_conversation_workflow() -> dict:
    return {
        "workflow_id": "desktop-conversation-command-plane",
        "entry": "desktop_conversation_agent",
        "stages": {
            "desktop_conversation_agent": {
                "role": "executor",
                "runner": "desktop_conversation_workflow",
                "sandbox": "read_only",
                "outputs": [
                    "desktop_conversation_result",
                    "workspace_change_proposal",
                    "agent_goal_contract",
                    "agent_plan",
                    "agent_actor_result",
                    "agent_validation_result",
                    "agent_review_result",
                    "model_invocation",
                ],
                "allowed_artifact_schemas": [
                    "desktop_conversation_result",
                    "workspace_change_proposal",
                    "agent_goal_contract",
                    "agent_plan",
                    "agent_actor_result",
                    "agent_validation_result",
                    "agent_review_result",
                    "model_invocation",
                ],
                "metadata": {"resource": "model_call"},
                "on": {
                    "success": "done",
                    "failed": "done",
                    "needs_human": "desktop_workspace_approval",
                },
            },
            "desktop_workspace_approval": {
                "terminal": True,
                "status": "needs_human",
            },
            "done": {},
        },
    }


def _conversation_backend_for_env():
    if os.environ.get("AGENT_WORKFLOW_DESKTOP_CONVERSATION_BACKEND") == "test":
        return TestConversationExecutionBackend()
    return None


def _run_desktop_conversation_worker(server: AgentWorkflowHTTPServer) -> None:
    while not getattr(server, "_BaseServer__shutdown_request", False):
        has_queued_work = False
        try:
            queue = FilePersistentTaskQueue(server.config.run_root)  # type: ignore[attr-defined]
            has_queued_work = queue.queue_path.exists() and any(record.status == "queued" and str(record.metadata.get("conversation_id") or "") for record in queue.list_records())
            if has_queued_work:
                registry = RunnerRegistry.with_defaults()
                registry.register(
                    "desktop_conversation_workflow",
                    DesktopConversationWorkflowRunner(server.config.run_root, backend=_conversation_backend_for_env()),  # type: ignore[attr-defined]
                )
                scheduler = WorkflowScheduler(
                    root=server.config.run_root,  # type: ignore[attr-defined]
                    workflow=_desktop_conversation_workflow(),
                    runners=registry,
                    config=SchedulerConfig(max_active_tasks=1, max_model_calls=1, lease_seconds=900),
                )
                scheduler.run_until_idle(owner=f"desktop-conversation-worker-{os.getpid()}")
        except Exception as exc:
            try:
                FileEventStore(server.config.run_root).append(  # type: ignore[attr-defined]
                    RunEvent(
                        task_id="desktop-conversation-worker",
                        stage_id="desktop_conversation_worker",
                        stage_run_id="worker-loop",
                        event_type="desktop_conversation_worker_error",
                        message=str(exc)[:500],
                        lifecycle_source="desktop_app_server",
                        metadata={"error_type": type(exc).__name__},
                    )
                )
            except Exception:
                pass
        time.sleep(0.5 if has_queued_work else 2.0)


def build_server(config: AppServerConfig) -> ThreadingHTTPServer:
    if config.host not in LOOPBACK_HOSTS:
        raise ValueError(f"App Server host must be loopback-only: {config.host}")
    _bootstrap_desktop_root(config.run_root)
    server = AgentWorkflowHTTPServer((config.host, config.port), AgentWorkflowAppHandler)
    server.config = config  # type: ignore[attr-defined]
    worker = threading.Thread(target=_run_desktop_conversation_worker, args=(server,), daemon=True)
    worker.start()
    server.desktop_conversation_worker = worker  # type: ignore[attr-defined]
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Agent Workflow Phase 1 App Server.")
    parser.add_argument("--run-root", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--seed-demo-task", action="store_true")
    args = parser.parse_args(argv)
    config = AppServerConfig(run_root=Path(args.run_root), host=args.host, port=args.port)
    if args.seed_demo_task:
        create_demo_task(config.run_root)
    try:
        server = build_server(config)
    except (OSError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "code": "APP_SERVER_START_FAILED",
                    "host": config.host,
                    "port": config.port,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"status": "serving", "url": f"http://{config.host}:{config.port}", "run_root": str(config.run_root)}, ensure_ascii=False))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
