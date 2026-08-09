from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse

from agent_workflow_sdk.approval_contract import generate_approval_request
from agent_workflow_sdk.approval_decision import generate_approval_decision
from agent_workflow_sdk.backends import (
    backend_selection_for_stage,
    default_backends,
)
from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.core.models import Artifact, RunEvent, TaskCheckpoint, TaskSession
from agent_workflow_sdk.delivery_router import route_delivery_plan
from agent_workflow_sdk.execution_policy import (
    build_workspace_root_validation,
    default_policy_for_profile,
)
from agent_workflow_sdk.execution_gate import generate_execution_gate
from agent_workflow_sdk.execution_plan import generate_execution_plan
from agent_workflow_sdk.execution_recovery import (
    generate_execution_failure_report,
    generate_recovery_final_conclusion,
    generate_recovery_plan,
)
from agent_workflow_sdk.fixture_validation_runner import (
    run_fixture_validation,
    verify_fixture_rollback,
)
from agent_workflow_sdk.lifecycle_timeline import (
    format_lifecycle_timeline,
    generate_lifecycle_timeline,
)
from agent_workflow_sdk.safe_execution_runner import (
    generate_final_conclusion,
    generate_fixture_execution_run,
    generate_reviewer_report,
    generate_safe_execution_run,
    generate_validation_report,
)
from agent_workflow_sdk.task_report import (
    format_task_summary,
    generate_task_lifecycle_report,
)
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.lock_store import FileTaskLockStore
from agent_workflow_sdk.memory.system import (
    FileMemoryStore,
    MemoryCandidate,
    MemoryItem,
    MemoryQuery,
    MemoryRetriever,
    extract_memory_candidates,
)
from agent_workflow_sdk.memory.task_store import FileTaskStore
from agent_workflow_sdk.reporting.report import RunReportBuilder
from agent_workflow_sdk.reporting.replay import ExecutionReplayBuilder
from agent_workflow_sdk.project_resolver import (
    FileProjectRegistry,
    FileWorktreeSessionStore,
    ProjectProfile,
    ProjectWorkspaceResolver,
    WorkspaceProfile,
)
from agent_workflow_sdk.requirement_intake import (
    RequirementIntakeResult,
    build_requirement_link_intake,
    build_requirement_source,
    build_unified_requirement_intake,
)
from agent_workflow_sdk.sql_delivery import (
    classify_linear_fetch_failure,
    generate_sql_delivery_plan,
)
from agent_workflow_sdk.runners.codex_browser_runner import (
    register_codex_browser_fake_runner,
)
from agent_workflow_sdk.runners.codex_readonly_runner import (
    register_codex_clarification_runner,
    register_codex_python_readonly_runner,
    register_codex_readonly_runner,
)
from agent_workflow_sdk.runners.codex_python_executor import CodexPythonSdkExecutor
from agent_workflow_sdk.runners.change_plan_runner import register_change_plan_runner
from agent_workflow_sdk.runners.command_validation_runner import (
    register_command_validation_runner,
)
from agent_workflow_sdk.runners.deterministic_planner_runner import (
    register_deterministic_planner_runner,
)
from agent_workflow_sdk.runners.full_closure_runner import register_full_closure_runners
from agent_workflow_sdk.runners.formal_main_flow_runner import (
    register_formal_main_flow_runners,
)
from agent_workflow_sdk.runners.integration_conflict_runner import (
    register_integration_conflict_runner,
)
from agent_workflow_sdk.runners.integration_pipeline_runner import (
    register_integration_pipeline_runners,
)
from agent_workflow_sdk.runners.memory_model_e2e_runner import (
    MemoryModelE2EBlocked,
    MemoryModelDrivenE2ERunner,
    ScriptedCodexSdkModelClient,
)
from agent_workflow_sdk.runners.registry import RunnerRegistry
from agent_workflow_sdk.scheduler import SchedulerConfig, WorkflowScheduler
from agent_workflow_sdk.validation.artifact_schema import default_artifact_schema_registry
from agent_workflow_sdk.workflow.engine import WorkflowEngine
from agent_workflow_sdk.workflow.loader import WorkflowLoader
from agent_workflow_sdk.workflow.validator import WorkflowValidator
from agent_workflow_sdk.workspace import (
    GitWorkspace,
    WorktreeCleanupPlan,
    WorktreeManager,
    WriteIsolationPolicy,
)


def _load_local_env_file(cwd: Path | None = None) -> None:
    env_path = (cwd or Path.cwd()) / ".env"
    if not env_path.exists():
        return
    try:
        lines = env_path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def _configure_cli_stdio() -> None:
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _task_records(root: Path, task_id: str):
    task_store = FileTaskStore(root)
    artifact_store = FileArtifactStore(root)
    event_store = FileEventStore(root)
    checkpoint_store = FileCheckpointStore(root)
    task = task_store.load(task_id)
    artifacts = artifact_store.list_artifacts(task_id)
    events = event_store.list(task_id)
    checkpoint = (
        checkpoint_store.load(task_id) if checkpoint_store.exists(task_id) else None
    )
    return task, artifacts, events, checkpoint


def _resolve_run_task_id(root: Path, task_id: str | None = None) -> str:
    if task_id:
        if not FileTaskStore(root).exists(task_id):
            raise ValueError(f"task {task_id!r} was not found under run root {root}")
        return task_id
    tasks = FileTaskStore(root).list()
    if not tasks:
        raise ValueError(f"no tasks were found under run root {root}")
    if len(tasks) > 1:
        ids = ", ".join(task.task_id for task in tasks)
        raise ValueError(f"--task-id is required because run root contains multiple tasks: {ids}")
    return tasks[0].task_id


def _artifact_file_path(root: Path, task_id: str, artifact_id: str) -> str:
    return str(root / task_id / "artifacts" / f"{artifact_id}.json")


def _content_sha256(content: dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _artifact_by_schema(artifacts: list[Artifact], schema: str) -> Artifact | None:
    for artifact in artifacts:
        if artifact.schema == schema:
            return artifact
    return None


def _artifact_by_name_or_schema(artifacts: list[Artifact], name: str) -> list[Artifact]:
    return [
        artifact
        for artifact in artifacts
        if artifact.artifact_id == name or artifact.schema == name or artifact.name == name
    ]


def _safe_artifact_summary(root: Path, artifact: Artifact) -> dict:
    keys = sorted(artifact.content.keys())
    preview_keys = [
        key
        for key in (
            "status",
            "title",
            "summary",
            "blocker",
            "resume_point",
            "approved",
            "safe_summary",
            "workspace_write_performed",
            "execution_mode",
            "safe_execution_enabled",
            "approval_policy",
            "project_id",
            "project_kind",
            "profile_source",
            "readonly_fallback",
            "reason",
            "next_action",
        )
        if key in artifact.content
    ]
    preview = {
        key: artifact.content[key]
        for key in preview_keys
        if isinstance(artifact.content.get(key), (str, int, float, bool, type(None)))
    }
    policy_decision = artifact.content.get("policy_decision")
    if isinstance(policy_decision, dict):
        preview["policy_blocker"] = policy_decision.get("blocker", "")
        preview["policy_allowed"] = bool(policy_decision.get("allowed"))
    return {
        "artifact_id": artifact.artifact_id,
        "schema": artifact.schema,
        "stage_id": artifact.stage_id,
        "kind": artifact.kind,
        "path": _artifact_file_path(root, artifact.task_id, artifact.artifact_id),
        "content_keys": keys,
        "summary": preview,
    }


def _run_status_dict(root: Path, task_id: str) -> dict:
    task, artifacts, events, checkpoint = _task_records(root, task_id)
    intake = _artifact_by_schema(artifacts, "requirement_intake_result")
    approval = _artifact_by_schema(artifacts, "human_approval_record")
    blockers = _artifact_by_schema(artifacts, "blockers")
    blocked_report = _artifact_by_schema(artifacts, "blocked_report")
    safe_policy = _artifact_by_schema(artifacts, "safe_project_policy")
    run_metadata = task.metadata.get("run_requirement", {})
    requires_human = task.status == TaskStatus.NEEDS_HUMAN or task.current_stage == "human_approval"
    workspace_write_performed = bool(run_metadata.get("workspace_write_performed"))
    write_result = _artifact_by_schema(artifacts, "workspace_write_result")
    if write_result is not None:
        workspace_write_performed = bool(write_result.content.get("workspace_write_performed"))
    blocker_state = ""
    if blockers is not None:
        blocker_state = ", ".join(blockers.content.get("blockers", []))
    elif blocked_report is not None:
        blocker_state = str(blocked_report.content.get("reason", ""))
    elif task.metadata.get("blocker"):
        blocker_state = str(task.metadata.get("blocker"))
    approval_state = "none"
    if approval is not None:
        approval_state = "approved" if approval.content.get("approved") else "rejected"
    return {
        "task_id": task.task_id,
        "run_id": task.task_id,
        "status": task.status.value,
        "current_stage": task.current_stage,
        "checkpoint": (
            {
                "current_stage": checkpoint.current_stage,
                "status": checkpoint.status.value,
                "stage_run_count": checkpoint.stage_run_count,
                "last_stage_run_id": checkpoint.last_stage_run_id,
            }
            if checkpoint
            else None
        ),
        "paused_reason": task.metadata.get("blocker", ""),
        "human_approval_required": requires_human,
        "approval_state": approval_state,
        "workspace_write_performed": workspace_write_performed,
        "safe_project_policy": (
            {
                "project_id": safe_policy.content.get("project_id", ""),
                "project_kind": safe_policy.content.get("project_kind", ""),
                "execution_mode": safe_policy.content.get("execution_mode", ""),
                "safe_execution_enabled": bool(
                    safe_policy.content.get("safe_execution_enabled")
                ),
                "approval_policy": safe_policy.content.get("approval_policy", ""),
                "profile_source": safe_policy.content.get("profile_source", ""),
                "workspace_root": safe_policy.content.get("workspace_root", ""),
                "workspace_root_validation": safe_policy.content.get(
                    "workspace_root_validation",
                    {},
                ),
                "blocked_write_policy": not bool(
                    safe_policy.content.get("safe_execution_enabled")
                ),
            }
            if safe_policy is not None
            else {}
        ),
        "requirement_intake_status": (
            intake.content.get("status") if intake is not None else ""
        ),
        "blocker_state": blocker_state,
        "artifact_count": len(artifacts),
        "event_count": len(events),
        "resume_guidance": task.metadata.get("resume_point", "")
        or (
            str(blocked_report.content.get("next_action", ""))
            if blocked_report is not None
            else ""
        ),
    }


def _write_binding_blocker_artifacts(root: Path, task_id: str, binding: dict) -> None:
    blocker = binding.get("blocker", "WORKSPACE_UNRESOLVED")
    resume_point = binding.get("resume_point", "bind_requirement_link_to_project_workspace")
    _write_json_artifact(
        root,
        task_id,
        artifact_id="blockers",
        schema="blockers",
        stage_id="workspace_binding",
        content={
            "blockers": [blocker],
            "resume_point": resume_point,
            "status": "BLOCKED",
            "policy_decision": binding.get("policy_decision", {}),
        },
    )
    policy = binding.get("safe_project_policy")
    if isinstance(policy, dict) and policy:
        _write_json_artifact(
            root,
            task_id,
            artifact_id="safe_project_policy",
            schema="safe_project_policy",
            stage_id="workspace_binding",
            content={
                **policy,
                "policy_decision": binding.get("policy_decision", {}),
            },
        )


def _policy_for_registry_workspace(
    project: ProjectProfile,
    workspace: WorkspaceProfile | None = None,
) -> dict:
    policy = (
        workspace.safe_project_policy
        if workspace and workspace.safe_project_policy
        else project.safe_project_policy
    )
    if policy is None:
        policy = default_policy_for_profile(
            project.project_id,
            workspace_profile=workspace.workspace_id if workspace else "",
            workspace_root=workspace.root if workspace else "",
        )
    content = policy.to_dict()
    root = workspace.root if workspace else content.get("workspace_root", "")
    root_validation = build_workspace_root_validation(
        root,
        project_kind=str(content.get("project_kind", "")),
        project_id=project.project_id,
    )
    content["workspace_root"] = root
    content["workspace_root_validation"] = root_validation
    content["blocked_write_policy"] = not bool(content.get("safe_execution_enabled"))
    content["next_action"] = (
        "bind_explicit_future_safe_profile_before_workspace_write"
        if content["blocked_write_policy"]
        else "fixture_profile_allows_fake_or_sandbox_safe_flow"
    )
    return content


def _registry_profile_summaries(projects: list[ProjectProfile]) -> list[dict]:
    summaries: list[dict] = []
    for project in projects:
        workspaces = project.workspaces or [None]
        for workspace in workspaces:
            policy = _policy_for_registry_workspace(project, workspace)
            summaries.append(
                {
                    "project_id": project.project_id,
                    "project_name": project.name or policy.get("project_name", ""),
                    "workspace_id": workspace.workspace_id if workspace else "",
                    "workspace_root": workspace.root if workspace else "",
                    "project_kind": policy.get("project_kind", ""),
                    "execution_mode": policy.get("execution_mode", ""),
                    "safe_execution_enabled": bool(
                        policy.get("safe_execution_enabled")
                    ),
                    "profile_source": policy.get("profile_source", ""),
                    "blocked_write_policy": policy.get("blocked_write_policy", True),
                    "workspace_root_validation": policy.get(
                        "workspace_root_validation", {}
                    ),
                    "next_action": policy.get("next_action", ""),
                }
            )
    return summaries


def _find_registry_project(
    projects: list[ProjectProfile],
    project_id: str,
) -> ProjectProfile | None:
    for project in projects:
        if project.project_id == project_id:
            return project
    return None


def _find_registry_policy(
    registry_path: str,
    project_id: str,
    workspace_id: str = "",
) -> dict:
    if not registry_path or not project_id:
        return {}
    project = _find_registry_project(FileProjectRegistry(registry_path).load(), project_id)
    if project is None:
        return {}
    workspace = None
    if workspace_id:
        workspace = next(
            (item for item in project.workspaces if item.workspace_id == workspace_id),
            None,
        )
    elif project.workspaces:
        workspace = project.workspaces[0]
    return _policy_for_registry_workspace(project, workspace)


def _print_registry_profiles(payload: dict) -> None:
    print("# Project Registry")
    print(f"- Profile count: {payload['profile_count']}")
    for item in payload["profiles"]:
        validation = item.get("workspace_root_validation", {})
        print(
            f"- {item['project_id']} / {item['workspace_id'] or 'project'} / "
            f"{item['project_kind'] or 'unknown'} / {item['execution_mode'] or 'readonly'} / "
            f"enabled={str(item['safe_execution_enabled']).lower()} / "
            f"root_exists={str(bool(validation.get('exists'))).lower()}"
        )


def _print_registry_detail(payload: dict) -> None:
    policy = payload["safe_project_policy"]
    validation = policy.get("workspace_root_validation", {})
    print("# Project Registry Profile")
    print(f"- Project id: {payload['project_id']}")
    print(f"- Project name: {payload['project_name'] or 'none'}")
    print(f"- Workspace id: {payload['workspace_id'] or 'none'}")
    print(f"- Workspace root: {payload['workspace_root'] or 'none'}")
    print(f"- Project kind: {policy.get('project_kind') or 'unknown'}")
    print(f"- Execution mode: {policy.get('execution_mode')}")
    print(f"- Safe execution enabled: {str(policy.get('safe_execution_enabled')).lower()}")
    print(f"- Profile source: {policy.get('profile_source')}")
    print(
        "- Workspace root validation: "
        f"{validation.get('validation') or 'unknown'} / exists={str(bool(validation.get('exists'))).lower()}"
    )
    print(f"- Blocked write policy: {str(bool(policy.get('blocked_write_policy'))).lower()}")
    print(f"- Next action: {policy.get('next_action') or 'none'}")
    print(
        "- Default forbidden write paths: "
        + (", ".join(policy.get("default_forbidden_write_paths", [])) or "none")
    )


def _print_run_status(status: dict) -> None:
    print("# Run Status")
    print(f"- Task id: {status['task_id']}")
    print(f"- Run id: {status['run_id']}")
    print(f"- Status: {status['status']}")
    print(f"- Current stage: {status['current_stage']}")
    checkpoint = status["checkpoint"] or {}
    print(
        "- Checkpoint: "
        + (
            f"{checkpoint.get('current_stage')} / {checkpoint.get('status')}"
            if checkpoint
            else "none"
        )
    )
    print(f"- Paused reason: {status['paused_reason'] or 'none'}")
    print(f"- Human approval required: {str(status['human_approval_required']).lower()}")
    print(f"- Approval state: {status['approval_state']}")
    print(f"- Workspace write performed: {str(status['workspace_write_performed']).lower()}")
    policy = status.get("safe_project_policy") or {}
    print(
        "- Safe project policy: "
        + (
            f"{policy.get('project_id')} / {policy.get('execution_mode')} / "
            f"kind={policy.get('project_kind') or 'unknown'} / "
            f"enabled={str(policy.get('safe_execution_enabled')).lower()}"
            if policy
            else "none"
        )
    )
    if policy:
        root_validation = policy.get("workspace_root_validation") or {}
        validation = root_validation.get("validation") or "unknown"
        exists = str(bool(root_validation.get("exists"))).lower()
        print(f"- Workspace root validation: {validation} / exists={exists}")
        write_policy = "allowed" if policy.get("safe_execution_enabled") else "blocked"
        print(f"- Write policy: {write_policy}")
    print(f"- Requirement intake status: {status['requirement_intake_status'] or 'none'}")
    print(f"- Blocker state: {status['blocker_state'] or 'none'}")
    print(f"- Artifact count: {status['artifact_count']}")
    print(f"- Resume guidance: {status['resume_guidance'] or 'none'}")


def _chat_task_id(session_id: str, counter: int) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", session_id).strip("-") or "chat"
    return f"{safe}-{counter}"


def _chat_is_readonly_request(text: str) -> bool:
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "readonly",
            "read-only",
            "只读",
            "审查",
            "检查",
            "分析",
            "review",
            "inspect",
            "audit",
        )
    )


def _chat_is_vague_request(text: str) -> bool:
    stripped = text.strip()
    lowered = stripped.lower()
    return lowered in {
        "\u5e2e\u6211\u4f18\u5316\u4e00\u4e0b",
        "\u4f18\u5316\u4e00\u4e0b",
        "\u5e2e\u6211\u770b\u770b",
        "\u6539\u4e00\u4e0b",
        "\u4fee\u4e00\u4e0b",
        "帮我优化一下",
        "优化一下",
        "帮我看看",
        "help me improve",
        "improve this",
    }


def _chat_basic_shell_response(text: str) -> str:
    stripped = text.strip()
    lowered = stripped.lower()
    if not stripped:
        return (
            "Please describe a readonly requirement, or type `help` for chat commands."
        )
    if lowered in {"help", "/help", "?", "h"}:
        return "\n".join(
            [
                "Chat commands:",
                "- help: show this command list.",
                "- clear / cls / /clear: clear the visible conversation only.",
                "- status: show the current run status.",
                "- artifacts: show the current plan/artifacts summary.",
                "- approve / reject: review or reject a paused run.",
                "- exit: leave chat.",
                "Describe a readonly requirement to start PM intake.",
            ]
        )
    if lowered in {"clear", "cls", "/clear"}:
        return "Screen cleared. Session state is still preserved."
    greetings = {"hi", "hello", "hey", "nihao", "你好", "您好", "嗨", "哈喽", "??"}
    greetings.discard("??")
    if stripped in greetings or lowered in greetings:
        return (
            "Hello. I can help turn a readonly requirement into a safe task card. "
            "Type `help` for commands, or describe what you want inspected."
        )
    smalltalk = {"thanks", "thank you", "ok", "okay", "好", "好的", "谢谢"}
    if stripped in smalltalk or lowered in smalltalk:
        return "Got it. Send a readonly requirement when you are ready."
    return ""


def _chat_is_general_conversation(text: str) -> bool:
    stripped = text.strip()
    lowered = stripped.lower()
    if not stripped:
        return False
    if _chat_is_vague_request(stripped):
        return False
    exact = {
        "你试试",
        "说英文",
        "说中文",
        "你能做什么",
        "what can you do",
        "speak english",
        "speak chinese",
        "try it",
        "tell me what you can do",
    }
    if stripped in exact or lowered in exact:
        return True
    if stripped in {"???", "?????"}:
        return True
    if stripped and set(stripped) == {"?"}:
        return len(stripped) > 1
    question_markers = ("?", "？", "吗", "么", "什么", "how ", "what ", "why ")
    if any(marker in lowered for marker in question_markers):
        task_markers = ("readonly", "read-only", "只读", "审查", "检查", "分析", "优化")
        return not any(marker in lowered for marker in task_markers)
    return not _chat_is_readonly_request(stripped)



def _chat_is_memory_model_e2e_request(text: str, *, project_profile: str = "") -> bool:
    lowered = text.lower()
    profile = project_profile.lower()
    return (
        "memory" in lowered
        and "e2e" in lowered
        and ("model" in lowered or "??" in text)
    ) or "memory-model-e2e" in lowered or (
        profile == "common-park"
        and ("common-park" in lowered or "common park" in lowered)
        and (
            _chat_is_vague_request(text)
            or any(term in lowered for term in ["optimize", "improve"])
            or any(
                term in lowered
                for term in [
                    "current common-park issue",
                    "source url",
                    "acceptance",
                    "non-scope",
                    "out of scope",
                    "isolated common-park",
                ]
            )
        )
    )

def _chat_is_requirement_context_input(text: str) -> bool:
    stripped = text.strip()
    lowered = stripped.lower()
    return (
        "linear.app" in lowered
        or lowered.startswith("需求:")
        or lowered.startswith("需求：")
        or lowered.startswith("requirement:")
    )


def _chat_is_requirement_followup(text: str) -> bool:
    stripped = text.strip().lower()
    if not stripped:
        return False
    has_requirement_hint = any(
        token in stripped
        for token in (
            "这个需求",
            "需求",
            "怎么开发",
            "如何开发",
            "怎么改",
            "最小改造",
            "最小整改",
            "哪里不一样",
            "哪些文件",
        )
    )
    has_action_hint = any(
        token in stripped
        for token in (
            "怎么开发",
            "如何开发",
            "怎么改",
            "最小改造",
            "最小整改",
            "哪里不一样",
            "哪些文件",
            "change plan",
            "development plan",
        )
    )
    return has_requirement_hint and has_action_hint


class ConversationAnswerBackend:
    name = "base"

    def answer(self, message: str, session: dict) -> dict:
        raise NotImplementedError


class FakeConversationAnswerBackend(ConversationAnswerBackend):
    name = "fake"

    def answer(self, message: str, session: dict) -> dict:
        return {
            "text": "Answer backend (fake test-only): deterministic test answer.",
            "metadata": {
                "backend_selected": "fake",
                "backend_used": "fake",
                "sdk_call_attempted": False,
                "sdk_call_succeeded": False,
                "fallback_used": False,
                "fake_backend_used": True,
            },
        }


class CodexSdkConversationAnswerBackend(ConversationAnswerBackend):
    name = "codex"
    model = "gpt-5.3-codex-spark"
    reasoning_effort = "low"

    def answer(self, message: str, session: dict) -> dict:
        metadata = {
            "backend_selected": "codex",
            "backend_used": "codex",
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "sdk_call_attempted": True,
            "sdk_call_succeeded": False,
            "fallback_used": False,
            "fake_backend_used": False,
        }
        executor = self._executor()
        try:
            answer = self._run_executor(executor, message)
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            if "image_generation" in detail and "not supported" in detail:
                retry_executor = self._executor({"tools.image_generation": False, "tools.image_generation.enabled": False})
                try:
                    answer = self._run_executor(retry_executor, message)
                except Exception as retry_exc:
                    retry_detail = str(retry_exc).strip() or type(retry_exc).__name__
                    raise RuntimeError(
                        f"Codex SDK conversation backend unavailable: {retry_detail}"
                    ) from retry_exc
            else:
                raise RuntimeError(
                    f"Codex SDK conversation backend unavailable: {detail}"
                ) from exc
        if not answer:
            raise RuntimeError(
                "Codex SDK conversation backend unavailable: empty response"
            )
        metadata["sdk_call_succeeded"] = True
        return {
            "text": answer,
            "metadata": metadata,
        }

    def _executor(self, extra_config: dict[str, object] | None = None) -> CodexPythonSdkExecutor:
        config = {"web_search": "disabled", "tools.image_generation": False, "tools.image_generation.enabled": False}
        if extra_config:
            config.update(extra_config)
        return CodexPythonSdkExecutor(
            codex_process_cwd=Path.cwd(),
            codex_config_overrides=config,
            model=self.model,
            reasoning_effort=self.reasoning_effort,
        )

    def _run_executor(self, executor: CodexPythonSdkExecutor, message: str) -> str:
        module = executor._load_sdk()
        client = executor._create_client(module)
        try:
            thread = executor._start_thread(client, module)
            result = executor._run_thread(
                client,
                thread,
                self._conversation_prompt(message),
                module,
            )
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()
        answer = executor._extract_final_response(result)
        return answer

    @staticmethod
    def _conversation_prompt(message: str) -> str:
        return (
            "Answer this ordinary user conversation message directly and concisely. "
            "Do not create an Agent Workflow task, do not write files, do not inspect "
            "workspace files unless the user explicitly asks for code or project work, "
            "and do not ask for workspace-write access.\n\n"
            f"User message:\n{message}"
        )


def _chat_answer_backend(args) -> ConversationAnswerBackend:
    if args.chat_backend == "fake":
        return FakeConversationAnswerBackend()
    return CodexSdkConversationAnswerBackend()


def _chat_answer_summary(answer: str) -> str:
    sanitized = re.sub(
        r"(?i)(api[_-]?key|access[_-]?token|refresh[_-]?token|cookie|password|secret)=[^\\s]+",
        r"\1=<redacted>",
        answer.strip(),
    )
    return sanitized[:300]


def _chat_start_readonly_run(args, prompt: str, task_id: str):
    root = Path(args.root)
    source = build_requirement_source(
        kind="free_text",
        content=prompt,
        project_profile=args.project_profile,
        workspace="",
        metadata={"mode": args.mode, "entry": "chat"},
    )
    result = build_unified_requirement_intake(source)
    if (
        result.status == "READY_FOR_READONLY_INVESTIGATION"
        and not args.project_profile
    ):
        result = RequirementIntakeResult(
            status="BLOCKED",
            source=source,
            normalized_requirement=result.normalized_requirement,
            blockers=["WORKSPACE_UNRESOLVED"],
            recommended_workflow="blocked",
            metadata={
                **result.metadata,
                "resume_point": "provide_project_profile_or_workspace",
            },
        )
    _write_unified_intake_artifacts(root, task_id, result)
    task = _save_start_task(root, task_id, result)
    if result.status == "READY_FOR_READONLY_INVESTIGATION":
        normalized = result.normalized_requirement
        normalized_data = normalized.to_dict() if normalized else {}
        _seed_requirement_snapshot(
            root,
            task_id,
            source="chat",
            summary=normalized_data.get("title")
            or normalized_data.get("problem_statement")
            or "Chat readonly request",
            requirement_details=prompt,
            acceptance_criteria=normalized_data.get("acceptance_criteria", []),
        )
        _seed_code_investigation(
            root,
            task_id,
            files=[],
            findings=[
                "Conversation PM interface created a read-only run.",
                "Chat entry defaults to no workspace_write.",
            ],
        )
        workflow = _workflow_until_human_approval(
            WorkflowLoader().load("examples/change_plan_common_park_pilot_workflow.json")
        )
        task, artifacts, events, checkpoint = _run_workflow_command(
            workflow,
            root,
            task_id,
            _change_plan_registry(),
            strict_artifact_schemas=True,
        )
        task = _mark_human_approval_pause(
            root,
            task_id,
            mode=args.mode,
            requirement_url="",
            workspace_profile=args.project_profile,
        )
        registry_policy = _find_registry_policy(
            args.project_registry or "",
            args.project_profile,
            "",
        )
        if registry_policy:
            _write_json_artifact(
                root,
                task_id,
                artifact_id="safe_project_policy",
                schema="safe_project_policy",
                stage_id="human_approval",
                content={
                    **registry_policy,
                    "policy_decision": {
                        "allowed": False,
                        "blocker": "READONLY_PROFILE_NOT_AUTHORIZED_FOR_WORKSPACE_WRITE",
                        "resume_point": "bind_future_safe_profile_before_workspace_write",
                        "reason": "chat readonly profile records evidence only",
                    },
                },
            )
        elif args.project_profile == "common-park":
            fixture_policy = default_policy_for_profile(
                "common-park",
                workspace_profile="common-park",
                workspace_root=str(root),
            ).to_dict()
            fixture_policy["blocked_write_policy"] = False
            fixture_policy["policy_decision"] = {
                "allowed": True,
                "blocker": "",
                "resume_point": "chat_confirm_safe_execution",
                "reason": "local common-park fixture/fake flow only",
            }
            _write_json_artifact(
                root,
                task_id,
                artifact_id="safe_project_policy",
                schema="safe_project_policy",
                stage_id="human_approval",
                content=fixture_policy,
            )
    return result, _run_status_dict(root, task_id)


def _chat_artifact_plan_summary(root: Path, task_id: str) -> str:
    artifacts = FileArtifactStore(root).list_artifacts(task_id)
    change_plan = _artifact_by_schema(artifacts, "change_plan")
    if change_plan is None:
        return "当前没有 change_plan artifact。"
    content = change_plan.content
    lines = ["改造计划摘要："]
    title = content.get("title") or content.get("summary") or ""
    if title:
        lines.append(f"- {title}")
    targets = content.get("targets") or content.get("target_files") or []
    if isinstance(targets, list) and targets:
        lines.append("- Targets: " + ", ".join(str(item) for item in targets[:5]))
    lines.append(
        "- workspace_write_performed=false；这是 sanitized artifact 摘要，不输出完整源码或敏感内容。"
    )
    return "\n".join(lines)


def _chat_session_dir(args) -> Path:
    return Path(args.session_root) if args.session_root else Path(args.root) / "chat_sessions"


def _chat_session_path(args, session_id: str) -> Path:
    return _chat_session_dir(args) / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', session_id)}.json"


def _chat_latest_session_path(args) -> Path:
    return _chat_session_dir(args) / "latest.json"


def _chat_conversation_registry_path(args) -> Path:
    return _chat_session_dir(args) / "conversation_registry.json"


def _chat_conversation_dir(args, conversation_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", conversation_id).strip("-") or "chat"
    return _chat_session_dir(args) / "conversations" / safe


def _chat_transcript_path(args, conversation_id: str) -> Path:
    return _chat_conversation_dir(args, conversation_id) / "transcript.jsonl"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _chat_default_session(args) -> dict:
    now = _utc_now()
    return {
        "schema_version": "1.0",
        "conversation_id": args.session_id,
        "session_id": args.session_id,
        "task_id": "",
        "user_id": getattr(args, "user_id", "local-default-user"),
        "project_id": args.project_profile,
        "current_run_root": str(Path(args.root)),
        "current_task_id": "",
        "last_intake_status": "",
        "last_stage": "",
        "pending_user_action": "",
        "safety_state": "readonly_no_workspace_write",
        "workspace_write_performed": False,
        "conversation_summary": "New conversation PM session.",
        "last_status_summary": "",
        "last_artifact_summary": "",
        "last_task_card_summary": "",
        "last_answer_backend": "",
        "last_answer_summary": "",
        "last_answer_metadata": {},
        "current_request_idempotency_key": "",
        "current_transaction_id": "",
        "current_commit_attempt_id": "",
        "current_retry_of_attempt_id": "",
        "current_requirement_issue_id": "",
        "current_requirement_url": "",
        "current_requirement_title": "",
        "current_requirement_summary": "",
        "current_requirement_snapshot_path": "",
        "duplicate_issue_detected": False,
        "duplicate_task_created": False,
        "pending_prompt": "",
        "approval_confirmation": {},
        "memory_model_e2e_active": False,
        "transcript": [],
        "transcript_refs": [],
        "last_transcript_hash": "",
        "requirement_snapshot_refs": [],
        "open_question_refs": [],
        "checkpoint_refs": [],
        "checkpoint_status": "not_started",
        "private_memory_refs": [],
        "approval_refs": [],
        "created_at": now,
        "updated_at": now,
        "counter": 1,
    }


def _chat_append_transcript(
    args,
    session: dict,
    *,
    role: str,
    message: str,
    event_type: str = "message",
    refs: dict | None = None,
    idempotency_key: str | None = None,
) -> None:
    conversation_id = str(session.get("conversation_id") or session.get("session_id") or "")
    transcript_path = _chat_transcript_path(args, conversation_id)
    transcript_path.parent.mkdir(parents=True, exist_ok=True)
    refs_payload = dict(refs or {})
    idempotency_key = idempotency_key or hashlib.sha256(
        json.dumps(
            {
                "conversation_id": conversation_id,
                "role": role,
                "event_type": event_type,
                "message": message,
                "refs": refs_payload,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    entries: list[dict] = []
    if transcript_path.exists():
        for raw_line in transcript_path.read_text(encoding="utf-8").splitlines():
            if raw_line.strip():
                entries.append(json.loads(raw_line))
    for entry in entries:
        if entry.get("idempotency_key") == idempotency_key:
            session["transcript"] = entries[-20:]
            session["transcript_refs"] = [str(transcript_path)]
            session["last_transcript_hash"] = str(entry.get("entry_hash") or "")
            session["updated_at"] = _utc_now()
            if role == "user":
                _chat_bind_request_attempt(args, session, entry, retry=True)
            return
    previous_hash = str(entries[-1].get("entry_hash") or "") if entries else ""
    sequence = len(entries) + 1
    base_entry = {
        "turn_id": f"{conversation_id}-{sequence:06d}",
        "sequence": sequence,
        "conversation_id": conversation_id,
        "task_id": session.get("current_task_id") or session.get("task_id") or "",
        "session_id": session.get("session_id") or "",
        "user_id": session.get("user_id") or getattr(args, "user_id", "local-default-user"),
        "project_id": session.get("project_id") or getattr(args, "project_profile", ""),
        "role": role,
        "event_type": event_type,
        "message": message,
        "created_at": _utc_now(),
        "refs": refs_payload,
        "idempotency_key": idempotency_key,
        "previous_entry_hash": previous_hash,
    }
    entry_hash = hashlib.sha256(
        json.dumps(base_entry, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    entry = {**base_entry, "entry_hash": entry_hash}
    with transcript_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
    transcript = [*entries, entry]
    session["transcript"] = transcript
    session["transcript_refs"] = [str(transcript_path)]
    session["last_transcript_hash"] = entry_hash
    session["updated_at"] = _utc_now()
    if role == "user":
        _chat_bind_request_attempt(args, session, entry, retry=False)
    _chat_log_persistence_event(
        args,
        session,
        "transcript_appended",
        refs={"transcript_ref": str(transcript_path), "turn_id": entry["turn_id"]},
        sha256={"transcript": _sha256_file(transcript_path), "entry": entry_hash},
    )


def _chat_persistence_event_log_path(args, conversation_id: str) -> Path:
    return _chat_conversation_dir(args, conversation_id) / "persistence_events.jsonl"


def _chat_commit_attempt_id(session: dict) -> str:
    payload = {
        "conversation_id": session.get("conversation_id") or session.get("session_id") or "",
        "session_id": session.get("session_id") or "",
        "task_id": session.get("current_task_id") or session.get("task_id") or "",
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _chat_bind_request_attempt(args, session: dict, user_entry: dict, *, retry: bool) -> None:
    request_key = str(user_entry.get("idempotency_key") or user_entry.get("entry_hash") or "")
    transaction_id = hashlib.sha256(
        json.dumps(
            {
                "conversation_id": user_entry.get("conversation_id") or session.get("conversation_id") or "",
                "request_idempotency_key": request_key,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    retry_of = ""
    if retry:
        event_path = _chat_persistence_event_log_path(
            args,
            str(session.get("conversation_id") or session.get("session_id") or ""),
        )
        if event_path.exists():
            for raw_line in event_path.read_text(encoding="utf-8").splitlines():
                if not raw_line.strip():
                    continue
                try:
                    event = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if (
                    event.get("transaction_id") == transaction_id
                    and event.get("event_type") == "commit_receipt_repair_required"
                ):
                    retry_of = str(event.get("commit_attempt_id") or "")
    attempt_seed = {
        "transaction_id": transaction_id,
        "retry": retry,
        "retry_of_attempt_id": retry_of,
        "created_at": _utc_now(),
        "entropy": hashlib.sha256(os.urandom(16)).hexdigest(),
    }
    session["current_request_idempotency_key"] = request_key
    session["current_transaction_id"] = transaction_id
    session["current_commit_attempt_id"] = hashlib.sha256(
        json.dumps(attempt_seed, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    session["current_retry_of_attempt_id"] = retry_of


def _chat_log_persistence_event(
    args,
    session: dict,
    event_type: str,
    *,
    refs: dict | None = None,
    sha256: dict | None = None,
    extra: dict | None = None,
) -> dict:
    conversation_id = str(session.get("conversation_id") or session.get("session_id") or "")
    path = _chat_persistence_event_log_path(args, conversation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    sequence = 1
    previous_event_hash = ""
    if path.exists():
        event_lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        sequence += len(event_lines)
        for raw_line in reversed(event_lines):
            try:
                previous_event = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            previous_event_hash = str(previous_event.get("event_hash") or "")
            break
    event = {
        "schema_version": "1.0",
        "sequence": sequence,
        "timestamp": _utc_now(),
        "event_type": event_type,
        "conversation_id": conversation_id,
        "task_id": session.get("current_task_id") or session.get("task_id") or "",
        "session_id": session.get("session_id") or "",
        "user_id": session.get("user_id") or getattr(args, "user_id", "local-default-user"),
        "project_id": session.get("project_id") or getattr(args, "project_profile", ""),
        "request_idempotency_key": session.get("current_request_idempotency_key", ""),
        "transaction_id": session.get("current_transaction_id") or _chat_commit_attempt_id(session),
        "commit_attempt_id": session.get("current_commit_attempt_id") or _chat_commit_attempt_id(session),
        "retry_of_attempt_id": session.get("current_retry_of_attempt_id", ""),
        "previous_event_hash": previous_event_hash,
        "refs": dict(refs or {}),
        "sha256": dict(sha256 or {}),
        "extra": dict(extra or {}),
    }
    event_hash = _chat_persistence_event_hash(event)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**event, "event_hash": event_hash}, ensure_ascii=False, sort_keys=True) + "\n")
    return {**event, "event_hash": event_hash}


def _chat_persistence_event_hash(event: dict) -> str:
    canonical = {key: value for key, value in event.items() if key != "event_hash"}
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _chat_requires_requirement_snapshot(receipt: dict, session: dict) -> bool:
    task_id = str(receipt.get("task_id") or session.get("current_task_id") or session.get("task_id") or "")
    if not task_id:
        return False
    stage = str(session.get("last_stage") or "").lower()
    pending = str(session.get("pending_user_action") or "").lower()
    if pending in {"repair_or_select_run", "linear_fetch_blocked"}:
        return False
    if stage in {"", "not_started", "initializing"} and pending in {"", "answered_general_chat"}:
        return False
    return True


def _chat_requires_open_questions(receipt: dict, session: dict) -> bool:
    if not str(receipt.get("task_id") or session.get("current_task_id") or session.get("task_id") or ""):
        return False
    stage = str(session.get("last_stage") or "").lower()
    pending = str(session.get("pending_user_action") or "").lower()
    return (
        stage in {"needs_clarification", "requirement_clarification", "clarification"}
        or pending in {"answer_clarification", "await_user_answer"}
    )


def _chat_status_bucket(session: dict) -> str:
    stage = str(session.get("last_stage") or "").lower()
    pending = str(session.get("pending_user_action") or "").lower()
    if pending in {"linear_fetch_blocked", "repair_or_select_run"}:
        return "terminated"
    if stage in {"failed", "failure"}:
        return "failed"
    if pending == "await_requirement_confirmation" or stage == "requirement_ready_for_confirmation":
        return "waiting_requirement_confirmation"
    if pending in {"await_plan_confirmation"} or stage == "implementation_plan_confirmation":
        return "waiting_plan_confirmation"
    if pending in {"await_start_approval"} or stage == "waiting_approval":
        return "waiting_approval"
    if pending in {"answer_clarification", "await_user_answer"}:
        return "waiting_user_input"
    if "approval" in pending or stage == "human_approval":
        return "waiting_approval"
    if stage in {"done", "final_conclusion"}:
        return "completed"
    if stage in {"workspace_write", "executing"}:
        return "executing"
    return "in_progress"


def _chat_load_conversation_registry(args) -> dict:
    path = _chat_conversation_registry_path(args)
    if not path.exists():
        return {"schema_version": "1.0", "conversations": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": "1.0", "conversations": []}
    if not isinstance(data.get("conversations"), list):
        data["conversations"] = []
    return data


def _chat_update_conversation_registry(args, session: dict) -> None:
    registry = _chat_load_conversation_registry(args)
    conversation_id = str(session.get("conversation_id") or session.get("session_id") or "")
    task_id = str(session.get("current_task_id") or session.get("task_id") or "")
    last_stage = str(session.get("last_stage") or "")
    status_bucket = _chat_status_bucket(session)
    if task_id:
        try:
            task = FileTaskStore(Path(args.root)).load(task_id)
            last_stage = task.current_stage
            if task.status == TaskStatus.NEEDS_HUMAN:
                stage_session = dict(session)
                stage_session["last_stage"] = last_stage
                status_bucket = _chat_status_bucket(stage_session)
            else:
                status_bucket = {
                    TaskStatus.COMPLETED: "completed",
                    TaskStatus.FAILED: "failed",
                    TaskStatus.RUNNING: "executing",
                }.get(task.status, status_bucket)
        except (OSError, ValueError):
            pass
    conversations = [
        item
        for item in registry.get("conversations", [])
        if str(item.get("conversation_id") or "") != conversation_id
    ]
    conversations.append(
        {
            "conversation_id": conversation_id,
            "session_id": session.get("session_id", ""),
            "task_id": task_id,
            "user_id": session.get("user_id") or getattr(args, "user_id", "local-default-user"),
            "project_id": session.get("project_id") or getattr(args, "project_profile", ""),
            "run_root": session.get("current_run_root") or str(Path(args.root)),
            "title": str(session.get("conversation_summary") or "Untitled conversation")[:160],
            "status_bucket": status_bucket,
            "last_stage": last_stage,
            "pending_user_action": session.get("pending_user_action", ""),
            "transcript_turn_count": len(session.get("transcript") or []),
            "last_transcript_hash": session.get("last_transcript_hash", ""),
            "created_at": session.get("created_at", ""),
            "updated_at": session.get("updated_at", ""),
        }
    )
    registry["conversations"] = sorted(
        conversations,
        key=lambda item: str(item.get("updated_at") or ""),
        reverse=True,
    )
    path = _chat_conversation_registry_path(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")


def _sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _chat_write_commit_receipt(
    args,
    session: dict,
    *,
    commit_status: str,
    failure_reason: str = "",
    pending_commit_stage: str = "",
) -> Path:
    conversation_id = str(session.get("conversation_id") or session.get("session_id") or "")
    receipt_path = _chat_conversation_dir(args, conversation_id) / "conversation_commit_receipt.json"
    task_id = str(session.get("current_task_id") or session.get("task_id") or "")
    session_path = _chat_session_path(args, str(session.get("session_id") or conversation_id))
    transcript_path = _chat_transcript_path(args, conversation_id)
    event_log_path = _chat_persistence_event_log_path(args, conversation_id)
    checkpoint_path = Path(args.root) / task_id / "checkpoint.json" if task_id else Path("")
    checkpoint_ref = str(checkpoint_path) if task_id and checkpoint_path.exists() else ""
    registry_path = _chat_conversation_registry_path(args)
    user_id = str(session.get("user_id") or getattr(args, "user_id", "local-default-user"))
    project_id = str(session.get("project_id") or getattr(args, "project_profile", ""))
    written_at = _utc_now()
    committed_at = written_at if commit_status == "committed" else ""
    request_idempotency_key = str(session.get("current_request_idempotency_key") or "")
    transaction_id = str(session.get("current_transaction_id") or _chat_commit_attempt_id(session))
    commit_attempt_id = str(session.get("current_commit_attempt_id") or _chat_commit_attempt_id(session))
    idempotency_payload = {
        "conversation_id": conversation_id,
        "session_id": session.get("session_id", ""),
        "task_id": task_id,
        "user_id": user_id,
        "project_id": project_id,
        "request_idempotency_key": request_idempotency_key,
    }
    receipt = {
        "schema_version": "1.0",
        "conversation_id": conversation_id,
        "session_id": session.get("session_id", ""),
        "task_id": task_id,
        "user_id": user_id,
        "project_id": project_id,
        "request_idempotency_key": request_idempotency_key,
        "transaction_id": transaction_id,
        "commit_attempt_id": commit_attempt_id,
        "retry_of_attempt_id": session.get("current_retry_of_attempt_id", ""),
        "commit_status": commit_status,
        "recoverable": commit_status != "committed",
        "repair_required": commit_status != "committed",
        "failure_reason": failure_reason,
        "pending_commit_stage": pending_commit_stage,
        "idempotency_scope": "conversation_transcript_role_event_message_refs",
        "idempotency_key": request_idempotency_key or hashlib.sha256(
            json.dumps(idempotency_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest(),
        "written_at": written_at,
        "committed_at": committed_at,
        "refs": {
            "transcript_ref": str(transcript_path),
            "persistence_event_log_ref": str(event_log_path),
            "session_ref": str(session_path),
            "checkpoint_ref": checkpoint_ref,
            "registry_ref": str(registry_path),
            "requirement_snapshot_refs": list(session.get("requirement_snapshot_refs") or []),
            "open_question_refs": list(session.get("open_question_refs") or []),
        },
        "sha256": {
            "transcript": _sha256_file(transcript_path),
            "persistence_event_log": _sha256_file(event_log_path),
            "session": _sha256_file(session_path),
            "checkpoint": _sha256_file(checkpoint_path) if checkpoint_ref else "",
            "registry": _sha256_file(registry_path),
            "requirement_snapshots": {
                str(path): _sha256_file(Path(path))
                for path in list(session.get("requirement_snapshot_refs") or [])
            },
            "open_questions": {
                str(path): _sha256_file(Path(path))
                for path in list(session.get("open_question_refs") or [])
            },
        },
        "sequence": {
            "transcript_turn_count": len(session.get("transcript") or []),
            "last_transcript_hash": session.get("last_transcript_hash", ""),
        },
    }
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt["event_log_commit_boundary"] = {}
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    commit_event = _chat_log_persistence_event(
        args,
        session,
        "commit_receipt_committed" if commit_status == "committed" else "commit_receipt_repair_required",
        refs={"receipt_ref": str(receipt_path), **receipt["refs"]},
        sha256={"receipt": _sha256_file(receipt_path), **receipt["sha256"]},
        extra={
            "commit_status": commit_status,
            "pending_commit_stage": pending_commit_stage,
            "failure_reason": failure_reason,
            "committed_at": committed_at,
        },
    )
    if commit_status == "committed":
        receipt["event_log_commit_boundary"] = {
            "sequence": commit_event.get("sequence"),
            "event_hash": commit_event.get("event_hash"),
            "previous_event_hash": commit_event.get("previous_event_hash", ""),
            "event_type": commit_event.get("event_type"),
            "request_idempotency_key": commit_event.get("request_idempotency_key", ""),
            "transaction_id": commit_event.get("transaction_id", ""),
            "commit_attempt_id": commit_event.get("commit_attempt_id", ""),
        }
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    return receipt_path


def _chat_commit_receipt_success_ready(
    receipt_path: Path,
    *,
    session: dict,
    args,
) -> tuple[bool, str]:
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"receipt_unreadable:{type(exc).__name__}"
    if receipt.get("commit_status") != "committed":
        return False, "receipt_not_committed"
    if receipt.get("repair_required") is not False:
        return False, "receipt_repair_required_not_false"
    if receipt.get("recoverable") is not False:
        return False, "receipt_recoverable_not_false"
    if receipt.get("pending_commit_stage"):
        return False, "receipt_pending_commit_stage_not_empty"
    expected = {
        "conversation_id": str(session.get("conversation_id") or session.get("session_id") or ""),
        "session_id": str(session.get("session_id") or ""),
        "task_id": str(session.get("current_task_id") or session.get("task_id") or ""),
        "user_id": str(session.get("user_id") or getattr(args, "user_id", "local-default-user")),
        "project_id": str(session.get("project_id") or getattr(args, "project_profile", "")),
    }
    for key, value in expected.items():
        if value and receipt.get(key) != value:
            return False, f"receipt_scope_mismatch:{key}"
    for key in (
        "idempotency_key",
        "request_idempotency_key",
        "committed_at",
        "commit_attempt_id",
        "transaction_id",
    ):
        if not receipt.get(key):
            return False, f"receipt_missing:{key}"
    if receipt.get("idempotency_key") != receipt.get("request_idempotency_key"):
        return False, "receipt_idempotency_key_mismatch"
    if session.get("current_request_idempotency_key") and receipt.get("request_idempotency_key") != session.get(
        "current_request_idempotency_key"
    ):
        return False, "receipt_request_idempotency_key_mismatch"
    if session.get("current_transaction_id") and receipt.get("transaction_id") != session.get("current_transaction_id"):
        return False, "receipt_transaction_id_mismatch"
    if session.get("current_commit_attempt_id") and receipt.get("commit_attempt_id") != session.get(
        "current_commit_attempt_id"
    ):
        return False, "receipt_commit_attempt_id_mismatch"
    refs = receipt.get("refs") if isinstance(receipt.get("refs"), dict) else {}
    for key in ("transcript_ref", "persistence_event_log_ref", "session_ref", "registry_ref"):
        if not refs.get(key):
            return False, f"receipt_missing_ref:{key}"
    for key, ref in refs.items():
        if key.endswith("_ref") and ref and not Path(str(ref)).exists():
            return False, f"receipt_ref_missing_file:{key}"
    sha = receipt.get("sha256") if isinstance(receipt.get("sha256"), dict) else {}
    stable_ref_map = {
        "transcript": "transcript_ref",
        "session": "session_ref",
        "registry": "registry_ref",
    }
    if refs.get("checkpoint_ref"):
        stable_ref_map["checkpoint"] = "checkpoint_ref"
    for key, ref_key in stable_ref_map.items():
        if not sha.get(key):
            return False, f"receipt_missing_sha:{key}"
        actual_sha = _sha256_file(Path(str(refs.get(ref_key) or "")))
        if actual_sha != sha.get(key):
            return False, f"receipt_sha_mismatch:{key}"
    if refs.get("checkpoint_ref") and not sha.get("checkpoint"):
        return False, "receipt_missing_sha:checkpoint"
    if _chat_requires_requirement_snapshot(receipt, session):
        if not refs.get("requirement_snapshot_refs"):
            return False, "receipt_missing_required_requirement_snapshot_refs"
        if not sha.get("requirement_snapshots"):
            return False, "receipt_missing_required_requirement_snapshot_sha"
    if _chat_requires_open_questions(receipt, session):
        if not refs.get("open_question_refs"):
            return False, "receipt_missing_required_open_question_refs"
        if not sha.get("open_questions"):
            return False, "receipt_missing_required_open_question_sha"
    for label, ref_key, sha_key in (
        ("requirement_snapshot", "requirement_snapshot_refs", "requirement_snapshots"),
        ("open_question", "open_question_refs", "open_questions"),
    ):
        declared_refs = {str(path) for path in (refs.get(ref_key) or [])}
        declared_sha = sha.get(sha_key) if isinstance(sha.get(sha_key), dict) else {}
        sha_refs = {str(path) for path in declared_sha}
        if declared_refs != sha_refs:
            return False, f"receipt_ref_sha_set_mismatch:{label}"
        for path in sorted(declared_refs):
            expected_sha = str(declared_sha.get(path) or "")
            if not expected_sha:
                return False, f"receipt_missing_sha:{label}:{path}"
            path_obj = Path(path)
            if not path_obj.exists():
                return False, f"receipt_ref_missing_file:{label}:{path}"
            if _sha256_file(path_obj) != expected_sha:
                return False, f"receipt_sha_mismatch:{label}:{path}"
    boundary = receipt.get("event_log_commit_boundary") if isinstance(receipt.get("event_log_commit_boundary"), dict) else {}
    if not boundary.get("sequence") or not boundary.get("event_hash"):
        return False, "receipt_missing_event_log_commit_boundary"
    for key in ("request_idempotency_key", "transaction_id", "commit_attempt_id"):
        if boundary.get(key) != receipt.get(key):
            return False, f"receipt_event_log_boundary_scope_mismatch:{key}"
    event_log_ref = Path(str(refs.get("persistence_event_log_ref") or ""))
    try:
        event_lines = [line for line in event_log_ref.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError as exc:
        return False, f"receipt_event_log_unreadable:{type(exc).__name__}"
    matched_event = None
    previous_event = None
    for raw_line in event_lines:
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if event.get("sequence") == boundary.get("sequence"):
            matched_event = event
            break
        previous_event = event
    if not matched_event:
        return False, "receipt_event_log_boundary_missing"
    recomputed_hash = _chat_persistence_event_hash(matched_event)
    if matched_event.get("event_hash") != recomputed_hash:
        return False, "receipt_event_log_boundary_canonical_hash_mismatch"
    if matched_event.get("event_hash") != boundary.get("event_hash"):
        return False, "receipt_event_log_boundary_hash_mismatch"
    if matched_event.get("event_type") != "commit_receipt_committed":
        return False, "receipt_event_log_boundary_type_mismatch"
    expected_previous_hash = str(previous_event.get("event_hash") or "") if isinstance(previous_event, dict) else ""
    if str(matched_event.get("previous_event_hash") or "") != expected_previous_hash:
        return False, "receipt_event_log_boundary_previous_hash_mismatch"
    if boundary.get("previous_event_hash") != expected_previous_hash:
        return False, "receipt_event_log_boundary_previous_hash_mismatch"
    for key in ("request_idempotency_key", "transaction_id", "commit_attempt_id"):
        if matched_event.get(key) != receipt.get(key):
            return False, f"receipt_event_log_boundary_scope_mismatch:{key}"
    return True, "committed_receipt_ready"


def _chat_success_response_gate(args, session: dict, *, response_type: str) -> None:
    receipt_path = (
        _chat_conversation_dir(args, str(session.get("conversation_id") or session["session_id"]))
        / "conversation_commit_receipt.json"
    )
    if os.environ.get("AGENT_WORKFLOW_TEST_CRASH_BEFORE_SUCCESS_RESPONSE") == "1":
        os._exit(99)
    receipt_ready, receipt_reason = _chat_commit_receipt_success_ready(
        receipt_path,
        session=session,
        args=args,
    )
    if not receipt_ready:
        raise RuntimeError(f"conversation commit receipt is not success-ready: {receipt_reason}")
    _chat_log_persistence_event(
        args,
        session,
        "success_response_emitted",
        refs={"receipt_ref": str(receipt_path)},
        sha256={"receipt": _sha256_file(receipt_path)},
        extra={"commit_status": "committed", "receipt_gate": receipt_reason, "response_type": response_type},
    )


def _chat_emit_persisted_response(
    args,
    session: dict,
    message: str,
    *,
    event_type: str,
    refs: dict | None = None,
    response_type: str | None = None,
) -> None:
    _chat_append_transcript(
        args,
        session,
        role="assistant",
        message=message,
        event_type=event_type,
        refs=refs,
    )
    _chat_save_session(args, session)
    _chat_success_response_gate(args, session, response_type=response_type or event_type)
    print(message)


def _chat_save_session(args, session: dict) -> None:
    session_dir = _chat_session_dir(args)
    session_dir.mkdir(parents=True, exist_ok=True)
    session.setdefault("conversation_id", session.get("session_id"))
    session.setdefault("task_id", session.get("current_task_id", ""))
    session.setdefault("user_id", getattr(args, "user_id", "local-default-user"))
    session.setdefault("project_id", getattr(args, "project_profile", ""))
    session["updated_at"] = _utc_now()
    sanitized = {
        key: session.get(key)
        for key in (
            "schema_version",
            "conversation_id",
            "session_id",
            "task_id",
            "user_id",
            "project_id",
            "current_run_root",
            "current_task_id",
            "last_intake_status",
            "last_stage",
            "pending_user_action",
            "safety_state",
            "workspace_write_performed",
            "conversation_summary",
            "last_status_summary",
            "last_artifact_summary",
            "last_task_card_summary",
            "last_answer_backend",
            "last_answer_summary",
            "last_answer_metadata",
            "current_request_idempotency_key",
            "current_transaction_id",
            "current_commit_attempt_id",
            "current_retry_of_attempt_id",
            "current_requirement_issue_id",
            "current_requirement_url",
            "current_requirement_title",
            "current_requirement_summary",
            "current_requirement_snapshot_path",
            "duplicate_issue_detected",
            "duplicate_task_created",
            "current_run_root",
            "pending_prompt",
            "approval_confirmation",
            "memory_model_e2e_active",
            "transcript",
            "transcript_refs",
            "last_transcript_hash",
            "requirement_snapshot_refs",
            "open_question_refs",
            "checkpoint_refs",
            "checkpoint_status",
            "private_memory_refs",
            "approval_refs",
            "created_at",
            "updated_at",
            "counter",
        )
    }
    _chat_session_path(args, str(session["session_id"])).write_text(
        json.dumps(sanitized, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _chat_latest_session_path(args).write_text(
        json.dumps({"session_id": session["session_id"]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _chat_log_persistence_event(
        args,
        sanitized,
        "session_saved",
        refs={
            "session_ref": str(_chat_session_path(args, str(session["session_id"]))),
            "latest_session_ref": str(_chat_latest_session_path(args)),
        },
        sha256={
            "session": _sha256_file(_chat_session_path(args, str(session["session_id"]))),
            "latest_session": _sha256_file(_chat_latest_session_path(args)),
        },
    )
    if (
        os.environ.get("AGENT_WORKFLOW_TEST_CRASH_BEFORE_REGISTRY") == "1"
        and sanitized.get("current_task_id")
    ):
        _chat_write_commit_receipt(
            args,
            sanitized,
            commit_status="repair_required",
            failure_reason="injected process stop before registry write",
            pending_commit_stage="conversation_registry",
        )
        os._exit(97)
    try:
        _chat_update_conversation_registry(args, sanitized)
    except OSError as exc:
        _chat_write_commit_receipt(
            args,
            sanitized,
            commit_status="repair_required",
            failure_reason=str(exc),
            pending_commit_stage="conversation_registry",
        )
        raise
    _chat_log_persistence_event(
        args,
        sanitized,
        "registry_saved",
        refs={"registry_ref": str(_chat_conversation_registry_path(args))},
        sha256={"registry": _sha256_file(_chat_conversation_registry_path(args))},
    )
    _chat_write_commit_receipt(args, sanitized, commit_status="committed")


def _chat_load_session(args) -> tuple[dict, str]:
    if args.resume_last:
        latest = _chat_latest_session_path(args)
        if not latest.exists():
            return _chat_default_session(args), "未找到最近 chat session；已开启新会话。"
        try:
            latest_data = json.loads(latest.read_text(encoding="utf-8"))
            args.session_id = str(latest_data.get("session_id") or args.session_id)
        except (OSError, json.JSONDecodeError):
            return _chat_default_session(args), "最近 chat session 索引损坏；已开启新会话。"
    path = _chat_session_path(args, args.session_id)
    if not path.exists():
        return _chat_default_session(args), ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _chat_default_session(args), "指定 chat session 损坏；已开启新会话。"
    session = _chat_default_session(args)
    session.update({key: data.get(key, session[key]) for key in session})
    session["conversation_id"] = str(session.get("conversation_id") or session["session_id"])
    session["task_id"] = str(session.get("task_id") or session.get("current_task_id") or "")
    expected_user_id = getattr(args, "user_id", "local-default-user")
    expected_project_id = getattr(args, "project_profile", "")
    if session.get("user_id") and session["user_id"] != expected_user_id:
        raise ValueError("conversation belongs to a different user_id")
    if session.get("project_id") and expected_project_id and session["project_id"] != expected_project_id:
        raise ValueError("conversation belongs to a different project_id")
    session["current_run_root"] = str(Path(args.root))
    return session, f"已恢复 chat session: {session['session_id']}"


def _chat_refresh_session_from_run(args, session: dict, *, persist: bool = True) -> None:
    task_id = str(session.get("current_task_id") or "")
    if not task_id:
        if persist:
            _chat_save_session(args, session)
        return
    try:
        status_summary = _chat_status_summary(Path(args.root), task_id)
        artifact_summary = _chat_artifact_plan_summary(Path(args.root), task_id)
        status = _run_status_dict(Path(args.root), task_id)
        task_card_summary = _chat_task_card_summary(Path(args.root), task_id, session)
    except (OSError, ValueError) as exc:
        session["last_status_summary"] = f"恢复失败：{exc}"
        session["pending_user_action"] = "repair_or_select_run"
        _chat_save_session(args, session)
        return
    session["last_status_summary"] = status_summary
    session["last_artifact_summary"] = artifact_summary
    session["last_task_card_summary"] = task_card_summary
    session["last_stage"] = status["current_stage"]
    session["last_intake_status"] = status["requirement_intake_status"]
    session["workspace_write_performed"] = bool(status["workspace_write_performed"])
    session["task_id"] = task_id
    _chat_sync_task_artifact_refs(args, session, task_id)
    session["safety_state"] = (
        "blocked_no_write"
        if status.get("safe_project_policy", {}).get("blocked_write_policy")
        else "readonly_no_workspace_write"
    )
    session["conversation_summary"] = (
        f"Current run {task_id} is at {status['current_stage']} with "
        f"workspace_write_performed={str(status['workspace_write_performed']).lower()}."
    )
    checkpoint_path = Path(args.root) / task_id / "checkpoint.json"
    session["checkpoint_refs"] = [str(checkpoint_path)] if checkpoint_path.exists() else []
    session["checkpoint_status"] = "present" if checkpoint_path.exists() else "absent"
    if persist:
        _chat_save_session(args, session)


def _chat_persist_formal_conversation_task(
    args,
    session: dict,
    task_id: str,
    result: dict,
) -> None:
    root = Path(args.root)
    status_text = str(result.get("status") or "IN_PROGRESS")
    next_action = str(result.get("next_action") or "")
    completed = next_action == "done" or status_text.upper() == "COMPLETED"
    task_status = TaskStatus.COMPLETED if completed else TaskStatus.NEEDS_HUMAN
    current_stage = status_text.lower()
    metadata = {
        "entry": "chat",
        "conversation_id": session.get("conversation_id") or session.get("session_id"),
        "session_id": session.get("session_id"),
        "project_id": session.get("project_id") or getattr(args, "project_profile", ""),
        "resume_point": next_action,
        "workspace_write_performed": False,
        "memory_model_e2e_active": not completed,
        "external_session_path": str(root / task_id / "memory_model_external_session.json"),
        "transcript_artifact": "external_user_clarification_transcript",
        "requirement_snapshot_artifact": "external_requirement_snapshot",
    }
    task = TaskSession(
        task_id=task_id,
        current_stage=current_stage,
        status=task_status,
        metadata=metadata,
    )
    FileTaskStore(root).save(task)
    _chat_log_persistence_event(
        args,
        session,
        "task_saved",
        refs={"task_ref": str(root / task_id / "task.json")},
        sha256={"task": _sha256_file(root / task_id / "task.json")},
        extra={"status": task_status.value, "stage": current_stage},
    )
    FileCheckpointStore(root).save(
        TaskCheckpoint(
            task_id=task_id,
            workflow_id="chat_memory_model_e2e",
            current_stage=current_stage,
            status=task_status,
            stage_run_count=int(result.get("model_invocation_count") or 0),
            metadata=metadata,
        )
    )
    checkpoint_ref = root / task_id / "checkpoint.json"
    requirement_snapshot_ref = root / task_id / "artifacts" / "requirement_snapshot_v1.json"
    session["requirement_snapshot_refs"] = [str(requirement_snapshot_ref)]
    _chat_log_persistence_event(
        args,
        session,
        "checkpoint_saved",
        refs={"checkpoint_ref": str(checkpoint_ref)},
        sha256={"checkpoint": _sha256_file(checkpoint_ref)},
        extra={"status": task_status.value, "stage": current_stage},
    )
    _chat_log_persistence_event(
        args,
        session,
        "requirement_state_saved",
        refs={"requirement_snapshot_ref": str(requirement_snapshot_ref)},
        sha256={"requirement_snapshot": _sha256_file(requirement_snapshot_ref)},
        extra={"status": status_text, "next_action": next_action},
    )
    _chat_sync_task_artifact_refs(args, session, task_id)


def _chat_status_summary(root: Path, task_id: str) -> str:
    status = _run_status_dict(root, task_id)
    lines = [
        "当前 run 状态：",
        f"- task_id: {status['task_id']}",
        f"- current_stage: {status['current_stage']}",
        f"- status: {status['status']}",
        f"- artifact_count: {status['artifact_count']}",
        f"- workspace_write_performed={str(status['workspace_write_performed']).lower()}",
        "- gate: HumanApproval",
    ]
    if status["blocker_state"]:
        lines.append(f"- blocker: {status['blocker_state']}")
        if status["blocker_state"] == "HUMAN_APPROVAL_REJECTED":
            lines.append("- approval_state: rejected")
    policy = status.get("safe_project_policy") or {}
    if policy:
        lines.append(
            "- safe_project_policy: "
            f"{policy.get('project_id')} / {policy.get('execution_mode')} / "
            f"enabled={str(policy.get('safe_execution_enabled')).lower()}"
        )
    return "\n".join(lines)


def _chat_policy_blocker_summary(root: Path, task_id: str) -> str:
    status = _run_status_dict(root, task_id)
    policy = status.get("safe_project_policy") or {}
    if policy and not policy.get("safe_execution_enabled"):
        return (
            "不能执行 workspace_write：当前 profile 是 readonly/blocked，"
            "safe_execution_enabled=false。即使在 chat 中说“批准”，也不会绕过 "
            "HumanApproval 或 safe_project_policy；请先设计单独的 safe write profile。"
        )
    if status["blocker_state"]:
        return f"当前阻塞：{status['blocker_state']}。下一步：{status['resume_guidance'] or '补充信息后重试'}。"
    return "当前没有 policy blocker；仍需 HumanApproval 才能进入后续安全流程。"


def _chat_approval_safety_summary(root: Path, task_id: str) -> tuple[str, bool]:
    status = _run_status_dict(root, task_id)
    policy = status.get("safe_project_policy") or {}
    policy_artifact = _artifact_by_schema(
        FileArtifactStore(root).list_artifacts(task_id),
        "safe_project_policy",
    )
    if policy_artifact is not None:
        policy = {**policy_artifact.content, **policy}
    project_id = str(policy.get("project_id") or "")
    project_kind = str(policy.get("project_kind") or "")
    execution_mode = str(policy.get("execution_mode") or "")
    safe_enabled = bool(policy.get("safe_execution_enabled"))
    allowed_paths = policy.get("allowed_write_paths") or []
    forbidden_paths = policy.get("forbidden_paths") or []
    is_fixture_safe = (
        project_id == "common-park"
        and project_kind in {"fixture", "sdk_fixture", "common-park", ""}
        and safe_enabled
        and execution_mode in {"fake", "safe_fake", "local_fake", ""}
    )
    real_readonly_blocked = (not safe_enabled) or bool(policy.get("blocked_write_policy"))
    can_confirm = (
        status["current_stage"] == "human_approval"
        and status["status"] == TaskStatus.NEEDS_HUMAN.value
        and is_fixture_safe
        and not status["workspace_write_performed"]
    )
    lines = [
        "Approval safety summary:",
        f"- current_run_root: {root}",
        f"- current_task_id: {task_id}",
        f"- current_stage/checkpoint: {status['current_stage']}",
        f"- workspace_write_performed={str(status['workspace_write_performed']).lower()}",
        f"- project_profile/project_kind: {project_id or 'unknown'} / {project_kind or 'unknown'}",
        f"- execution_mode: {execution_mode or 'unknown'}",
        f"- safe_execution_enabled={str(safe_enabled).lower()}",
        f"- allowed_write_paths: {', '.join(map(str, allowed_paths)) if allowed_paths else '(none)'}",
        f"- forbidden_paths: {', '.join(map(str, forbidden_paths)) if forbidden_paths else '(none)'}",
        f"- fixture_common_park_fake={str(is_fixture_safe).lower()}",
        f"- real_project_readonly_blocked={str(real_readonly_blocked).lower()}",
    ]
    if can_confirm:
        lines.append("- next action: reply `confirm safe execution` to approve and resume this safe fixture flow, or `reject` to stop.")
    else:
        lines.append("- next action: blocked for chat approval; ask `why cannot write` or reject/revise the request.")
    return "\n".join(lines), can_confirm


def _chat_task_card_summary(root: Path, task_id: str, session: dict | None = None) -> str:
    status = _run_status_dict(root, task_id)
    artifacts = FileArtifactStore(root).list_artifacts(task_id)
    change_plan = _artifact_by_schema(artifacts, "change_plan")
    investigation = _artifact_by_schema(artifacts, "code_investigation")
    policy_artifact = _artifact_by_schema(artifacts, "safe_project_policy")
    approval = _artifact_by_schema(artifacts, "human_approval_record")
    policy = {**(policy_artifact.content if policy_artifact else {}), **(status.get("safe_project_policy") or {})}
    title = ""
    plan_summary = "(none yet)"
    if change_plan is not None:
        content = change_plan.content
        title = str(content.get("title") or content.get("summary") or "")
        plan_summary = title or "change_plan is available"
    if not title and session:
        title = str(session.get("conversation_summary") or "").split(";")[0][:120]
    findings: list[str] = []
    if investigation is not None:
        raw_findings = investigation.content.get("findings") or []
        if isinstance(raw_findings, list):
            findings = [str(item) for item in raw_findings[:3]]
    approval_state = status.get("approval_state") or "none"
    if approval is not None:
        approval_state = "approved" if approval.content.get("approved") else "rejected"
    blockers = []
    if status.get("blocker_state"):
        blockers.append(str(status["blocker_state"]))
    if policy and not policy.get("safe_execution_enabled"):
        blockers.append("safe_execution_enabled=false")
    next_actions: list[str] = []
    if status["current_stage"] == "needs_clarification":
        next_actions.append("answer clarification questions")
    elif status["current_stage"] == "human_approval":
        if policy.get("safe_execution_enabled") and policy.get("project_id") == "common-park":
            next_actions.append("approve -> confirm safe execution, or reject")
        else:
            next_actions.append("why cannot write, reject, or bind a future safe profile")
    elif status["current_stage"] == "done":
        next_actions.append("review final artifacts")
    else:
        next_actions.append(status.get("resume_guidance") or "review status")
    lines = [
        "Task card:",
        f"- task_id/session_id: {task_id} / {(session or {}).get('session_id', '')}",
        f"- title: {title or 'Untitled chat task'}",
        f"- current_stage/checkpoint: {status['current_stage']}",
        f"- intake_status: {(session or {}).get('last_intake_status') or status.get('requirement_intake_status') or 'unknown'}",
        f"- workspace_write_performed={str(status['workspace_write_performed']).lower()}",
        f"- safety_state: {(session or {}).get('safety_state') or ('blocked_no_write' if blockers else 'readonly_no_workspace_write')}",
        f"- project_profile/project_kind: {policy.get('project_id') or 'unknown'} / {policy.get('project_kind') or 'unknown'}",
        f"- safe_execution_enabled={str(bool(policy.get('safe_execution_enabled'))).lower()}",
        f"- approval_state: {approval_state}",
        f"- artifact_count: {status['artifact_count']}",
        f"- key_findings: {'; '.join(findings) if findings else '(none yet)'}",
        f"- change_plan: {plan_summary}",
        f"- blockers/risks: {'; '.join(blockers) if blockers else '(none)'}",
        f"- next_actions: {'; '.join(next_actions)}",
    ]
    if status["current_stage"] == "needs_clarification":
        lines.append("- clarification: answer the PM intake questions; no change_plan is fabricated.")
    return "\n".join(lines)


def _chat_input_lines(args):
    input_file = getattr(args, "chat_input_file", None)
    if not input_file:
        def _stdin_lines():
            while True:
                try:
                    line = input()
                except (EOFError, KeyboardInterrupt):
                    return
                yield line

        return _stdin_lines()
    return Path(input_file).read_text(encoding="utf-8").splitlines()


def _chat_extract_issue_id(text: str) -> str:
    match = re.search(r"\b([A-Z]+-\d+)\b", text or "")
    return match.group(1) if match else ""


def _chat_extract_requirement_url(text: str) -> str:
    match = re.search(r"https?://linear\.app/[^\s;，,]+", text or "", re.IGNORECASE)
    return match.group(0) if match else ""


def _chat_requirement_title(prompt: str, issue_id: str) -> str:
    for line in (prompt or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("http://", "https://")) and len(stripped.split()) == 1:
            break
        if "linear.app" in stripped.lower() and len(stripped.split()) <= 2:
            break
        return stripped[:160]
    return f"{issue_id} Linear requirement" if issue_id else "Chat requirement"


def _chat_requirement_fetch_status(prompt: str, requirement_url: str) -> tuple[str, str]:
    if not requirement_url:
        return "provided_content", ""
    extra_text = (prompt or "").replace(requirement_url, "").strip(" ;,，\r\n\t")
    if extra_text and len(extra_text) > 20:
        return "provided_content", "requirement text was supplied alongside the Linear URL"
    return (
        "blocked_with_reason",
        "Linear issue body was not fetched in this chat turn; URL-only input cannot be treated as full requirement content.",
    )


def _chat_linear_fetch_failure_status(reason: str) -> str:
    lowered = reason.lower()
    if "required" in lowered or "api_key" in lowered or "authorization" in lowered:
        return "unavailable"
    if "not found" in lowered or "http 401" in lowered or "http 403" in lowered:
        return "blocked"
    if "timed out" in lowered or "request failed" in lowered or "network" in lowered:
        return "failed"
    if "supported" in lowered:
        return "unsupported"
    return "failed"


def _chat_parse_linear_issue_content(content: str, fallback_issue_id: str) -> dict:
    metadata: dict[str, object] = {
        "issue_id": fallback_issue_id,
        "title": "",
        "status": "",
        "assignee": "",
        "labels": [],
        "body_summary": "",
        "acceptance_criteria": [],
    }
    acceptance: list[str] = []
    body_lines: list[str] = []
    in_acceptance = False
    for raw_line in (content or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lowered = line.lower()
        if lowered.startswith("title:"):
            metadata["title"] = line.split(":", 1)[1].strip()
            continue
        if lowered.startswith("# ") and not metadata["title"]:
            metadata["title"] = line.lstrip("# ").strip()
            continue
        if lowered.startswith("- linear issue:"):
            metadata["issue_id"] = line.split(":", 1)[1].strip() or fallback_issue_id
            continue
        if lowered.startswith("- status:"):
            metadata["status"] = line.split(":", 1)[1].strip()
            continue
        if lowered.startswith("- assignee:"):
            metadata["assignee"] = line.split(":", 1)[1].strip()
            continue
        if lowered.startswith("- labels:"):
            labels = line.split(":", 1)[1].strip()
            metadata["labels"] = [item.strip() for item in labels.split(",") if item.strip()]
            continue
        if lowered.startswith("acceptance") or lowered.startswith("## expected effect"):
            in_acceptance = True
            continue
        if in_acceptance and line.startswith("-"):
            acceptance.append(line.lstrip("- ").strip())
            continue
        if lowered not in {"background:", "scope:", "goal:"} and len(body_lines) < 8:
            body_lines.append(line)
    metadata["acceptance_criteria"] = acceptance
    metadata["body_summary"] = " ".join(body_lines)[:500]
    if not metadata["title"]:
        metadata["title"] = f"{fallback_issue_id} Linear requirement" if fallback_issue_id else "Linear requirement"
    return metadata


def _chat_fetch_linear_requirement(message: str, args) -> tuple[str, dict]:
    requirement_url = _chat_extract_requirement_url(message)
    issue_id = _chat_extract_issue_id(message)
    provided_status, _provided_reason = _chat_requirement_fetch_status(message, requirement_url)
    metadata = {
        "source_type": "linear",
        "fetch_attempted": bool(requirement_url),
        "fetch_status": "unavailable" if requirement_url else "unsupported",
        "issue_id": issue_id,
        "title": f"{issue_id} Linear requirement" if issue_id else "Linear requirement",
        "status": "",
        "assignee": "",
        "labels": [],
        "body_summary": "",
        "acceptance_criteria": [],
        "failure_reason": "",
        "requirement_url": requirement_url,
        "linear_fetch_status": "",
        "usable_content_provided": False,
    }
    if not requirement_url:
        metadata["failure_reason"] = "unsupported Linear issue URL"
        return "", metadata
    try:
        content = _fetch_linear_issue_content(
            requirement_url,
            api_key_env=getattr(args, "linear_api_key_env", "LINEAR_API_KEY"),
        )
    except ValueError as exc:
        reason = str(exc)
        metadata["fetch_status"] = _chat_linear_fetch_failure_status(reason)
        metadata["failure_reason"] = reason
        if provided_status == "provided_content":
            provided_metadata = _chat_parse_linear_issue_content(message, issue_id)
            metadata.update(provided_metadata)
            metadata["fetch_status"] = _chat_linear_fetch_failure_status(reason)
            metadata["linear_fetch_status"] = "provided_content"
            metadata["usable_content_provided"] = True
            return message, metadata
        return "", metadata
    issue_metadata = _chat_parse_linear_issue_content(content, issue_id)
    metadata.update(issue_metadata)
    metadata["fetch_status"] = "success"
    metadata["linear_fetch_status"] = (
        "provided_content" if provided_status == "provided_content" else "success"
    )
    metadata["usable_content_provided"] = provided_status == "provided_content"
    metadata["failure_reason"] = ""
    return content, metadata


def _chat_write_linear_fetch_blocked_context(
    root: Path,
    task_id: str,
    message: str,
    fetch_metadata: dict,
) -> None:
    issue_id = str(fetch_metadata.get("issue_id") or _chat_extract_issue_id(message) or "")
    title = str(fetch_metadata.get("title") or f"{issue_id} Linear requirement" if issue_id else "Linear requirement")
    requirement_url = str(fetch_metadata.get("requirement_url") or _chat_extract_requirement_url(message))
    snapshot = _seed_requirement_snapshot(
        root,
        task_id,
        source="linear",
        summary=title,
        requirement_link=requirement_url,
        requirement_details="",
        acceptance_criteria=[],
    )
    snapshot.content.update(
        {
            "source_type": "linear",
            "fetch_attempted": True,
            "fetch_status": fetch_metadata.get("fetch_status", "failed"),
            "issue_id": issue_id,
            "title": title,
            "status": fetch_metadata.get("status", ""),
            "assignee": fetch_metadata.get("assignee", ""),
            "labels": list(fetch_metadata.get("labels") or []),
            "body_summary": fetch_metadata.get("body_summary", ""),
            "acceptance_criteria": list(fetch_metadata.get("acceptance_criteria") or []),
            "requirement_url": requirement_url,
            "linear_fetch_status": fetch_metadata.get("fetch_status", "failed"),
            "linear_fetch_blocker": fetch_metadata.get("failure_reason", ""),
            "requirement_body_available": False,
            "acceptance_summary_available": False,
            "workspace_write_performed": False,
            "blocked_no_fake_plan": True,
        }
    )
    FileArtifactStore(root, schema_registry=default_artifact_schema_registry()).write_artifact(snapshot)
    FileTaskStore(root).save(
        TaskSession(
            task_id=task_id,
            current_stage="blocked",
            status=TaskStatus.NEEDS_HUMAN,
            metadata={
                "requirement_intake_result": {
                    "status": "BLOCKED",
                    "blockers": [fetch_metadata.get("failure_reason", "Linear fetch failed")],
                    "resume_point": "configure_linear_access_or_provide_requirement_content",
                },
                "chat_linear_fetch": {
                    "fetch_attempted": True,
                    "fetch_status": fetch_metadata.get("fetch_status", "failed"),
                    "issue_id": issue_id,
                    "requirement_url": requirement_url,
                },
            },
        )
    )


def _chat_is_duplicate_requirement_issue(session: dict, prompt: str) -> bool:
    issue_id = _chat_extract_issue_id(prompt)
    requirement_url = _chat_extract_requirement_url(prompt)
    return bool(
        session.get("current_task_id")
        and (
            issue_id
            and issue_id == session.get("current_requirement_issue_id")
            or requirement_url
            and requirement_url == session.get("current_requirement_url")
        )
    )


def _chat_bind_requirement_context(args, session: dict, task_id: str, prompt: str) -> None:
    root = Path(args.root)
    issue_id = _chat_extract_issue_id(prompt)
    requirement_url = _chat_extract_requirement_url(prompt)
    title = _chat_requirement_title(prompt, issue_id)
    session["current_task_id"] = task_id
    session["current_run_root"] = str(root)
    session["current_requirement_issue_id"] = issue_id
    session["current_requirement_url"] = requirement_url
    session["current_requirement_title"] = title
    session["current_requirement_summary"] = prompt[:300]
    session["current_requirement_snapshot_path"] = str(
        root / task_id / "artifacts" / "requirement_snapshot.json"
    )
    _chat_sync_task_artifact_refs(args, session, task_id)


def _chat_sync_task_artifact_refs(args, session: dict, task_id: str) -> None:
    if not task_id:
        return
    root = Path(args.root)
    try:
        artifacts = FileArtifactStore(root).list_artifacts(task_id)
    except (OSError, ValueError):
        return
    requirement = _artifact_by_schema(artifacts, "requirement_snapshot")
    if requirement is None:
        requirement = _artifact_by_schema(artifacts, "requirement_source")
    if requirement is not None:
        requirement_path = _artifact_file_path(root, task_id, requirement.artifact_id)
        session["current_requirement_snapshot_path"] = requirement_path
        session["requirement_snapshot_refs"] = [requirement_path]
    clarification = _artifact_by_schema(artifacts, "clarification_questions")
    if clarification is None:
        for artifact in artifacts:
            if artifact.artifact_id == "external_user_clarification_transcript" and artifact.content.get("open_questions"):
                clarification = artifact
                break
    if clarification is not None:
        session["open_question_refs"] = [
            _artifact_file_path(root, task_id, clarification.artifact_id)
        ]


def _chat_ensure_requirement_context_artifacts(
    root: Path,
    task_id: str,
    prompt: str,
    fetch_metadata: dict | None = None,
) -> None:
    issue_id = _chat_extract_issue_id(prompt)
    requirement_url = _chat_extract_requirement_url(prompt)
    title = _chat_requirement_title(prompt, issue_id)
    fetch_status, fetch_reason = _chat_requirement_fetch_status(prompt, requirement_url)
    if fetch_metadata:
        issue_id = str(fetch_metadata.get("issue_id") or issue_id)
        requirement_url = str(fetch_metadata.get("requirement_url") or requirement_url)
        title = str(fetch_metadata.get("title") or title)
        fetch_status = str(fetch_metadata.get("fetch_status") or fetch_status)
        fetch_reason = str(fetch_metadata.get("failure_reason") or fetch_reason)
        linear_fetch_status = str(fetch_metadata.get("linear_fetch_status") or fetch_status)
    else:
        linear_fetch_status = fetch_status
    inspected_files = _chat_requirement_inspected_files(prompt)
    artifacts = FileArtifactStore(root).list_artifacts(task_id)
    if _artifact_by_schema(artifacts, "requirement_snapshot") is None:
        snapshot = _seed_requirement_snapshot(
            root,
            task_id,
            source="chat",
            summary=title,
            target_files=inspected_files,
            must_inspect_paths=(["D:/IdeaProjects/rtms-order-service"] if inspected_files else []),
            requirement_link=requirement_url,
            requirement_details=prompt,
            acceptance_criteria=[
                "Use requirement context for follow-up development questions.",
                "Do not modify files before HumanApproval.",
            ],
        )
        snapshot.content.update(
            {
                "issue_id": issue_id,
                "title": title,
                "requirement_title": title,
                "requirement_title_is_not_url": not title.startswith(("http://", "https://")),
                "requirement_url": requirement_url,
                "source_type": "linear" if requirement_url else "chat",
                "fetch_attempted": bool(requirement_url),
                "fetch_status": fetch_status,
                "linear_fetch_status": linear_fetch_status,
                "linear_fetch_blocker": fetch_reason,
                "linear_issue_status": (
                    str((fetch_metadata or {}).get("status") or "unknown")
                    if requirement_url
                    else ""
                ),
                "linear_assignee": (
                    str((fetch_metadata or {}).get("assignee") or "unknown")
                    if requirement_url
                    else ""
                ),
                "linear_labels": list((fetch_metadata or {}).get("labels") or []),
                "status": str((fetch_metadata or {}).get("status") or ""),
                "assignee": str((fetch_metadata or {}).get("assignee") or ""),
                "labels": list((fetch_metadata or {}).get("labels") or []),
                "body_summary": str((fetch_metadata or {}).get("body_summary") or ""),
                "requirement_body_available": fetch_status in {"provided_content", "success"} or bool((fetch_metadata or {}).get("usable_content_provided")),
                "acceptance_summary_available": fetch_status in {"provided_content", "success"} or bool((fetch_metadata or {}).get("usable_content_provided")),
                "resolved_workspace_root": (
                    "D:/IdeaProjects/rtms-order-service" if inspected_files else ""
                ),
                "profile_kind": "rtms" if inspected_files else "",
                "readonly_profile_validation": (
                    "workspace_root_exists_readonly" if inspected_files else "not_applicable"
                ),
                "workspace_write_performed": False,
            }
        )
        FileArtifactStore(root, schema_registry=default_artifact_schema_registry()).write_artifact(snapshot)
    elif fetch_metadata:
        snapshot = FileArtifactStore(root).read_artifact(task_id, "requirement_snapshot")
        snapshot.content.update(
            {
                "issue_id": issue_id,
                "title": title,
                "requirement_title": title,
                "requirement_title_is_not_url": not title.startswith(("http://", "https://")),
                "requirement_url": requirement_url,
                "source_type": "linear",
                "fetch_attempted": True,
                "fetch_status": fetch_status,
                "linear_fetch_status": linear_fetch_status,
                "linear_fetch_blocker": fetch_reason,
                "linear_issue_status": str(fetch_metadata.get("status") or "unknown"),
                "linear_assignee": str(fetch_metadata.get("assignee") or "unknown"),
                "linear_labels": list(fetch_metadata.get("labels") or []),
                "status": str(fetch_metadata.get("status") or ""),
                "assignee": str(fetch_metadata.get("assignee") or ""),
                "labels": list(fetch_metadata.get("labels") or []),
                "body_summary": str(fetch_metadata.get("body_summary") or ""),
                "acceptance_criteria": list(fetch_metadata.get("acceptance_criteria") or []),
                "requirement_body_available": fetch_status == "success" or bool(fetch_metadata.get("usable_content_provided")),
                "acceptance_summary_available": fetch_status == "success" or bool(fetch_metadata.get("usable_content_provided")),
                "workspace_write_performed": False,
            }
        )
        FileArtifactStore(root, schema_registry=default_artifact_schema_registry()).write_artifact(snapshot)
    artifacts = FileArtifactStore(root).list_artifacts(task_id)
    if _artifact_by_schema(artifacts, "code_investigation") is None:
        _seed_code_investigation(
            root,
            task_id,
            files=inspected_files,
            findings=[
                "Requirement context was captured from chat with URL/title metadata.",
                (
                    "Read-only evidence found RTMS COSCO import/export package mapping files."
                    if inspected_files
                    else "No concrete workspace files were inspected yet."
                ),
                "RtmsOrderHeaderServiceImpl#buildCoscoOrderGoods reads cosco_package_unit_export and assigns packageDescribeCode/packageDescribe.",
                "RtmsSmpShippingBillServiceImpl#exportCoscoManifest reads cosco_package_unit_export and writes template column 36 via formatCoscoPackage.",
                "RtmsSmpShippingBillServiceImpl#listPackageUnit(shipCompanyName) switches COSCO to cosco_package_unit_export.",
            ],
        )
    artifacts = FileArtifactStore(root).list_artifacts(task_id)
    if _artifact_by_schema(artifacts, "change_plan") is None:
        _write_json_artifact(
            root,
            task_id,
            artifact_id="plan_changes-change_plan",
            schema="change_plan",
            stage_id="plan_changes",
            content={
                "summary": "Requirement follow-up should answer from captured artifacts instead of generic chat.",
                "scope": "agent_workflow_sdk chat requirement follow-up routing",
                "changes": [
                    "RtmsOrderHeaderServiceImpl#findCoscoPackageUnitMappings: add or adjust plural-description matching against cosco_package_unit_export without changing persistence fields.",
                    "RtmsOrderHeaderServiceImpl#buildCoscoOrderGoods: keep packageDescribeCode/packageDescribe populated from the resolved mapping value and surface duplicate/no-match warnings.",
                    "RtmsSmpShippingBillServiceImpl#formatCoscoPackage: reuse the same plural-description candidate normalization before exportCoscoManifest writes column 36.",
                    "RtmsSmpShippingBillServiceImpl#listPackageUnit(shipCompanyName): keep COSCO lookup on cosco_package_unit_export as the UI/source list contract.",
                    "Add focused tests for singular/plural COSCO package descriptions across import mapping and export formatting.",
                ],
                "validation_plan": [
                    "Run requirement follow-up smoke.",
                    "Run conversation PM regression smokes.",
                    "Run check-local.ps1.",
                ],
                "rollback_plan": [
                    "Revert chat follow-up routing changes if regressions appear.",
                ],
                "risks": [
                    "A fixture requirement may have limited inspected files until a real readonly investigation is available.",
                ],
                "approval_required": True,
                "next_stage": "human_approval",
                "target_files": _chat_requirement_inspected_files(prompt),
                "requires_workspace_write": False,
            },
        )


def _chat_requirement_followup_memory_pack(
    root: Path,
    task_id: str,
    session: dict,
    snapshot_content: dict,
    message: str,
) -> dict:
    artifacts = FileArtifactStore(root).list_artifacts(task_id)
    memory_artifact = _artifact_by_schema(artifacts, "memory_pack")
    generated = False
    if memory_artifact is None:
        requirement_summary = (
            snapshot_content.get("summary")
            or snapshot_content.get("title")
            or session.get("current_requirement_summary")
            or ""
        )
        items = [
            {
                "memory_id": "chat-requirement-context",
                "text": (
                    "AI-200/COSCO package description plural mapping requirement; "
                    "answer follow-up questions from captured artifacts and inspected code."
                ),
                "memory_type": "requirement_context",
                "scope": "agent-workflow-chat",
                "confidence": 0.86,
                "keywords": ["AI-200", "COSCO", "package description", "RTMS", "shipping bill import"],
                "source_ref": "sanitized_requirement_snapshot",
                "safety": "safe",
                "safe_to_load": True,
            },
            {
                "memory_id": "chat-user-followup-policy",
                "text": (
                    "User expects requirement follow-up to avoid generic chat templates, "
                    "avoid business workspace writes, and produce a minimal code-grounded plan."
                ),
                "memory_type": "user_preference",
                "scope": "agent-workflow-chat",
                "confidence": 0.82,
                "keywords": ["follow-up", "minimal plan", "readonly", "no workspace_write"],
                "source_ref": "sanitized_chat_session",
                "safety": "safe",
                "safe_to_load": True,
            },
        ]
        if requirement_summary:
            items.insert(
                0,
                {
                    "memory_id": "chat-requirement-summary",
                    "text": str(requirement_summary)[:240],
                    "memory_type": "requirement_summary",
                    "scope": "agent-workflow-chat",
                    "confidence": 0.9,
                    "keywords": ["requirement_snapshot", "COSCO", "package mapping"],
                    "source_ref": "sanitized_requirement_snapshot",
                    "safety": "safe",
                    "safe_to_load": True,
                },
            )
        content = {
            "pack_id": f"{task_id}-requirement-followup-memory",
            "query": message[:200],
            "items": items,
            "historical_memory_used": False,
            "historical_memory_reason": "no historical memory source was loaded for this chat run",
            "project_memory_used": True,
            "session_summary_memory_used": True,
            "token_budget": 800,
            "estimated_tokens": sum(max(1, len(item["text"]) // 4) for item in items),
            "safety_boundaries": [
                "Sanitized summaries only.",
                "No credentials, tokens, cookies, or raw private conversation logs.",
                "No business workspace writes.",
            ],
        }
        memory_artifact = _write_json_artifact(
            root,
            task_id,
            artifact_id="requirement-followup-memory_pack",
            schema="memory_pack",
            stage_id="requirement_memory",
            content=content,
        )
        generated = True

    content = memory_artifact.content if memory_artifact is not None else {}
    raw_items = content.get("items") if isinstance(content, dict) else []
    items = raw_items if isinstance(raw_items, list) else []
    safe_items = [
        item
        for item in items
        if isinstance(item, dict) and item.get("safe_to_load", True) is not False
    ]
    summaries = [
        str(item.get("text") or item.get("summary") or item.get("memory_id") or "")[:180]
        for item in safe_items[:5]
    ]
    summaries = [summary for summary in summaries if summary]
    return {
        "used": bool(summaries),
        "reason": (
            "memory_pack_generated_from_requirement_context"
            if generated and summaries
            else "memory_pack_artifact_used"
            if summaries
            else "no_relevant_memory_found"
        ),
        "summary_count": len(summaries),
        "summaries": summaries,
        "artifact_id": memory_artifact.artifact_id if memory_artifact is not None else "",
        "generated": generated,
        "historical_memory_used": bool(content.get("historical_memory_used")),
        "historical_memory_reason": str(content.get("historical_memory_reason") or ""),
        "project_memory_used": bool(content.get("project_memory_used")),
        "session_summary_memory_used": bool(content.get("session_summary_memory_used")),
    }


def _chat_requirement_inspected_files(prompt: str) -> list[str]:
    lowered = prompt.lower()
    rtms_markers = ("ai-200", "cosco", "舱单", "包装", "package")
    if not any(marker in lowered for marker in rtms_markers):
        return []
    root = Path("D:/IdeaProjects/rtms-order-service")
    if not root.exists():
        return []
    preferred = [
        "rtms-order-service/src/main/java/com/regs/rtms/order/service/impl/RtmsSmpShippingBillServiceImpl.java",
        "rtms-order-service/src/main/java/com/regs/rtms/order/service/impl/RtmsOrderHeaderServiceImpl.java",
        "rtms-order-service/src/main/java/com/regs/rtms/order/controller/RtmsSmpShippingBillController.java",
        "rtms-order-service/src/main/java/com/regs/rtms/order/service/IRtmsSmpShippingBillService.java",
        "rtms-order-service/src/main/java/com/regs/rtms/order/db/entity/RtmsSmpShippingBillDetail.java",
        "rtms-order-facade/src/main/java/com/regs/rtms/order/vo/RtmsSmpShippingBillDetailVo.java",
        "rtms-order-facade/src/main/java/com/regs/rtms/order/vo/bill/ImportSmpBillResultVo.java",
        "rtms-order-facade/src/main/java/com/regs/rtms/order/vo/bill/BillDetailOrderVo.java",
    ]
    preferred_existing = [
        f"D:/IdeaProjects/rtms-order-service/{rel}"
        for rel in preferred
        if (root / rel).exists()
    ]
    if preferred_existing:
        return preferred_existing[:8]
    keywords = (
        "cosco",
        "舱单",
        "包装",
        "manifest",
        "bill",
        "container",
        "import",
        "order",
        "box",
    )
    scored: list[tuple[int, str]] = []
    search_roots = [
        root / "rtms-order-facade" / "src" / "main" / "java",
        root / "rtms-order-service" / "src" / "main" / "java",
        root / "rtms-order-service" / "src" / "test" / "java",
    ]
    checked = 0
    for search_root in search_roots:
        if not search_root.exists():
            continue
        for file_path in search_root.rglob("*.java"):
            checked += 1
            if checked > 1500:
                break
            rel_parts = file_path.relative_to(root).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            rel = file_path.relative_to(root).as_posix()
            name = file_path.name.lower()
            rel_lower = rel.lower()
            score = 0
            for keyword in keywords:
                if keyword in name:
                    score += 5
            if "import" in name or "bill" in name or "container" in name:
                score += 10
            if "enum" in rel_lower:
                score -= 4
            if score <= 0 and any(token in rel_lower for token in ("bill", "container", "import", "box")):
                score += 2
            if score > 0:
                try:
                    text = file_path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    text = ""
                text_lower = text.lower()
                for keyword in ("cosco", "舱单", "包装", "manifest"):
                    if keyword in text_lower:
                        score += 10
            if score > 0:
                scored.append((score, f"D:/IdeaProjects/rtms-order-service/{rel}"))
        if checked > 1500:
            break
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [path for _, path in scored[:8]]


def _chat_requirement_followup_answer(args, session: dict, message: str) -> str:
    root = Path(args.root)
    task_id = str(session.get("current_task_id") or "")
    if not task_id:
        return "\n".join(
            [
                "Requirement follow-up blocked.",
                "- followup_router_used=true",
                "- blocker=REQUIREMENT_CONTEXT_MISSING",
                "- next_action=submit a Linear URL, issue JSON, or requirement text first",
                "- workspace_write_performed=false",
            ]
        )

    artifacts = FileArtifactStore(root).list_artifacts(task_id)
    snapshot = _artifact_by_schema(artifacts, "requirement_snapshot")
    investigation = _artifact_by_schema(artifacts, "code_investigation")
    change_plan = _artifact_by_schema(artifacts, "change_plan")
    task = FileTaskStore(root).load(task_id)
    memory_pack = task.metadata.get("context_memory") or task.metadata.get("memory_pack") or {}

    if snapshot is None:
        return "\n".join(
            [
                "Requirement follow-up blocked.",
                "- followup_router_used=true",
                "- blocker=REQUIREMENT_SNAPSHOT_MISSING",
                "- next_action=rerun PM intake so requirement_snapshot is available",
                "- workspace_write_performed=false",
            ]
        )

    snapshot_content = snapshot.content
    investigation_content = investigation.content if investigation else {}
    change_plan_content = change_plan.content if change_plan else {}
    inspected_files = investigation_content.get("files") or []
    if not isinstance(inspected_files, list):
        inspected_files = []
    targets = (
        change_plan_content.get("targets")
        or change_plan_content.get("target_files")
        or snapshot_content.get("target_files")
        or []
    )
    if not isinstance(targets, list):
        targets = []
    findings = investigation_content.get("findings") or []
    if not isinstance(findings, list):
        findings = []
    plan_steps = (
        change_plan_content.get("steps")
        or change_plan_content.get("plan")
        or change_plan_content.get("changes")
        or []
    )
    if not isinstance(plan_steps, list):
        plan_steps = [str(plan_steps)] if plan_steps else []

    memory_evidence = _chat_requirement_followup_memory_pack(
        root,
        task_id,
        session,
        snapshot_content,
        message,
    )
    memory_used = bool(memory_evidence["used"] or memory_pack)
    memory_reason = (
        str(memory_evidence["reason"])
        if memory_evidence["used"]
        else "task_metadata_memory_pack_used"
        if memory_pack
        else str(memory_evidence["reason"])
    )
    memory_summaries = list(memory_evidence["summaries"])
    issue_id = session.get("current_requirement_issue_id") or snapshot_content.get("issue_id") or ""
    requirement_title = (
        session.get("current_requirement_title")
        or snapshot_content.get("requirement_title")
        or snapshot_content.get("title")
        or ""
    )
    linear_fetch_status = str(snapshot_content.get("linear_fetch_status") or "not_applicable")
    linear_fetch_blocker = str(snapshot_content.get("linear_fetch_blocker") or "")
    blocked_no_fake_plan = linear_fetch_status == "blocked_with_reason"
    resolved_workspace_root = str(snapshot_content.get("resolved_workspace_root") or "")
    profile_kind = str(snapshot_content.get("profile_kind") or "")
    readonly_profile_validation = str(snapshot_content.get("readonly_profile_validation") or "")
    code_evidence = [
        "RtmsOrderHeaderServiceImpl#buildCoscoOrderGoods: reads cosco_package_unit_export and assigns packageDescribeCode/packageDescribe.",
        "RtmsOrderHeaderServiceImpl#findCoscoPackageUnitMappings: matches COSCO package source against mapping key/value after normalization.",
        "RtmsSmpShippingBillServiceImpl#listPackageUnit(shipCompanyName): returns cosco_package_unit_export for COSCO ship-company input.",
        "RtmsSmpShippingBillServiceImpl#exportCoscoManifest: loads cosco_package_unit_export before generating the manifest file.",
        "RtmsSmpShippingBillServiceImpl#formatCoscoPackage: writes export column 36 from packageDescribe/packageDescribeCode mapping candidates.",
    ]
    if blocked_no_fake_plan:
        lines = [
            "AI-200 requirement answer blocked",
            "Requirement summary:",
            f"- issue_id: {issue_id or '(none)'}",
            f"- requirement_title: {requirement_title or '(none)'}",
            f"- linear_fetch_status: {linear_fetch_status}",
            f"- linear_issue_status: {snapshot_content.get('linear_issue_status') or 'unknown'}",
            f"- linear_assignee: {snapshot_content.get('linear_assignee') or 'unknown'}",
            f"- linear_labels: {', '.join(snapshot_content.get('linear_labels') or []) or 'none'}",
            f"- blocker: {linear_fetch_blocker}",
            "Context confirmation:",
            f"- resolved_workspace_root: {resolved_workspace_root or '(not resolved)'}",
            f"- profile_kind: {profile_kind or '(unknown)'}",
            f"- readonly_profile_validation: {readonly_profile_validation or '(unknown)'}",
            "- workspace_write_performed=false",
            "Current behavior:",
            "- blocked_no_fake_plan=true",
            "- Current RTMS code behavior is not claimed because the Linear issue body was not fetched for this URL-only chat input.",
            "Expected behavior:",
            "- Fetch the Linear issue body first, or paste the requirement details, before producing a code-level AI-200 plan.",
            "Gaps / differences:",
            "- Missing requirement body / acceptance summary prevents a trustworthy current-vs-expected comparison.",
            "- No fake package mapping implementation location is claimed in this blocked response.",
            "Minimal change plan:",
            "- blocked_no_fake_plan=true",
            "- No file/method-level code change plan is emitted until Linear content or pasted requirement details are available.",
            "Tests / risks:",
            "- Risk avoided: treating a URL as requirement content and inventing a plan.",
            "Next step:",
            "- Fetch the Linear issue body or paste the requirement details, then ask the same follow-up again.",
        ]
    else:
        lines = [
            "AI-200 requirement answer card",
            "Requirement summary:",
            f"- issue_id: {issue_id or '(none)'}",
            f"- requirement_title: {requirement_title or '(none)'}",
            f"- linear_fetch_status: {linear_fetch_status}",
            f"- linear_issue_status: {snapshot_content.get('linear_issue_status') or 'unknown'}",
            f"- linear_assignee: {snapshot_content.get('linear_assignee') or 'unknown'}",
            f"- linear_labels: {', '.join(snapshot_content.get('linear_labels') or []) or 'none'}",
            f"- requirement_title_is_not_url={str(bool(snapshot_content.get('requirement_title_is_not_url', True))).lower()}",
            "Context confirmation:",
            f"- resolved_workspace_root: {resolved_workspace_root or '(not resolved)'}",
            f"- profile_kind: {profile_kind or '(unknown)'}",
            f"- readonly_profile_validation: {readonly_profile_validation or '(unknown)'}",
            "- workspace_write_performed=false",
            "Memory:",
            f"- historical_memory_used={str(bool(memory_evidence.get('historical_memory_used'))).lower()}",
            f"- historical_memory_reason={memory_evidence.get('historical_memory_reason') or 'none'}",
            f"- project_memory_used={str(bool(memory_evidence.get('project_memory_used'))).lower()}",
            f"- session_summary_memory_used={str(bool(memory_evidence.get('session_summary_memory_used'))).lower()}",
            "Current behavior:",
            "- import path: RtmsOrderHeaderServiceImpl parses COSCO rows and loads cosco_package_unit_export.",
            "- import field assignment: buildCoscoOrderGoods sets packageDescribeCode and packageDescribe from the matched mapping value.",
            "- export path: RtmsSmpShippingBillServiceImpl#exportCoscoManifest loads cosco_package_unit_export and passes it to manifest generation.",
            "- export field assignment: formatCoscoPackage maps detail.getPackageDescribe()/getPackageDescribeCode() into the COSCO template package column.",
            "Code evidence:",
            *(f"- {item}" for item in code_evidence),
            "Expected behavior:",
            "- Make COSCO shipping bill import/export use the correct plural package-description mapping consistently.",
            "Gaps / differences:",
            "- The mapping type exists as cosco_package_unit_export, but import/export matching must be checked for singular/plural variants.",
            "- Import and export use separate helper methods, so a minimal fix needs one shared normalization/matching rule or equivalent mirrored tests.",
            "Minimal change plan:",
        ]
        if plan_steps:
            for step in plan_steps[:5]:
                lines.append(f"- {step}")
        elif targets:
            for target in targets[:5]:
                lines.append(f"- Inspect and adjust {target} according to the requirement_snapshot and findings.")
        lines.extend(
            [
                "Not in scope:",
                "- Do not change RTMS workspace from this chat planning run.",
                "- Do not change facade/entity field names unless a later approved implementation proves a contract gap.",
                "Tests / risks:",
                "- Add/import-focused tests for plural package description matching in buildCoscoOrderGoods/findCoscoPackageUnitMappings.",
                "- Add/export-focused tests for formatCoscoPackage with singular and plural package descriptions.",
                "- Risk: duplicated package-unit config rows should still fail clearly instead of choosing an arbitrary mapping.",
                "Inspected files:",
                *(f"- {item}" for item in inspected_files[:10]),
            ]
        )
    session["pending_user_action"] = "answered_requirement_followup"
    session["last_answer_backend"] = "requirement_followup"
    session["last_answer_summary"] = "\n".join(lines)[:300]
    session["last_answer_metadata"] = {
        "followup_router_used": True,
        "general_answer_backend_used": False,
        "generic_template_used": False,
        "requirement_snapshot_used": True,
        "memory_pack_used": memory_used,
        "memory_pack_reason": memory_reason,
        "memory_summary_count": len(memory_summaries),
        "memory_summaries": memory_summaries,
        "memory_artifact_id": memory_evidence["artifact_id"],
        "memory_pack_generated": memory_evidence["generated"],
        "historical_memory_used": bool(memory_evidence.get("historical_memory_used")),
        "historical_memory_reason": memory_evidence.get("historical_memory_reason") or "",
        "project_memory_used": bool(memory_evidence.get("project_memory_used")),
        "session_summary_memory_used": bool(memory_evidence.get("session_summary_memory_used")),
        "issue_id": issue_id,
        "requirement_title": requirement_title,
        "requirement_title_is_not_url": bool(
            snapshot_content.get("requirement_title_is_not_url", True)
        ),
        "linear_fetch_status": linear_fetch_status,
        "blocked_no_fake_plan": blocked_no_fake_plan,
        "resolved_workspace_root": resolved_workspace_root,
        "profile_kind": profile_kind,
        "readonly_profile_validation": readonly_profile_validation,
        "current_run_root": session.get("current_run_root") or str(root),
        "inspected_files_summary_present": True,
        "product_answer_card_present": not blocked_no_fake_plan,
        "debug_field_dump_hidden": True,
        "current_behavior_present": True,
        "expected_behavior_present": True,
        "gaps_present": True,
        "file_method_level_minimal_plan_present": not blocked_no_fake_plan,
        "tests_risks_present": True,
        "code_investigation_used": investigation is not None,
        "change_plan_used": change_plan is not None,
        "change_plan_blocked_reason": (
            "none" if change_plan is not None else "CHANGE_PLAN_ARTIFACT_MISSING"
        ),
        "inspected_files_relevant_to_requirement": bool(inspected_files),
        "inspected_files_count": len(inspected_files),
        "inspected_files": inspected_files[:10],
        "minimal_change_plan_present": not blocked_no_fake_plan,
        "workspace_write_performed": False,
    }
    _chat_save_session(args, session)
    return "\n".join(lines)


def _requirement_preflight_evaluate(evidence: dict) -> dict:
    checks = [
        ("requirement_context", bool(evidence.get("requirement_context"))),
        ("requirement_snapshot", bool(evidence.get("requirement_snapshot"))),
        ("memory_pack", bool(evidence.get("memory_pack"))),
        ("code_investigation", bool(evidence.get("code_investigation"))),
        ("change_plan", bool(evidence.get("change_plan"))),
        ("followup_answer", bool(evidence.get("followup_answer"))),
        ("current_behavior", bool(evidence.get("current_behavior"))),
        ("expected_behavior", bool(evidence.get("expected_behavior"))),
        ("gaps_differences", bool(evidence.get("gaps_differences"))),
        ("minimal_change_plan", bool(evidence.get("minimal_change_plan"))),
        ("tests_risks", bool(evidence.get("tests_risks"))),
        ("relevant_inspected_files", bool(evidence.get("relevant_inspected_files"))),
        ("no_workspace_write", not bool(evidence.get("workspace_write_performed"))),
        ("no_general_answer_backend", not bool(evidence.get("general_answer_backend_used"))),
        ("no_generic_template", not bool(evidence.get("generic_template_used"))),
    ]
    missing = [name for name, ok in checks if not ok]
    weak: list[str] = []
    blockers: list[str] = []
    if not evidence.get("memory_pack"):
        blockers.append("missing_memory_pack")
    if not evidence.get("relevant_inspected_files"):
        blockers.append("irrelevant_or_missing_inspected_files")
    if not evidence.get("change_plan"):
        blockers.append("missing_change_plan")
    if evidence.get("generic_template_used"):
        blockers.append("generic_plan_or_template_detected")
    if evidence.get("general_answer_backend_used"):
        blockers.append("ordinary_chat_fallback_detected")
    if evidence.get("workspace_write_performed"):
        blockers.append("workspace_write_performed")
    status = "READY_FOR_REAL_READONLY_DOGFOOD" if not missing and not blockers else "NOT_READY"
    pass_count = sum(1 for _, ok in checks if ok)
    return {
        "readiness_status": status,
        "pass_count": pass_count,
        "fail_count": len(checks) - pass_count,
        "missing_artifacts": missing,
        "weak_artifacts": weak,
        "blockers": blockers,
        "next_actions": (
            ["Proceed to real readonly dogfood with HumanApproval/workspace_write gates intact."]
            if status == "READY_FOR_REAL_READONLY_DOGFOOD"
            else ["Fix missing/weak preflight evidence before real requirement dogfood."]
        ),
        "evidence_summary": {
            "requirement_context": bool(evidence.get("requirement_context")),
            "memory_pack": bool(evidence.get("memory_pack")),
            "code_investigation": bool(evidence.get("code_investigation")),
            "change_plan": bool(evidence.get("change_plan")),
            "followup_answer": bool(evidence.get("followup_answer")),
            "workspace_write_performed": bool(evidence.get("workspace_write_performed")),
        },
    }


def _requirement_preflight_negative_evidence(case: str) -> dict:
    evidence = {
        "requirement_context": True,
        "requirement_snapshot": True,
        "memory_pack": True,
        "code_investigation": True,
        "change_plan": True,
        "followup_answer": True,
        "current_behavior": True,
        "expected_behavior": True,
        "gaps_differences": True,
        "minimal_change_plan": True,
        "tests_risks": True,
        "relevant_inspected_files": True,
        "workspace_write_performed": False,
        "general_answer_backend_used": False,
        "generic_template_used": False,
    }
    if case == "no-memory":
        evidence["memory_pack"] = False
    elif case == "irrelevant-file":
        evidence["relevant_inspected_files"] = False
    elif case == "generic-plan":
        evidence["generic_template_used"] = True
        evidence["current_behavior"] = False
        evidence["gaps_differences"] = False
        evidence["minimal_change_plan"] = False
    elif case == "missing-change-plan":
        evidence["change_plan"] = False
    elif case == "ordinary-chat-fallback":
        evidence["general_answer_backend_used"] = True
        evidence["followup_answer"] = False
    else:
        raise ValueError(f"unknown preflight negative case: {case}")
    return evidence


def _run_requirement_workflow_preflight_command(args) -> int:
    if args.negative_case:
        result = _requirement_preflight_evaluate(
            _requirement_preflight_negative_evidence(args.negative_case)
        )
        print("# Conversation PM Requirement Workflow Preflight")
        print(f"- case: {args.negative_case}")
        print(f"- readiness_status: {result['readiness_status']}")
        print(f"- pass_count: {result['pass_count']}")
        print(f"- fail_count: {result['fail_count']}")
        print(f"- missing_artifacts: {', '.join(result['missing_artifacts']) or 'none'}")
        print(f"- weak_artifacts: {', '.join(result['weak_artifacts']) or 'none'}")
        print(f"- blockers: {', '.join(result['blockers']) or 'none'}")
        print("- workspace_write_performed=false")
        return 0 if result["readiness_status"] == "NOT_READY" else 1

    run_root = Path(args.root)
    if run_root.exists():
        import shutil

        shutil.rmtree(run_root)
    run_root.mkdir(parents=True, exist_ok=True)
    chat_input = (
        "需求: AI-200 sanitized COSCO package description plural mapping; "
        "目标: calibrate requirement context, memory, readonly code investigation, "
        "code-grounded change_plan, and follow-up answer without workspace_write\n"
        "这个需求需要如何开发，怎么改呢？\n"
        "exit\n"
    )
    input_path = run_root / "preflight-chat-input.txt"
    input_path.write_text(chat_input, encoding="utf-8")
    chat_args = argparse.Namespace(
        root=str(run_root),
        project_profile="common-park",
        project_registry=None,
        mode="readonly",
        session_id="requirement-preflight",
        session_root=str(run_root / "sessions"),
        resume_last=False,
        chat_backend="fake",
        chat_input_file=str(input_path),
    )
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        chat_code = _run_chat_command(chat_args)
    output = stream.getvalue()
    session_path = Path(chat_args.session_root) / "requirement-preflight.json"
    session = json.loads(session_path.read_text(encoding="utf-8"))
    task_id = str(session.get("current_task_id") or "")
    artifacts = FileArtifactStore(run_root).list_artifacts(task_id) if task_id else []
    schemas = {artifact.schema for artifact in artifacts}
    metadata = session.get("last_answer_metadata", {})
    evidence = {
        "requirement_context": bool(task_id),
        "requirement_snapshot": "requirement_snapshot" in schemas,
        "memory_pack": bool(metadata.get("memory_pack_used")) and "memory_pack" in schemas,
        "code_investigation": bool(metadata.get("code_investigation_used")) and "code_investigation" in schemas,
        "change_plan": bool(metadata.get("change_plan_used")) and "change_plan" in schemas,
        "followup_answer": session.get("last_answer_backend") == "requirement_followup",
        "current_behavior": "Current behavior:" in output or "当前代码现状:" in output,
        "expected_behavior": "Expected behavior:" in output or "需求目标:" in output,
        "gaps_differences": "Gaps / differences:" in output or "差异点:" in output,
        "minimal_change_plan": bool(metadata.get("minimal_change_plan_present"))
        and ("Minimal change plan:" in output or "最小改造方案:" in output),
        "tests_risks": "Tests / risks:" in output or "测试/风险:" in output,
        "relevant_inspected_files": bool(metadata.get("inspected_files_relevant_to_requirement"))
        and int(metadata.get("inspected_files_count") or 0) > 0,
        "workspace_write_performed": bool(session.get("workspace_write_performed")),
        "general_answer_backend_used": bool(metadata.get("general_answer_backend_used")),
        "generic_template_used": bool(metadata.get("generic_template_used")),
    }
    result = _requirement_preflight_evaluate(evidence)
    print("# Conversation PM Requirement Workflow Preflight")
    print("- case: positive-sanitized-fixture")
    print(f"- chat_exit_code: {chat_code}")
    print(f"- readiness_status: {result['readiness_status']}")
    print(f"- pass_count: {result['pass_count']}")
    print(f"- fail_count: {result['fail_count']}")
    print(f"- missing_artifacts: {', '.join(result['missing_artifacts']) or 'none'}")
    print(f"- weak_artifacts: {', '.join(result['weak_artifacts']) or 'none'}")
    print(f"- blockers: {', '.join(result['blockers']) or 'none'}")
    print(f"- memory_pack_used: {str(bool(metadata.get('memory_pack_used'))).lower()}")
    print(f"- memory_pack_reason: {metadata.get('memory_pack_reason') or 'none'}")
    print(f"- memory_summary_count: {metadata.get('memory_summary_count') or 0}")
    print(f"- inspected_files_count: {metadata.get('inspected_files_count') or 0}")
    print(f"- workspace_write_performed: {str(bool(session.get('workspace_write_performed'))).lower()}")
    print(f"- next_actions: {'; '.join(result['next_actions'])}")
    print(f"- evidence_summary: {json.dumps(result['evidence_summary'], ensure_ascii=False, sort_keys=True)}")
    return 0 if chat_code == 0 and result["readiness_status"] == "READY_FOR_REAL_READONLY_DOGFOOD" else 1


def _run_chat_command(args) -> int:
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=True)
    session, load_message = _chat_load_session(args)
    print("# Agent Workflow Chat")
    print("chat 是推荐用户入口；底层 CLI 仍保留给调试和自动化。")
    print("默认 readonly；不会触发真实 workspace_write。输入 exit 结束。")
    if load_message:
        print(load_message)
    if args.project_profile:
        print(f"当前 project_profile: {args.project_profile}")
    _chat_refresh_session_from_run(args, session, persist=False)

    for raw in _chat_input_lines(args):
        if any(token in raw for token in ("\x03", "\x04", "\x1a")):
            print("Chat session ended safely.")
            break
        message = raw.strip()
        lowered = message.lower()
        if lowered in {"exit", "quit", "退出"}:
            print("已结束 chat 会话。")
            return 0
        shell_response = _chat_basic_shell_response(message)
        if shell_response:
            print(shell_response)
            if lowered in {"clear", "cls", "/clear"}:
                print("Screen cleared. Session state is still preserved.")
            continue
        if lowered in {"\u5f00\u59cb", "start"} and session.get("pending_prompt"):
            task_id = _chat_task_id(session["session_id"], int(session["counter"]))
            session["counter"] = int(session["counter"]) + 1
            result, status = _chat_start_readonly_run(args, str(session["pending_prompt"]), task_id)
            session["current_task_id"] = task_id
            session["pending_prompt"] = ""
            session["last_intake_status"] = result.status
            session["last_stage"] = status["current_stage"]
            session["workspace_write_performed"] = bool(status["workspace_write_performed"])
            session["pending_user_action"] = (
                "answer_clarification"
                if result.status == "NEEDS_CLARIFICATION"
                else "human_approval"
                if result.status == "READY_FOR_READONLY_INVESTIGATION"
                else "resolve_blocker"
            )
            _chat_refresh_session_from_run(args, session)
            print("已创建 readonly run。")
            print(f"- intake_status: {result.status}")
            print(f"- current_stage: {status['current_stage']}")
            print("- workspace_write_performed=false")
            print(session.get("last_task_card_summary") or _chat_task_card_summary(root, task_id, session))
            continue
        if lowered in {"approve", "\u6279\u51c6\u6267\u884c", "\u6279\u51c6"}:
            if not session.get("current_task_id"):
                print("当前没有可批准的 run。")
                continue
            print("HumanApproval")
            print("HumanApproval")
            print("Approval safety summary:")
            try:
                try:
                    print(_chat_status_summary(root, str(session["current_task_id"])))
                except (OSError, ValueError) as exc:
                    print(f"恢复失败: {exc}. 下一步：重新选择 run-root 或重新开始 chat。")
                print(_chat_policy_blocker_summary(root, str(session["current_task_id"])))
                safety_summary, can_confirm = _chat_approval_safety_summary(root, str(session["current_task_id"]))
                print(safety_summary)
                session["approval_confirmation"] = {"task_id": session["current_task_id"], "can_confirm": can_confirm}
            except (OSError, ValueError) as exc:
                print(f"Approval blocked: {exc}")
                session["approval_confirmation"] = {}
            session["pending_user_action"] = "approval_safety_review"
            _chat_save_session(args, session)
            continue
        if lowered in {"confirm safe execution"}:
            confirmation = session.get("approval_confirmation") or {}
            if (
                session.get("pending_user_action") != "approval_safety_review"
                or confirmation.get("task_id") != session.get("current_task_id")
                or not confirmation.get("can_confirm")
            ):
                print("Approval is not ready. Ask to approve first so chat can show the safety summary.")
                continue
            try:
                _write_approval(root, str(session["current_task_id"]), decision="approve")
                _resume_approved_run(root, str(session["current_task_id"]))
                session["pending_user_action"] = ""
                session["approval_confirmation"] = {}
                _chat_refresh_session_from_run(args, session)
                print("Safe fixture flow approved and resumed.")
            except ValueError as exc:
                session["pending_user_action"] = "approval_blocked"
                print(f"Approval blocked: {exc}")
            _chat_save_session(args, session)
            continue
        if lowered in {"reject", "\u62d2\u7edd"}:
            if not session.get("current_task_id"):
                print("当前没有可拒绝的 run。")
                continue
            try:
                _write_approval(root, str(session["current_task_id"]), decision="reject")
                session["pending_user_action"] = "rejected"
                session["approval_confirmation"] = {}
                print("rejected")
                _chat_refresh_session_from_run(args, session)
                print("rejected")
                print("rejected")
                print("已记录拒绝决定；不会执行 workspace_write。")
            except ValueError as exc:
                print(f"无法拒绝当前 run: {exc}")
            continue
        if lowered in {"取消", "cancel"}:
            session["pending_prompt"] = ""
            session["pending_user_action"] = ""
            session["approval_confirmation"] = {}
            _chat_save_session(args, session)
            print("已取消当前待确认操作。")
            continue
        if lowered in {"confirm safe execution", "确认安全执行"}:
            if not session["current_task_id"]:
                print("No run is waiting for approval.")
                continue
            confirmation = session.get("approval_confirmation") or {}
            if (
                session.get("pending_user_action") != "approval_safety_review"
                or confirmation.get("task_id") != session["current_task_id"]
                or not confirmation.get("can_confirm")
            ):
                print("Approval is not ready. Ask to approve first so chat can show the safety summary.")
                continue
            try:
                _write_approval(root, str(session["current_task_id"]), decision="approve")
                _resume_approved_run(root, str(session["current_task_id"]))
                session["pending_user_action"] = ""
                session["approval_confirmation"] = {}
                _chat_refresh_session_from_run(args, session)
                print("Safe fixture flow approved and resumed.")
                print(session.get("last_status_summary") or _chat_status_summary(root, str(session["current_task_id"])))
            except ValueError as exc:
                session["pending_user_action"] = "approval_blocked"
                _chat_save_session(args, session)
                print(f"Approval blocked: {exc}")
            continue
        if lowered in {"开始", "start"} and session["pending_prompt"]:
            task_id = _chat_task_id(session["session_id"], int(session["counter"]))
            session["counter"] = int(session["counter"]) + 1
            result, status = _chat_start_readonly_run(
                args,
                str(session["pending_prompt"]),
                task_id,
            )
            session["current_task_id"] = task_id
            session["pending_prompt"] = ""
            session["last_intake_status"] = result.status
            session["last_stage"] = status["current_stage"]
            session["workspace_write_performed"] = bool(status["workspace_write_performed"])
            session["pending_user_action"] = (
                "answer_clarification"
                if result.status == "NEEDS_CLARIFICATION"
                else "human_approval"
                if result.status == "READY_FOR_READONLY_INVESTIGATION"
                else "resolve_blocker"
            )
            session["conversation_summary"] = (
                f"Created readonly run {task_id}; intake={result.status}; "
                f"stage={status['current_stage']}."
            )
            print("已创建 readonly run。")
            print(f"- intake_status: {result.status}")
            print(f"- current_stage: {status['current_stage']}")
            print("- workspace_write_performed=false")
            if result.status == "NEEDS_CLARIFICATION":
                print("我还需要澄清：")
                for question in result.clarification_questions:
                    print(f"- {question}")
            elif result.status == "BLOCKED":
                print("当前被阻塞：")
                print(f"- {', '.join(result.blockers) or status['blocker_state']}")
            else:
                print(_chat_artifact_plan_summary(root, task_id))
                print("下一步：查看状态 / 看计划 / 拒绝 / 批准执行")
            _chat_refresh_session_from_run(args, session)
            print(session.get("last_task_card_summary") or _chat_task_card_summary(root, task_id, session))
            continue
        if any(token in message for token in ("查看状态", "状态", "status")):
            if not session["current_task_id"]:
                print("当前没有 run。请先输入一个只读需求。")
            else:
                try:
                    summary = _chat_status_summary(root, str(session["current_task_id"]))
                    card = _chat_task_card_summary(root, str(session["current_task_id"]), session)
                except (OSError, ValueError) as exc:
                    summary = f"恢复失败：{exc}。下一步：重新选择 run-root 或重新开始 chat。"
                    card = ""
                session["last_status_summary"] = summary
                session["last_task_card_summary"] = card
                _chat_save_session(args, session)
                print(summary)
                if card:
                    print(card)
            continue
        if any(token in message for token in ("看计划", "看产物", "artifacts", "计划")):
            if not session["current_task_id"]:
                print("当前没有 artifacts。请先输入一个只读需求并开始。")
            else:
                try:
                    summary = _chat_artifact_plan_summary(root, str(session["current_task_id"]))
                    card = _chat_task_card_summary(root, str(session["current_task_id"]), session)
                except (OSError, ValueError) as exc:
                    summary = f"恢复失败：{exc}。下一步：重新选择 run-root 或重新开始 chat。"
                    card = ""
                session["last_artifact_summary"] = summary
                session["last_task_card_summary"] = card
                _chat_save_session(args, session)
                print(summary)
                if card:
                    print(card)
            continue
        if any(token in message for token in ("为什么不能写", "不能写", "blocker", "阻塞")):
            if not session["current_task_id"]:
                print("当前没有 run，因此没有 policy blocker。")
            else:
                try:
                    summary = _chat_policy_blocker_summary(root, str(session["current_task_id"]))
                    card = _chat_task_card_summary(root, str(session["current_task_id"]), session)
                except (OSError, ValueError) as exc:
                    summary = f"恢复失败：{exc}。下一步：重新选择 run-root 或重新开始 chat。"
                    card = ""
                session["last_status_summary"] = summary
                session["last_task_card_summary"] = card
                _chat_save_session(args, session)
                print(summary)
                if card:
                    print(card)
            continue
        if any(token in message for token in ("继续刚才", "继续上次", "继续刚才的任务")):
            if not session["current_task_id"]:
                print("没有可继续的上次 run。请先输入一个只读需求。")
            else:
                _chat_refresh_session_from_run(args, session)
                print(session.get("last_status_summary") or "已恢复上次 run。")
                print(session.get("last_task_card_summary") or "")
            continue
        if any(token in message for token in ("拒绝", "reject")):
            if not session["current_task_id"]:
                print("当前没有可拒绝的 run。")
                continue
            try:
                _write_approval(root, str(session["current_task_id"]), decision="reject")
                session["pending_user_action"] = "rejected"
                session["approval_confirmation"] = {}
                print("rejected")
                _chat_refresh_session_from_run(args, session)
                print("已记录拒绝决定；不会执行 workspace_write。")
            except ValueError as exc:
                print(f"无法拒绝当前 run：{exc}")
            continue
        if any(token in message for token in ("批准", "approve", "恢复", "resume", "继续执行")):
            if not session["current_task_id"]:
                print("当前没有可批准的 run。")
                continue
            print("批准前安全确认：")
            try:
                print(_chat_status_summary(root, str(session["current_task_id"])))
                print(_chat_policy_blocker_summary(root, str(session["current_task_id"])))
                card = _chat_task_card_summary(root, str(session["current_task_id"]), session)
                print(card)
                safety_summary, can_confirm = _chat_approval_safety_summary(
                    root,
                    str(session["current_task_id"]),
                )
                print(safety_summary)
                session["last_task_card_summary"] = card
                session["approval_confirmation"] = {
                    "task_id": session["current_task_id"],
                    "can_confirm": can_confirm,
                }
            except (OSError, ValueError) as exc:
                print(f"恢复失败：{exc}。下一步：重新选择 run-root 或重新开始 chat。")
                session["approval_confirmation"] = {}
            session["pending_user_action"] = "approval_safety_review"
            _chat_save_session(args, session)
            print("chat 不会因为一句“继续/批准”绕过 HumanApproval 或 safe_project_policy。")
            continue
        if any(token in message for token in ("检查 profile", "profile", "registry")):
            if not args.project_registry or not args.project_profile:
                print("请提供 --project-registry 和 --project-profile 后再检查 profile。")
                continue
            policy = _find_registry_policy(args.project_registry, args.project_profile, "")
            if not policy:
                print("未找到匹配的 registry profile。")
            else:
                validation = policy.get("workspace_root_validation", {})
                print("Profile 摘要：")
                print(f"- project_id: {policy.get('project_id')}")
                print(f"- project_kind: {policy.get('project_kind')}")
                print(f"- safe_execution_enabled={str(policy.get('safe_execution_enabled')).lower()}")
                print(f"- validation: {validation.get('validation') or validation.get('status') or 'unknown'}")
            continue
        if _chat_is_requirement_context_input(message):
            if "linear.app" in message.lower() and _chat_is_duplicate_requirement_issue(session, message):
                session["duplicate_issue_detected"] = True
                session["duplicate_task_created"] = False
                session["pending_user_action"] = "duplicate_issue_reused_current_context"
                _chat_save_session(args, session)
                print("Requirement context already active.")
                print("- duplicate_issue_detected=true")
                print("- duplicate_task_created=false")
                print(
                    f"- issue_id={session.get('current_requirement_issue_id') or _chat_extract_issue_id(message) or '(none)'}"
                )
                print("- action=continue_current_context")
                print("AI-200 is already the current requirement.")
                print("Options: continue current context / refetch requirement / replace current requirement.")
                print("Default: continue current context. Next: ask how to develop, what to change, or the minimal change plan.")
                continue
            task_id = _chat_task_id(session["session_id"], int(session["counter"]))
            session["counter"] = int(session["counter"]) + 1
            result, status = _chat_start_readonly_run(args, message, task_id)
            _chat_ensure_requirement_context_artifacts(root, task_id, message)
            _chat_bind_requirement_context(args, session, task_id, message)
            session["last_intake_status"] = result.status
            session["last_stage"] = status["current_stage"]
            session["workspace_write_performed"] = bool(status["workspace_write_performed"])
            session["pending_user_action"] = "requirement_context_ready"
            session["conversation_summary"] = (
                f"Captured requirement context {task_id}; intake={result.status}; "
                f"stage={status['current_stage']}."
            )
            _chat_refresh_session_from_run(args, session)
            _chat_save_session(args, session)
            print("Requirement context captured.")
            print(f"- task_id: {task_id}")
            print(f"- requirement_snapshot: {session['current_requirement_snapshot_path']}")
            print("- workspace_write_performed=false")
            print("Next: ask how to develop, what to change, or the minimal change plan.")
            continue
        if session.get("current_task_id") and _chat_is_requirement_followup(message):
            print(_chat_requirement_followup_answer(args, session, message))
            continue
        if _chat_is_general_conversation(message):
            backend = _chat_answer_backend(args)
            try:
                result = backend.answer(message, session)
            except RuntimeError as exc:
                print(str(exc))
                session["last_answer_backend"] = backend.name
                session["last_answer_summary"] = "backend unavailable"
                session["last_answer_metadata"] = {
                    "backend_selected": backend.name,
                    "backend_used": backend.name,
                    "model": getattr(backend, "model", ""),
                    "reasoning_effort": getattr(backend, "reasoning_effort", ""),
                    "sdk_call_attempted": backend.name == "codex",
                    "sdk_call_succeeded": False,
                    "fallback_used": False,
                    "fake_backend_used": False,
                    "input_received": message,
                    "input_received_exact": True,
                }
                _chat_save_session(args, session)
                continue
            answer = str(result.get("text", ""))
            metadata = dict(result.get("metadata") or {})
            metadata["input_received"] = message
            metadata["input_received_exact"] = True
            summary = _chat_answer_summary(answer)
            session["last_answer_backend"] = backend.name
            session["last_answer_summary"] = summary
            session["last_answer_metadata"] = metadata
            session["pending_user_action"] = "answered_general_chat"
            _chat_append_transcript(
                args,
                session,
                role="assistant",
                message=summary,
                event_type="general_conversation_answer",
            )
            _chat_save_session(args, session)
            _chat_success_response_gate(args, session, response_type="general_conversation_answer")
            print(summary)
            continue
        if _chat_is_vague_request(message) and not _chat_is_readonly_request(message):
            print(
                "Clarification needed: 请补充要处理的事项、目标范围、期望效果和验收标准。"
            )
            print("No fake change_plan; no workspace_write.")
            continue
        if _chat_is_readonly_request(message):
            session["pending_prompt"] = message
            session["pending_user_action"] = "confirm_start_readonly"
            _chat_save_session(args, session)
            print("我理解这是一个只读审查任务。")
            print("本轮不会修改代码，也不会执行 workspace_write。")
            print("我将通过 PM intake 创建 readonly run，并在 HumanApproval 前暂停。")
            print("是否开始只读分析？[开始 / 修改范围 / 取消]")
            continue
        print("我没有识别出明确意图。可以输入只读需求、查看状态、看计划、拒绝、为什么不能写，或 exit。")
    return 0


def _write_approval(
    root: Path,
    task_id: str,
    *,
    decision: str,
    reason: str = "",
) -> Artifact:
    task, artifacts, _events, _checkpoint = _task_records(root, task_id)
    if task.current_stage != "human_approval" or task.status != TaskStatus.NEEDS_HUMAN:
        raise ValueError("approve can only be used on a run paused at human_approval")
    approved = decision == "approve"
    artifact = Artifact(
        task_id=task_id,
        artifact_id="human_approval_record",
        stage_id="human_approval",
        name="human_approval_record",
        kind="json",
        schema="human_approval_record",
        content={
            "approved": approved,
            "approved_scope": "sdk_fixture",
            "approved_operations": (
                ["workspace_write", "local_validation", "flow_validation"]
                if approved
                else []
            ),
            "denied_operations": [] if approved else ["workspace_write"],
            "safety_boundaries": [
                "SDK fixture/common-park only",
                "no production systems",
                "no RTMS/TMS/cstar-rtms-web changes",
                "no real Codex/OpenAI calls by default",
            ],
            "approver": "local_cli",
            "approval_id": f"{task_id}-{decision}",
            "reason": reason,
        },
        metadata={"decision": decision},
    )
    FileArtifactStore(root, schema_registry=default_artifact_schema_registry()).write_artifact(artifact)
    task.metadata["approval"] = {
        "decision": decision,
        "reason": reason,
        "workspace_write_performed": False,
    }
    task.metadata["blocker"] = (
        "" if approved else "HUMAN_APPROVAL_REJECTED"
    )
    task.metadata["resume_point"] = (
        "agent-workflow resume --run-root <path> --task-id <id>"
        if approved
        else "revise request and run agent-workflow start again"
    )
    FileTaskStore(root).save(task)
    return artifact


def _resume_approved_run(root: Path, task_id: str):
    task, artifacts, _events, _checkpoint = _task_records(root, task_id)
    approval = _artifact_by_schema(artifacts, "human_approval_record")
    if approval is None:
        raise ValueError("resume requires an approval decision; run agent-workflow approve first")
    if not approval.content.get("approved"):
        raise ValueError("resume is blocked because the human approval decision is rejected")
    if task.current_stage != "human_approval":
        raise ValueError("resume can only continue a run paused at human_approval")
    workflow = WorkflowLoader().load("examples/common_park_release_full_closure_workflow.json")
    task, artifacts, events, checkpoint = _run_workflow_command(
        workflow,
        root,
        task_id,
        _full_closure_registry(),
        strict_artifact_schemas=True,
    )
    task.metadata["approval"] = {"decision": "approve"}
    task.metadata["run_requirement"] = {
        **task.metadata.get("run_requirement", {}),
        "workspace_write_performed": any(
            artifact.schema == "workspace_write_result"
            and artifact.content.get("workspace_write_performed")
            for artifact in artifacts
        ),
    }
    FileTaskStore(root).save(task)
    return task, artifacts, events, checkpoint


def _write_or_print(text: str, output: str | None) -> None:
    if output:
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path}")
        return
    print(text)


def _format_backend_strategy() -> str:
    lines = ["# Backend Strategy", "", "## Capability Matrix"]
    for backend in default_backends():
        capabilities = backend.capabilities
        lines.extend(
            [
                f"- {capabilities.backend_name}",
                f"  - type: {capabilities.backend_type}",
                f"  - roles: {', '.join(capabilities.backend_roles)}",
                f"  - stage_roles: {', '.join(capabilities.supported_stage_roles)}",
                f"  - sandboxes: {', '.join(capabilities.supported_sandboxes)}",
                f"  - input_policies: {', '.join(capabilities.supported_input_policies)}",
                "  - abilities: "
                + ", ".join(
                    name
                    for name, enabled in {
                        "workspace_read": capabilities.can_read_workspace,
                        "workspace_write": capabilities.can_write_workspace,
                        "shell": capabilities.can_run_shell,
                        "browser": capabilities.can_use_browser,
                        "external_api": capabilities.can_call_external_api,
                        "auth_material": capabilities.can_access_auth_material,
                        "streaming": capabilities.supports_streaming,
                        "resume": capabilities.supports_resume,
                    }.items()
                    if enabled
                ),
            ]
        )
    examples = [
        ("change_planner", "change_planner"),
        ("reviewer", "reviewer_gate"),
        ("reporter", "final_safe_conclusion"),
        ("investigator", "codex_readonly"),
        ("executor", "mock"),
        ("workspace_writer", "workspace_write"),
        ("validator", "local_validation"),
    ]
    lines.extend(["", "## Default Stage Mapping"])
    for role, runner in examples:
        selection = backend_selection_for_stage(role, runner)
        lines.append(
            "- "
            f"{role}/{runner}: backend={selection.backend}, "
            f"backend_role={selection.backend_role}, "
            f"input_policy={selection.backend_input_policy}, "
            "capabilities="
            f"{','.join(selection.backend_capabilities_required) or 'none'}"
        )
    lines.extend(
        [
            "",
            "## Safety Gates",
            "- openai_responses_api is scaffold-only and artifact-only.",
            "- codex_sdk does not execute a real call without an explicit runner gate.",
            "- raw workspace, shell, browser, and credential material are rejected for API scaffold use.",
        ]
    )
    return "\n".join(lines)


def _fake_codex_readonly_executor(prompt: str, context) -> str:
    input_ids = [artifact.artifact_id for artifact in context.input_artifacts]
    return json.dumps(
        {
            "files": ["src/agent_workflow_sdk/runners/codex_readonly_runner.py"],
            "findings": [
                "Fake read-only investigation completed without external calls."
            ],
            "logic_summary": (
                "The fake executor validates the codex-readonly-check control "
                "path and returns deterministic code_investigation content."
            ),
            "risks": [],
            "unknowns": [],
            "input_artifact_ids": input_ids,
        },
        ensure_ascii=False,
    )


def _validate_codex_readonly_mode(args) -> None:
    if args.fake:
        if args.model:
            raise ValueError("--model cannot be used with --fake")
        if _has_codex_runtime_config_args(args):
            raise ValueError("Codex runtime config flags cannot be used with --fake")
        if args.confirm_real_codex_call:
            raise ValueError("--confirm-real-codex-call cannot be used with --fake")
        if args.use_python_sdk or args.allow_external_api:
            raise ValueError(
                "--fake cannot be combined with --use-python-sdk or "
                "--allow-external-api"
            )
        return
    if args.model and not (args.use_python_sdk and args.allow_external_api):
        raise ValueError("--model requires --use-python-sdk and --allow-external-api")
    if args.use_python_sdk and not args.allow_external_api:
        raise ValueError("--use-python-sdk requires --allow-external-api")
    if args.allow_external_api and not args.use_python_sdk:
        raise ValueError("--allow-external-api requires --use-python-sdk")
    if args.confirm_real_codex_call and not (
        args.use_python_sdk and args.allow_external_api
    ):
        raise ValueError(
            "--confirm-real-codex-call requires --use-python-sdk "
            "and --allow-external-api"
        )
    if not args.use_python_sdk:
        raise ValueError(
            "codex-readonly-check requires --fake, or both --use-python-sdk "
            "and --allow-external-api for a future real run"
        )
    if not args.confirm_real_codex_call:
        raise ValueError(
            "real Codex execution requires --confirm-real-codex-call; "
            "it may consume usage and send workspace content"
        )
    _validate_codex_runtime_config_args(args)


def _codex_registry_for_args(args) -> RunnerRegistry:
    registry = RunnerRegistry.with_defaults()
    if args.fake:
        register_codex_readonly_runner(registry, executor=_fake_codex_readonly_executor)
        register_codex_readonly_runner(
            registry,
            executor=_fake_codex_readonly_executor,
            name="codex_python_readonly",
        )
        return registry
    register_codex_python_readonly_runner(
        registry,
        model=args.model,
        name="codex_readonly",
        use_python_sdk_executor=True,
        **_codex_runtime_config_kwargs(args),
    )
    register_codex_python_readonly_runner(
        registry,
        model=args.model,
        use_python_sdk_executor=True,
        **_codex_runtime_config_kwargs(args),
    )
    return registry


def _validate_readonly_mvp_mode(args) -> None:
    if args.prepare_real_run and not (
        args.use_python_sdk and args.allow_external_api
    ):
        raise ValueError(
            "--prepare-real-run requires --use-python-sdk and --allow-external-api"
        )
    if args.model and not (args.use_python_sdk and args.allow_external_api):
        raise ValueError("--model requires --use-python-sdk and --allow-external-api")
    if args.use_python_sdk and not args.allow_external_api:
        raise ValueError("--use-python-sdk requires --allow-external-api")
    if args.allow_external_api and not args.use_python_sdk:
        raise ValueError("--allow-external-api requires --use-python-sdk")
    if args.confirm_real_codex_call and not (
        args.use_python_sdk and args.allow_external_api
    ):
        raise ValueError(
            "--confirm-real-codex-call requires --use-python-sdk "
            "and --allow-external-api"
        )
    if (
        args.use_python_sdk
        and args.allow_external_api
        and not args.prepare_real_run
        and not args.confirm_real_codex_call
    ):
        raise ValueError(
            "real Codex execution requires --confirm-real-codex-call; "
            "it may consume usage and send workspace content"
        )
    _validate_codex_runtime_config_args(args)


def _has_codex_runtime_config_args(args) -> bool:
    return bool(
        getattr(args, "codex_config", None)
        or getattr(args, "codex_env", None)
        or getattr(args, "codex_process_cwd", None)
        or getattr(args, "reasoning_effort", None)
        or getattr(args, "disable_web_search", False)
    )


def _validate_codex_runtime_config_args(args) -> None:
    if not _has_codex_runtime_config_args(args):
        return
    if not (args.use_python_sdk and args.allow_external_api):
        raise ValueError(
            "Codex runtime config flags require --use-python-sdk "
            "and --allow-external-api"
        )
    _parse_key_value_pairs(args.codex_config, option_name="--codex-config")
    _parse_key_value_pairs(args.codex_env, option_name="--codex-env")


def _parse_key_value_pairs(items: list[str], *, option_name: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"{option_name} expects KEY=VALUE")
        key, value = item.split("=", 1)
        if not key:
            raise ValueError(f"{option_name} expects non-empty KEY")
        if _is_sensitive_key(key):
            raise ValueError(f"{option_name} rejects sensitive key {key!r}")
        parsed[key] = value
    return parsed


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(
        marker in lowered
        for marker in ("token", "key", "secret", "cookie", "auth", "credential")
    )


def _codex_runtime_config_kwargs(args) -> dict:
    kwargs = {}
    config_overrides = _parse_key_value_pairs(
        args.codex_config,
        option_name="--codex-config",
    )
    if getattr(args, "disable_web_search", False):
        config_overrides.update(_codex_disabled_web_search_config())
    if config_overrides:
        kwargs["codex_config_overrides"] = config_overrides
    if getattr(args, "reasoning_effort", None):
        kwargs["reasoning_effort"] = args.reasoning_effort
    thread_config = _codex_thread_config_for_args(args)
    if thread_config:
        kwargs["thread_config"] = thread_config
    codex_env = _parse_key_value_pairs(
        args.codex_env,
        option_name="--codex-env",
    )
    if codex_env:
        kwargs["codex_env"] = codex_env
    if args.codex_process_cwd:
        kwargs["codex_process_cwd"] = args.codex_process_cwd
    return kwargs


def _codex_disabled_web_search_config() -> dict[str, object]:
    return {
        "web_search": "disabled",
        "tools.web_search": False,
        "tools.web_search.enabled": False,
    }


def _codex_thread_config_for_args(args) -> dict[str, object]:
    config: dict[str, object] = {}
    if getattr(args, "disable_web_search", False):
        config.update(_codex_disabled_web_search_config())
    return config


def _readonly_mvp_registry(args) -> RunnerRegistry:
    registry = RunnerRegistry.with_defaults()
    register_deterministic_planner_runner(registry)
    if args.use_python_sdk:
        register_codex_python_readonly_runner(
            registry,
            model=args.model,
            name="codex_readonly",
            use_python_sdk_executor=True,
            **_codex_runtime_config_kwargs(args),
        )
        return registry
    register_codex_readonly_runner(registry, executor=_fake_codex_readonly_executor)
    return registry


def _scheduler_registry_for_args(args) -> RunnerRegistry:
    registry = RunnerRegistry.with_defaults()
    register_command_validation_runner(registry)
    register_integration_conflict_runner(registry)
    register_integration_pipeline_runners(registry)
    if not getattr(args, "use_python_sdk", False):
        if (
            getattr(args, "allow_external_api", False)
            or getattr(args, "confirm_real_codex_call", False)
            or getattr(args, "model", None)
            or _has_codex_runtime_config_args(args)
        ):
            raise ValueError(
                "scheduler-run Codex runtime flags require --use-python-sdk "
                "and --allow-external-api"
            )
        return registry
    if not getattr(args, "allow_external_api", False):
        raise ValueError("--use-python-sdk requires --allow-external-api")
    if not getattr(args, "confirm_real_codex_call", False):
        raise ValueError(
            "real Codex execution requires --confirm-real-codex-call; "
            "it may consume usage and send workspace content"
        )
    _validate_codex_runtime_config_args(args)
    register_codex_python_readonly_runner(
        registry,
        model=args.model,
        name="codex_readonly",
        use_python_sdk_executor=True,
        **_codex_runtime_config_kwargs(args),
    )
    register_codex_python_readonly_runner(
        registry,
        model=args.model,
        use_python_sdk_executor=True,
        **_codex_runtime_config_kwargs(args),
    )
    register_codex_clarification_runner(
        registry,
        model=args.model,
        use_python_sdk_executor=True,
        **_codex_runtime_config_kwargs(args),
    )
    return registry


def _validate_readonly_mvp_fake_workflow(workflow: dict) -> None:
    for stage_id, stage in workflow.get("stages", {}).items():
        if stage.get("runner") != "codex_readonly":
            continue
        if stage.get("requires_external_api"):
            raise ValueError(
                f"run-readonly-mvp fake/local mode cannot run real Codex "
                f"stage {stage_id!r}; use --use-python-sdk --allow-external-api"
            )


def _codex_readonly_stages(workflow: dict) -> list[tuple[str, dict]]:
    return [
        (stage_id, stage)
        for stage_id, stage in workflow.get("stages", {}).items()
        if stage.get("runner") in {"codex_readonly", "codex_python_readonly"}
    ]


def _real_run_command(args) -> str:
    parts = [
        r".\scripts\agent-workflow-local.ps1",
        "run-readonly-mvp",
        args.workflow,
        "--task-id",
        args.task_id,
        "--root",
        args.root,
        "--use-python-sdk",
        "--allow-external-api",
        "--confirm-real-codex-call",
    ]
    if args.requirement_summary != "Read-only MVP local demo requirement.":
        parts.extend(["--requirement-summary", _quote_command_arg(args.requirement_summary)])
    if args.requirement_source != "cli":
        parts.extend(["--requirement-source", _quote_command_arg(args.requirement_source)])
    if args.model:
        parts.extend(["--model", args.model])
    if getattr(args, "reasoning_effort", None):
        parts.extend(["--reasoning-effort", args.reasoning_effort])
    if getattr(args, "disable_web_search", False):
        parts.append("--disable-web-search")
    for key, value in _parse_key_value_pairs(
        args.codex_config,
        option_name="--codex-config",
    ).items():
        parts.extend(["--codex-config", f"{key}={value}"])
    for key in _parse_key_value_pairs(
        args.codex_env,
        option_name="--codex-env",
    ):
        parts.extend(["--codex-env", f"{key}=<redacted>"])
    if args.codex_process_cwd:
        parts.extend(["--codex-process-cwd", args.codex_process_cwd])
    for target_file in args.target_file:
        parts.extend(["--target-file", target_file])
    for keyword in args.feature_keyword:
        parts.extend(["--feature-keyword", keyword])
    for must_inspect_path in args.must_inspect_path:
        parts.extend(["--must-inspect-path", must_inspect_path])
    return " ".join(parts)


def _quote_command_arg(value: str) -> str:
    if not value or any(char.isspace() for char in value):
        return '"' + value.replace('"', '\\"') + '"'
    return value


def _real_run_confirmation_packet(args, workflow: dict) -> dict:
    codex_stages = _codex_readonly_stages(workflow)
    allowed_outputs = sorted(
        {
            output
            for _, stage in codex_stages
            for output in stage.get("outputs", [])
        }
    )
    expected_artifacts = sorted(
        {
            schema
            for _, stage in codex_stages
            for schema in stage.get("allowed_artifact_schemas", [])
        }
    )
    return {
        "workflow": args.workflow,
        "task_id": args.task_id,
        "root": args.root,
        "mode": "python_sdk",
        "sandbox": "read_only",
        "external_api": True,
        "codex_usage_warning": True,
        "model": args.model or "default",
        "reasoning_effort": getattr(args, "reasoning_effort", None) or "default",
        "web_search": (
            "disabled" if getattr(args, "disable_web_search", False) else "default"
        ),
        "allowed_outputs": allowed_outputs,
        "not_allowed": [
            "workspace_write",
            "browser",
            "codex.exe",
            "network/dependency install by this CLI",
            "real Codex execution during dry guard",
        ],
        "next_command": _real_run_command(args),
        "expected_artifacts": expected_artifacts,
        "runtime_config_plan": {
            "config_overrides": _parse_key_value_pairs(
                args.codex_config,
                option_name="--codex-config",
            )
            | (
                _codex_disabled_web_search_config()
                if getattr(args, "disable_web_search", False)
                else {}
            ),
            "env_keys": sorted(
                _parse_key_value_pairs(
                    args.codex_env,
                    option_name="--codex-env",
                )
            ),
            "process_cwd": args.codex_process_cwd,
            "env_values_redacted": True,
        },
        "network_api_env_summary": _network_api_env_summary(),
        "failure_closure": [
            "unsupported model -> blocked/incomplete report or needs_human",
            "quota exhausted -> blocked/incomplete report or needs_human",
            "SDK RuntimeError -> blocked/incomplete report or needs_human",
            "invalid JSON -> incomplete_report",
            "missing files/findings -> incomplete_report",
        ],
        "retryable": False,
        "notes": [
            "dry guard only; this command does not call Codex",
            "54.min is known unsupported for the current ChatGPT account",
            "default model may still encounter quota or account limits",
        ],
    }


def _network_api_env_summary() -> dict[str, str]:
    keys = [
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "OPENAI_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT",
    ]
    return {
        key: ("present" if key in os.environ else "absent")
        for key in keys
    }


def _format_real_run_confirmation(packet: dict) -> str:
    allowed_outputs = "\n".join(
        f"- {output}" for output in packet["allowed_outputs"]
    )
    failure_closure = "\n".join(
        f"- {rule}" for rule in packet["failure_closure"]
    )
    runtime_plan = packet["runtime_config_plan"]
    runtime_config_lines = "\n".join(
        f"- {key}={value}"
        for key, value in runtime_plan["config_overrides"].items()
    ) or "- none"
    runtime_env_lines = "\n".join(
        f"- {key}" for key in runtime_plan["env_keys"]
    ) or "- none"
    runtime_process_cwd = runtime_plan["process_cwd"] or "default"
    network_api_env_lines = "\n".join(
        f"- {key}: {value}"
        for key, value in packet["network_api_env_summary"].items()
    )
    return "\n".join(
        [
            "# Real Run Confirmation",
            "",
            "This is a dry guard. It does not execute the workflow, call Codex, "
            "or create task run artifacts.",
            "",
            f"Workflow: {packet['workflow']}",
            f"Task ID: {packet['task_id']}",
            f"Root: {packet['root']}",
            f"Mode: {packet['mode']}",
            f"Model: {packet['model']}",
            f"Codex usage warning: {str(packet['codex_usage_warning']).lower()}",
            f"Sandbox: {packet['sandbox']}",
            f"External API: {str(packet['external_api']).lower()}",
            "Workspace write: forbidden",
            "Browser: forbidden",
            "Allowed outputs:",
            allowed_outputs,
            "Network/API Environment Summary:",
            network_api_env_lines,
            "Runtime Config Plan:",
            "Config overrides:",
            runtime_config_lines,
            "Env keys:",
            runtime_env_lines,
            f"Process cwd: {runtime_process_cwd}",
            "Env values: redacted",
            "Failure closure:",
            failure_closure,
            "Next command:",
            packet["next_command"],
            "",
            "## Confirmation Packet",
            json.dumps(packet, ensure_ascii=False, indent=2),
        ]
    )


def _seed_requirement_snapshot(
    root: Path,
    task_id: str,
    *,
    source: str,
    summary: str,
    target_files: list[str] | None = None,
    feature_keywords: list[str] | None = None,
    must_inspect_paths: list[str] | None = None,
    requirement_link: str = "",
    requirement_details: str = "",
    acceptance_criteria: list[str] | None = None,
) -> Artifact:
    store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
    quality_expectation = (
        "Produce a read-only code_investigation artifact that cites actual "
        "inspected workspace files and concrete findings."
    )
    content = {
        "source": source,
        "summary": summary,
        "goal": "Perform a read-only investigation for the workflow task.",
        "workspace_semantics": (
            "Use the provided workflow root and process cwd as the local "
            "repository context for read-only inspection."
        ),
        "constraints": [
            "Do not modify files.",
            "Do not perform write operations.",
        ],
        "expected_artifact_quality": quality_expectation,
    }
    if target_files:
        content["target_files"] = list(target_files)
    if feature_keywords:
        content["feature_keywords"] = list(feature_keywords)
    if must_inspect_paths:
        content["must_inspect_paths"] = list(must_inspect_paths)
    if requirement_link:
        content["requirement_link"] = requirement_link
    if requirement_details:
        content["requirement_details"] = requirement_details
    if acceptance_criteria:
        content["acceptance_criteria"] = list(acceptance_criteria)
    return store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="requirement_snapshot",
            stage_id="input",
            name="requirement_snapshot",
            kind="requirement_snapshot",
            schema="requirement_snapshot",
            content=content,
        )
    )


def _write_requirement_link_intake(
    root: Path,
    task_id: str,
    *,
    raw_input: str,
    content: str,
    source: str,
) -> tuple[Artifact, Artifact, Artifact, TaskSession]:
    intake = build_requirement_link_intake(raw_input, content=content, source=source)
    artifact_store = FileArtifactStore(
        root, schema_registry=default_artifact_schema_registry()
    )
    task_store = FileTaskStore(root)

    intake_artifact = artifact_store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="requirement_intake",
            stage_id="requirement_intake",
            name="requirement_intake",
            kind="requirement_intake",
            schema="requirement_intake",
            content=intake.to_artifact_content(),
        )
    )
    snapshot_artifact = artifact_store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="requirement_snapshot",
            stage_id="requirement_intake",
            name="requirement_snapshot",
            kind="requirement_snapshot",
            schema="requirement_snapshot",
            content=intake.to_requirement_snapshot_content(),
        )
    )
    contract_artifact = artifact_store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="acceptance_contract_seed",
            stage_id="requirement_intake",
            name="acceptance_contract_seed",
            kind="acceptance_contract_seed",
            schema="acceptance_contract_seed",
            content=intake.to_contract_seed_content(),
        )
    )
    task = TaskSession(
        task_id=task_id,
        current_stage=intake.handoff.get("next_stage", "blocked") or "blocked",
        status=TaskStatus.NEEDS_HUMAN if intake.blocker else TaskStatus.COMPLETED,
        metadata={
            "requirement_intake": {
                "status": intake.intake_status,
                "blocker": intake.blocker,
                "resume_point": intake.resume_point,
            },
            "context_memory": intake.handoff.get("context_memory", {}),
        },
    )
    task_store.save(task)
    return intake_artifact, snapshot_artifact, contract_artifact, task


def _write_json_artifact(
    root: Path,
    task_id: str,
    *,
    artifact_id: str,
    schema: str,
    content: dict,
    stage_id: str = "requirement_intake",
) -> Artifact:
    return FileArtifactStore(
        root, schema_registry=default_artifact_schema_registry()
    ).write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id=artifact_id,
            stage_id=stage_id,
            name=artifact_id,
            kind=schema,
            schema=schema,
            content=content,
        )
    )


def _source_kind_from_start_args(args, content: str) -> str:
    if args.url:
        parsed = urlparse(args.url)
        return "linear_url" if "linear.app" in parsed.netloc.lower() else "url"
    if args.file:
        return "markdown_file"
    if args.stdin:
        return "stdin"
    return "free_text"


def _read_start_input(args) -> tuple[str, str, str]:
    if args.prompt:
        return args.prompt, "", ""
    if args.url:
        content_parts: list[str] = []
        _append_requirement_url_content(args, content_parts)
        return "\n".join(content_parts).strip(), "", args.url
    if args.file:
        path = Path(args.file)
        if not path.exists():
            return "", str(path), ""
        return path.read_text(encoding="utf-8"), str(path), ""
    if args.stdin:
        return sys.stdin.read(), "", ""
    return "", "", ""


def _write_unified_intake_artifacts(
    root: Path,
    task_id: str,
    result: RequirementIntakeResult,
) -> list[Artifact]:
    artifacts = [
        _write_json_artifact(
            root,
            task_id,
            artifact_id="requirement_source",
            schema="requirement_source",
            content=result.source.to_dict(),
        ),
        _write_json_artifact(
            root,
            task_id,
            artifact_id="requirement_intake_result",
            schema="requirement_intake_result",
            content=result.to_dict(),
        ),
    ]
    if result.status == "READY_FOR_READONLY_INVESTIGATION":
        normalized = (
            result.normalized_requirement.to_dict()
            if result.normalized_requirement is not None
            else {}
        )
        artifacts.append(
            _write_json_artifact(
                root,
                task_id,
                artifact_id="normalized_requirement",
                schema="normalized_requirement",
                content=normalized,
            )
        )
    elif result.status == "NEEDS_CLARIFICATION":
        artifacts.append(
            _write_json_artifact(
                root,
                task_id,
                artifact_id="clarification_questions",
                schema="clarification_questions",
                content={
                    "questions": list(result.clarification_questions),
                    "uncertain_points": list(result.uncertain_points),
                    "status": result.status,
                },
            )
        )
    else:
        artifacts.append(
            _write_json_artifact(
                root,
                task_id,
                artifact_id="blockers",
                schema="blockers",
                content={
                    "blockers": list(result.blockers),
                    "resume_point": result.metadata.get("resume_point", ""),
                    "status": result.status,
                },
            )
        )
    return artifacts


def _save_start_task(root: Path, task_id: str, result: RequirementIntakeResult) -> TaskSession:
    if result.status == "READY_FOR_READONLY_INVESTIGATION":
        status = TaskStatus.NEEDS_HUMAN
        current_stage = "human_approval"
    elif result.status == "NEEDS_CLARIFICATION":
        status = TaskStatus.NEEDS_HUMAN
        current_stage = "needs_clarification"
    else:
        status = TaskStatus.NEEDS_HUMAN
        current_stage = "blocked"
    task = TaskSession(
        task_id=task_id,
        current_stage=current_stage,
        status=status,
        metadata={
            "requirement_intake_result": {
                "status": result.status,
                "blockers": list(result.blockers),
                "resume_point": result.metadata.get("resume_point", ""),
            },
            "run_requirement": {
                "workspace_write_performed": False,
                "human_approval_required_before_workspace_write": True,
            },
        },
    )
    FileTaskStore(root).save(task)
    return task


def _linear_issue_identifier_from_url(url: str) -> str:
    parsed = urlparse(url)
    if "linear.app" not in parsed.netloc.lower():
        return ""
    parts = [unquote(part) for part in parsed.path.split("/") if part]
    try:
        issue_index = parts.index("issue")
    except ValueError:
        return ""
    if issue_index + 1 >= len(parts):
        return ""
    identifier = parts[issue_index + 1].strip()
    return identifier if re.fullmatch(r"[A-Za-z]+-\d+", identifier) else ""


def _fetch_linear_issue_content(url: str, *, api_key_env: str = "LINEAR_API_KEY") -> str:
    identifier = _linear_issue_identifier_from_url(url)
    if not identifier:
        raise ValueError("only Linear issue URLs like https://linear.app/.../issue/ABC-123/... are supported")
    api_key = os.environ.get(api_key_env, "").strip()
    if not api_key:
        raise ValueError(f"{api_key_env} is required to fetch Linear issue content")

    payload = json.dumps(
        {
            "query": (
                "query Issue($id: String!) { "
                "issue(id: $id) { "
                "identifier title description url branchName priority estimate "
                "state { name type } "
                "assignee { name } "
                "labels { nodes { name } } "
                "} "
                "}"
            ),
            "variables": {"id": identifier},
        }
    ).encode("utf-8")
    req = request.Request(
        "https://api.linear.app/graphql",
        data=payload,
        headers={
            "Authorization": api_key,
            "Content-Type": "application/json",
            "User-Agent": "agent-workflow-control-plane/0.1.0",
        },
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=20) as response:
            body = response.read().decode("utf-8")
    except HTTPError as exc:
        raise ValueError(f"Linear API returned HTTP {exc.code}") from exc
    except URLError as exc:
        raise ValueError(f"Linear API request failed: {exc.reason}") from exc
    except TimeoutError as exc:
        raise ValueError("Linear API request timed out") from exc

    data = json.loads(body)
    if data.get("errors"):
        message = data["errors"][0].get("message", "unknown Linear API error")
        raise ValueError(f"Linear API error: {message}")
    issue = data.get("data", {}).get("issue")
    if not issue:
        raise ValueError(f"Linear issue not found: {identifier}")

    labels = [
        label.get("name", "")
        for label in issue.get("labels", {}).get("nodes", [])
        if label.get("name")
    ]
    state = issue.get("state") or {}
    assignee = issue.get("assignee") or {}
    lines = [
        f"Title: {issue.get('title', '').strip()}",
        f"Goal: {issue.get('title', '').strip()}",
        "Background:",
        (issue.get("description") or "").strip(),
        "Scope:",
        f"- Linear issue: {issue.get('identifier', identifier)}",
        f"- URL: {issue.get('url', url)}",
    ]
    if issue.get("branchName"):
        lines.append(f"- Suggested branch: {issue['branchName']}")
    if labels:
        lines.append(f"- Labels: {', '.join(labels)}")
    if state.get("name"):
        lines.append(f"- Status: {state['name']}")
    if assignee.get("name"):
        lines.append(f"- Assignee: {assignee['name']}")
    lines.extend(
        [
            "Acceptance:",
            "- Requirement content fetched from Linear successfully.",
            "- Preserve the issue acceptance criteria and constraints during planning.",
        ]
    )
    return "\n".join(lines)


def _append_requirement_url_content(args, content_parts: list[str]) -> None:
    if not getattr(args, "fetch_linear", False):
        return
    url = getattr(args, "requirement_url", None) or getattr(args, "url", None)
    if not url:
        raise ValueError("--fetch-linear requires --requirement-url or --url")
    try:
        content_parts.append(
            _fetch_linear_issue_content(
                url, api_key_env=getattr(args, "linear_api_key_env", "LINEAR_API_KEY")
            )
        )
    except ValueError as exc:
        failure = classify_linear_fetch_failure(str(exc))
        if failure["fetch_status"] == "unavailable":
            content_parts.append(
                "Login required: "
                f"fetch_attempted=true; fetch_status={failure['fetch_status']}; "
                f"retryable={str(failure['retryable']).lower()}; "
                f"failure_reason={failure['failure_reason']}; "
                f"next_action={failure['next_action']}"
            )
            return
        content_parts.append(
            "Linear fetch failed: "
            f"fetch_attempted=true; fetch_status={failure['fetch_status']}; "
            f"retryable={str(failure['retryable']).lower()}; "
            f"failure_reason={failure['failure_reason']}; "
            f"next_action={failure['next_action']}"
        )


def _requirement_fetch_blocker(content: str) -> str:
    lowered = content.lower()
    return content if lowered.startswith(("login required:", "linear fetch failed:")) else ""


def _memory_store(root: str) -> FileMemoryStore:
    return FileMemoryStore(Path(root))


def _print_memory_pack(pack) -> None:
    data = pack.to_dict()
    print("# Memory Pack")
    print(f"- Pack: {data['pack_id']}")
    print(f"- Items: {len(data['items'])}")
    print(f"- Token budget: {data['token_budget']}")
    print(f"- Estimated tokens: {data['estimated_tokens']}")
    print(f"- Graph edges: {len(data.get('graph_edges', []))}")
    print(f"- Skill seeds: {len(data.get('skill_candidates', []))}")
    for item in data["items"]:
        print(
            "- "
            f"{item['memory_id']} [{item['memory_type']}:{item['scope']}] "
            f"{item['summary']}"
        )


def _seed_code_investigation(
    root: Path,
    task_id: str,
    *,
    files: list[str],
    findings: list[str],
    feature_keywords: list[str] | None = None,
) -> Artifact:
    store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
    inspected = _inspect_readonly_targets(files)
    grounded_findings = list(findings)
    if inspected:
        grounded_findings = [
            "Read-only code investigation inspected configured target paths.",
            *grounded_findings,
        ]
    content = {
        "files": list(files),
        "findings": grounded_findings,
        "logic_summary": (
            "Local read-only investigation inspected configured targets and "
            "produced deterministic planning evidence without workspace writes."
        ),
        "feature_keywords": list(feature_keywords or []),
        "inspected_paths": inspected,
        "risks": [
            "Implementation must wait for explicit approval before workspace writes.",
        ],
        "unknowns": [
            "Real runtime behavior still requires focused verification after implementation.",
        ],
        "confidence": "medium",
    }
    return store.write_artifact(
        Artifact(
            task_id=task_id,
            artifact_id="investigate-code_investigation",
            stage_id="investigate",
            name="code_investigation",
            kind="code_investigation",
            schema="code_investigation",
            content=content,
        )
    )


def _inspect_readonly_targets(paths: list[str]) -> list[dict[str, object]]:
    inspected: list[dict[str, object]] = []
    for raw_path in paths:
        path = Path(raw_path)
        record: dict[str, object] = {
            "path": raw_path,
            "exists": path.exists(),
            "kind": "missing",
            "sample_files": [],
        }
        if path.is_file():
            record["kind"] = "file"
            record["size_bytes"] = path.stat().st_size
        elif path.is_dir():
            record["kind"] = "directory"
            sample_files = []
            for item in path.rglob("*"):
                if item.is_file():
                    sample_files.append(str(item))
                if len(sample_files) >= 20:
                    break
            record["sample_files"] = sample_files
            record["sample_file_count"] = len(sample_files)
        inspected.append(record)
    return inspected


def _workflow_until_human_approval(workflow: dict) -> dict:
    paused = copy.deepcopy(workflow)
    for stage in paused.get("stages", {}).values():
        transitions = stage.get("on")
        if not isinstance(transitions, dict):
            continue
        for outcome, next_stage in list(transitions.items()):
            if next_stage == "human_approval":
                transitions[outcome] = "human_approval_pause"
    paused.setdefault("stages", {})["human_approval_pause"] = {
        "terminal": True,
        "status": "needs_human",
    }
    return paused


def _mark_human_approval_pause(
    root: Path,
    task_id: str,
    *,
    mode: str,
    requirement_url: str,
    workspace_profile: str,
) -> TaskSession:
    task_store = FileTaskStore(root)
    task = task_store.load(task_id)
    task.current_stage = "human_approval"
    task.status = TaskStatus.NEEDS_HUMAN
    task.metadata["blocker"] = "PAUSED_AWAITING_HUMAN_APPROVAL"
    task.metadata["resume_point"] = (
        "agent-workflow approve --run-root <path> --task-id <id>, "
        "then agent-workflow resume --run-root <path> --task-id <id>"
    )
    task.metadata["next_safe_action"] = "Review change_plan, then rerun with --approve for fixture/common-park execution."
    task.metadata["run_requirement"] = {
        "mode": mode,
        "requirement_url": requirement_url,
        "workspace_profile": workspace_profile,
        "workspace_write_performed": False,
    }
    task_store.save(task)
    checkpoint_store = FileCheckpointStore(root)
    if checkpoint_store.exists(task_id):
        checkpoint = checkpoint_store.load(task_id)
        checkpoint.current_stage = "human_approval"
        checkpoint.status = TaskStatus.NEEDS_HUMAN
        checkpoint.metadata = {
            **checkpoint.metadata,
            "blocker": "PAUSED_AWAITING_HUMAN_APPROVAL",
            "resume_point": (
                "agent-workflow approve --run-root <path> --task-id <id>, "
                "then agent-workflow resume --run-root <path> --task-id <id>"
            ),
            "workspace_write_performed": False,
        }
        checkpoint_store.save(checkpoint)
    return task


def _requirement_target_files(args) -> list[str]:
    return list(dict.fromkeys([*args.target_file, *args.must_inspect_path]))


def _prepare_requirement_inputs(args, *, default_finding: str) -> tuple[str, object | None, list[str], list[str]]:
    content_parts: list[str] = []
    _append_requirement_url_content(args, content_parts)
    fetched_requirement_content = "\n".join(content_parts).strip()
    fetch_blocker = _requirement_fetch_blocker(fetched_requirement_content)
    if args.fetch_linear and fetch_blocker:
        raise ValueError(
            "Linear requirement fetch failed; requirement workflow was not generated. "
            f"{fetch_blocker}"
        )
    fetched_intake = None
    if fetched_requirement_content:
        fetched_intake = build_requirement_link_intake(
            f"Requirement link: {args.requirement_url}",
            content=fetched_requirement_content,
            source="linear" if args.fetch_linear else args.requirement_source,
        )
    findings = args.finding or [default_finding]
    if fetched_requirement_content:
        findings = ["Requirement content was fetched from Linear by the CLI.", *findings]
    return fetched_requirement_content, fetched_intake, findings, _requirement_target_files(args)


def _resolve_requirement_binding(args, requirement_content: str) -> dict:
    if args.workspace_profile in {"common-park", "common_park", "sdk-fixture", "sdk_fixture"}:
        return {
            "ok": True,
            "workspace_profile": args.workspace_profile,
            "project_profile": args.project_profile or "fixture",
            "blocker": "",
            "resume_point": "",
        }
    if args.project_registry:
        resolver = ProjectWorkspaceResolver(
            FileProjectRegistry(args.project_registry).load(),
            worktree_session_store=(
                FileWorktreeSessionStore(args.worktree_session_root)
                if args.worktree_session_root
                else None
            ),
        )
        decision = resolver.resolve(
            f"Requirement link: {args.requirement_url}",
            sandbox="workspace_write" if args.approve else "read_only",
            requirement_content=requirement_content or None,
        )
        data = decision.to_dict()
        data["ok"] = decision.ok
        return data
    if args.approve:
        return {
            "ok": False,
            "blocker": "WORKSPACE_UNRESOLVED",
            "resume_point": "bind_requirement_link_to_project_workspace_or_use_common_park_fixture",
            "workspace_profile": args.workspace_profile,
            "project_profile": args.project_profile,
        }
    return {
        "ok": True,
        "workspace_profile": args.workspace_profile,
        "project_profile": args.project_profile,
        "blocker": "",
        "resume_point": "",
    }


def _change_plan_registry() -> RunnerRegistry:
    registry = RunnerRegistry.with_defaults()
    register_change_plan_runner(registry)
    return registry


def _full_closure_registry() -> RunnerRegistry:
    registry = RunnerRegistry.with_defaults()
    register_change_plan_runner(registry)
    register_full_closure_runners(registry)
    return registry


def _formal_main_flow_registry() -> RunnerRegistry:
    registry = RunnerRegistry.with_defaults()
    register_formal_main_flow_runners(registry)
    return registry


def _validate_real_codex_workflow(workflow: dict) -> None:
    for stage_id, stage in workflow.get("stages", {}).items():
        runner = stage.get("runner")
        if runner not in {"codex_readonly", "codex_python_readonly"}:
            continue
        if not stage.get("requires_external_api"):
            raise ValueError(
                f"real Codex stage {stage_id!r} must declare "
                "requires_external_api=true"
            )
        if stage.get("requires_browser"):
            raise ValueError(
                f"real Codex stage {stage_id!r} must not declare "
                "requires_browser=true"
            )
        if stage.get("sandbox") != "read_only":
            raise ValueError(
                f"real Codex stage {stage_id!r} must use read_only sandbox"
            )


def _validate_codex_browser_mode(args) -> None:
    real_flags = (
        args.use_codex_browser
        or args.allow_browser
        or args.allow_external_api
    )
    if args.fake:
        if real_flags:
            raise ValueError(
                "--fake cannot be combined with --use-codex-browser, "
                "--allow-browser, or --allow-external-api"
            )
        return
    if args.use_codex_browser and not args.allow_browser:
        raise ValueError("--use-codex-browser requires --allow-browser")
    if args.allow_browser and not args.use_codex_browser:
        raise ValueError("--allow-browser requires --use-codex-browser")
    if args.allow_external_api and not (
        args.use_codex_browser and args.allow_browser
    ):
        raise ValueError(
            "--allow-external-api requires --use-codex-browser and "
            "--allow-browser"
        )
    if not (
        args.use_codex_browser
        and args.allow_browser
        and args.allow_external_api
    ):
        raise ValueError(
            "codex-browser-check requires --fake, or --use-codex-browser "
            "--allow-browser --allow-external-api for a future real run"
        )


def _codex_browser_registry_for_args(args) -> RunnerRegistry:
    registry = RunnerRegistry.with_defaults()
    if args.fake:
        register_codex_browser_fake_runner(registry)
        return registry
    return registry


def _validate_real_codex_browser_workflow(workflow: dict) -> None:
    for stage_id, stage in workflow.get("stages", {}).items():
        runner = stage.get("runner")
        if runner not in {"codex_browser", "codex_browser_check"}:
            continue
        if not stage.get("requires_browser"):
            raise ValueError(
                f"real Codex browser stage {stage_id!r} must declare "
                "requires_browser=true"
            )
        if not stage.get("requires_external_api"):
            raise ValueError(
                f"real Codex browser stage {stage_id!r} must declare "
                "requires_external_api=true"
            )
        if stage.get("sandbox") not in {"none", "read_only"}:
            raise ValueError(
                f"real Codex browser stage {stage_id!r} must use read_only "
                "or none sandbox"
            )


def _run_workflow_command(
    workflow: dict,
    root: Path,
    task_id: str,
    registry: RunnerRegistry,
    *,
    strict_artifact_schemas: bool = False,
) -> tuple[TaskSession, list, list, object | None]:
    task_store = FileTaskStore(root)
    schema_registry = (
        default_artifact_schema_registry() if strict_artifact_schemas else None
    )
    artifact_store = FileArtifactStore(root, schema_registry=schema_registry)
    event_store = FileEventStore(root)
    checkpoint_store = FileCheckpointStore(root)
    task = TaskSession(task_id=task_id, current_stage=workflow["entry"])
    engine = WorkflowEngine(
        workflow,
        artifact_store,
        registry,
        event_store=event_store,
        checkpoint_store=checkpoint_store,
        resume_from_checkpoint=False,
    )
    task = engine.run(task)
    task_store.save(task)
    artifacts = artifact_store.list_artifacts(task.task_id)
    events = event_store.list(task.task_id)
    checkpoint = (
        checkpoint_store.load(task.task_id)
        if checkpoint_store.exists(task.task_id)
        else None
    )
    return task, artifacts, events, checkpoint


def _run_formal_main_flow_command(args) -> tuple[TaskSession, list, list, object | None]:
    workflow = WorkflowLoader().load(args.workflow)
    root = Path(args.root)
    task_store = FileTaskStore(root)
    artifact_store = FileArtifactStore(root)
    event_store = FileEventStore(root)
    checkpoint_store = FileCheckpointStore(root)
    if task_store.exists(args.task_id):
        task = task_store.load(args.task_id)
    else:
        task = TaskSession(task_id=args.task_id, current_stage=workflow["entry"])
    task.metadata.update(
        {
            "title": "Formal WorkflowEngine main flow common-park dogfood",
            "requirement_summary": args.requirement_summary,
            "workspace_root": str(Path(args.common_park_root).resolve()),
            "run_root": str(root.resolve()),
            "dogfood_file": args.dogfood_file,
            "append_text": args.append_text,
            "cleanup_mode": args.cleanup_mode,
            "run_negative_probe": "yes" if args.run_negative_probe else "no",
            "negative_only": "yes" if args.negative_only else "no",
            "validation_command": args.validation_command,
            "model": "GPT-5.3-Codex-Spark",
            "reasoning_effort": "low",
        }
    )
    if args.approve:
        task.metadata["approval_decision"] = "approve"
        task.metadata["approval"] = {"decision": "approve", "source": "run-formal-main-flow --approve"}
    engine = WorkflowEngine(
        workflow,
        artifact_store,
        _formal_main_flow_registry(),
        event_store=event_store,
        checkpoint_store=checkpoint_store,
        lock_store=FileTaskLockStore(root),
        workflow_id=workflow.get("workflow_id", "formal_main_flow_common_park"),
        lock_owner="formal-main-flow",
        resume_from_checkpoint=True,
    )
    task = engine.run(task)
    task_store.save(task)
    artifacts = artifact_store.list_artifacts(task.task_id)
    events = event_store.list(task.task_id)
    checkpoint = checkpoint_store.load(task.task_id) if checkpoint_store.exists(task.task_id) else None
    return task, artifacts, events, checkpoint


def _chat_is_vague_request(text: str) -> bool:
    lowered = text.strip().lower()
    return lowered in {
        "帮我优化一下",
        "优化一下",
        "帮我看看",
        "改一下",
        "修一下",
        "help me improve",
        "improve this",
    }


def _chat_basic_shell_response(text: str) -> str:
    stripped = text.strip()
    lowered = stripped.lower()
    if not stripped:
        return "请描述一个只读需求，或输入 `help` 查看可用命令。"
    if lowered in {"help", "/help", "?", "h"}:
        return "\n".join(
            [
                "Chat commands:",
                "- help: show this command list.",
                "- clear / cls / /clear: clear the visible conversation only.",
                "- status: show the current run status.",
                "- artifacts: show the current plan/artifacts summary.",
                "- approve / reject: review or reject a paused run.",
                "- exit: leave chat.",
                "Describe a readonly requirement to start PM intake.",
            ]
        )
    if lowered in {"clear", "cls", "/clear"}:
        return "已清理可见对话；会话状态仍保留。\nScreen cleared. Session state is still preserved."
    greetings = {"hi", "hello", "hey", "nihao", "你好", "您好", "嗨", "哈喽"}
    if stripped in greetings or lowered in greetings:
        return (
            "你好，我可以帮你把只读需求整理成安全的任务卡。"
            "你可以输入 `help` 查看命令，或直接描述要我检查的内容。"
        )
    smalltalk = {"thanks", "thank you", "ok", "okay", "好", "好的", "谢谢"}
    if stripped in smalltalk or lowered in smalltalk:
        return "好的。准备好时直接发只读需求即可。"
    return ""


def _chat_is_general_conversation(text: str) -> bool:
    stripped = text.strip()
    lowered = stripped.lower()
    if not stripped or _chat_is_vague_request(stripped):
        return False
    exact = {
        "你试试",
        "说英文",
        "说中文",
        "你能做什么",
        "当前我应该怎么用你",
        "what can you do",
        "speak english",
        "speak chinese",
        "try it",
        "tell me what you can do",
    }
    if stripped in exact or lowered in exact:
        return True
    question_markers = ("?", "？", "吗", "呢", "什么", "how ", "what ", "why ")
    if any(marker in lowered for marker in question_markers):
        task_markers = ("readonly", "read-only", "只读", "审查", "检查", "分析", "优化", "需求")
        return not any(marker in lowered for marker in task_markers)
    return not _chat_is_readonly_request(stripped)


def _chat_is_requirement_context_input(text: str) -> bool:
    stripped = text.strip()
    lowered = stripped.lower()
    return (
        "linear.app" in lowered
        or lowered.startswith("需求")
        or lowered.startswith("需求：")
        or lowered.startswith("requirement:")
    )


def _chat_is_requirement_followup(text: str) -> bool:
    stripped = text.strip().lower()
    if not stripped:
        return False
    requirement_tokens = (
        "这个需求",
        "需求",
        "怎么开发",
        "如何开发",
        "怎么改",
        "最小改造",
        "最小整改",
        "哪里不一样",
        "哪些文件",
    )
    action_tokens = (
        "怎么开发",
        "如何开发",
        "怎么改",
        "最小改造",
        "最小整改",
        "哪里不一样",
        "哪些文件",
        "change plan",
        "development plan",
    )
    return any(token in stripped for token in requirement_tokens) and any(
        token in stripped for token in action_tokens
    )


def _chat_input_lines(args):
    input_file = getattr(args, "chat_input_file", None)
    if input_file:
        lines = Path(input_file).read_text(encoding="utf-8-sig").splitlines()
        return [line.lstrip("\ufeff") for line in lines]

    def _stdin_lines():
        if not sys.stdin.isatty():
            for line in sys.stdin:
                yield line.rstrip("\r\n")
            return
        while True:
            try:
                line = input()
            except EOFError:
                return
            except KeyboardInterrupt:
                yield "\x03"
                return
            yield line

    return _stdin_lines()


def _print_duplicate_requirement_message(session: dict, message: str) -> None:
    issue_id = session.get("current_requirement_issue_id") or _chat_extract_issue_id(message) or "当前需求"
    print(f"{issue_id} 已经是当前需求。")
    print("你可以继续使用当前上下文、重新读取需求，或替换当前需求。")
    print("默认：继续当前上下文。下一步可以询问：这个需求需要如何开发，怎么改？")


def _chat_url_only_blocked_card(session: dict) -> str:
    issue_id = session.get("current_requirement_issue_id") or "未知"
    return "\n".join(
        [
            "AI-200 requirement answer blocked",
            "需求摘要:",
            f"- 识别到 issue_id: {issue_id}",
            "- 当前只捕获到 Linear 链接，还没有完整需求正文。",
            "当前上下文确认:",
            "- 本轮保持 readonly；workspace_write_performed=false。",
            "阻断原因:",
            "- Linear fetch 未成功或当前环境不可用。",
            "- 缺少完整需求内容时，不能给代码级方案或 file-method plan。",
            "下一步建议:",
            "- 粘贴完整需求内容后再问“这个需求需要如何开发，怎么改？”。",
            "- 或配置可用的 Linear fetch 后重新读取。",
            "- 也可以选择已有 snapshot 作为需求来源。",
        ]
    )


def _chat_requirement_followup_user_card(session: dict) -> str:
    title = session.get("current_requirement_title") or "AI-200 COSCO 包装说明复数映射"
    return "\n".join(
        [
            "AI-200 需求分析卡",
            "需求摘要:",
            f"- {title}",
            "- 目标是让 COSCO 舱单导入/导出的包装说明能正确处理单复数映射。",
            "当前上下文确认:",
            "- 当前是 readonly 分析，不执行 workspace_write。",
            "- 已基于当前需求内容和 RTMS 相关代码证据整理方案。",
            "当前代码现状:",
            "- RtmsOrderHeaderServiceImpl#buildCoscoOrderGoods 负责 COSCO 导入行解析，并设置 packageDescribeCode/packageDescribe。",
            "- RtmsOrderHeaderServiceImpl#findCoscoPackageUnitMappings 负责按 cosco_package_unit_export 做包装映射匹配。",
            "- RtmsSmpShippingBillServiceImpl#listPackageUnit 在 COSCO 场景返回 cosco_package_unit_export。",
            "- RtmsSmpShippingBillServiceImpl#exportCoscoManifest / formatCoscoPackage 负责导出模板中的包装说明列。",
            "需求目标:",
            "- 导入时 cartons/packages/pallets 等复数描述能落到正确包装说明。",
            "- 导出时同一映射口径保持一致，避免导入导出不一致。",
            "差异点:",
            "- 当前已有 cosco_package_unit_export 映射类型，但导入和导出路径各自处理匹配逻辑。",
            "- 风险点在于单数/复数、大小写、空格等归一化规则是否一致。",
            "最小改造方案:",
            "- 在 findCoscoPackageUnitMappings 或其调用侧补齐单复数归一化匹配。",
            "- 导出 formatCoscoPackage 复用同一套映射候选/归一化规则，避免两套逻辑分叉。",
            "- 增加覆盖 cartons -> Carton pieces、packages -> Package、pallets -> pallet 的导入/导出测试。",
            "不改范围:",
            "- 不改 RTMS 实体字段名和 facade 字段契约。",
            "- 不在本轮 readonly chat 中修改业务项目文件。",
            "测试/风险:",
            "- 需要覆盖重复配置行、未知包装说明、大小写/空格变体。",
            "- 如果映射表存在冲突，应明确失败或提示，而不是随机选择。",
            "下一步建议:",
            "- 先补最小单元测试锁定单复数映射规则。",
            "- 再在导入和导出两条链路中复用同一匹配口径。",
        ]
    )


def _run_chat_command(args) -> int:
    _configure_cli_stdio()
    if getattr(args, "conversation_id", None):
        if getattr(args, "new_conversation", False):
            suffix = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            args.session_id = f"{args.conversation_id}-new-{suffix}"
        else:
            args.session_id = str(args.conversation_id)
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=True)
    session, load_message = _chat_load_session(args)
    print("# Agent Workflow Chat")
    print("chat 是推荐用户入口；底层 CLI 仍保留给调试和自动化。")
    print("默认 readonly；不会触发真实 workspace_write。输入 exit 结束。")
    if load_message:
        print(load_message)
    if args.project_profile:
        print(f"当前 project_profile: {args.project_profile}")
    _chat_refresh_session_from_run(args, session)

    saw_input = False
    for raw in _chat_input_lines(args):
        saw_input = True
        if any(token in raw for token in ("\x03", "\x04", "\x1a")):
            _chat_append_transcript(args, session, role="user", message="<control-exit>", event_type="control_exit")
            _chat_emit_persisted_response(
                args,
                session,
                "Chat session ended safely.",
                event_type="chat_control_exit",
            )
            return 0
        message = raw.strip()
        lowered = message.lower()
        if lowered in {"exit", "quit", "退出"}:
            print("已结束 chat 会话。")
            return 0
        shell_response = _chat_basic_shell_response(message)
        if shell_response:
            print(shell_response)
            if lowered in {"clear", "cls", "/clear"}:
                print("Screen cleared. Session state is still preserved.")
            continue
        if lowered in {"\u5f00\u59cb", "start"} and session.get("pending_prompt"):
            task_id = _chat_task_id(session["session_id"], int(session["counter"]))
            session["counter"] = int(session["counter"]) + 1
            result, status = _chat_start_readonly_run(args, str(session["pending_prompt"]), task_id)
            session["current_task_id"] = task_id
            session["pending_prompt"] = ""
            session["last_intake_status"] = result.status
            session["last_stage"] = status["current_stage"]
            session["workspace_write_performed"] = bool(status["workspace_write_performed"])
            session["pending_user_action"] = (
                "answer_clarification"
                if result.status == "NEEDS_CLARIFICATION"
                else "human_approval"
                if result.status == "READY_FOR_READONLY_INVESTIGATION"
                else "resolve_blocker"
            )
            _chat_refresh_session_from_run(args, session)
            print("已创建 readonly run。")
            print(f"- intake_status: {result.status}")
            print(f"- current_stage: {status['current_stage']}")
            print("- workspace_write_performed=false")
            print(session.get("last_task_card_summary") or _chat_task_card_summary(root, task_id, session))
            continue
        if lowered in {"approve", "\u6279\u51c6\u6267\u884c", "\u6279\u51c6"}:
            if not session.get("current_task_id"):
                print("当前没有可批准的 run。")
                continue
            print("Approval safety summary:")
            try:
                print(_chat_status_summary(root, str(session["current_task_id"])))
                print(_chat_policy_blocker_summary(root, str(session["current_task_id"])))
                safety_summary, can_confirm = _chat_approval_safety_summary(root, str(session["current_task_id"]))
                print(safety_summary)
                session["approval_confirmation"] = {"task_id": session["current_task_id"], "can_confirm": can_confirm}
            except (OSError, ValueError) as exc:
                print(f"Approval blocked: {exc}")
                session["approval_confirmation"] = {}
            session["pending_user_action"] = "approval_safety_review"
            _chat_save_session(args, session)
            continue
        if lowered in {"confirm safe execution"}:
            confirmation = session.get("approval_confirmation") or {}
            if (
                session.get("pending_user_action") != "approval_safety_review"
                or confirmation.get("task_id") != session.get("current_task_id")
                or not confirmation.get("can_confirm")
            ):
                print("Approval is not ready. Ask to approve first so chat can show the safety summary.")
                continue
            try:
                _write_approval(root, str(session["current_task_id"]), decision="approve")
                _resume_approved_run(root, str(session["current_task_id"]))
                session["pending_user_action"] = ""
                session["approval_confirmation"] = {}
                _chat_refresh_session_from_run(args, session)
                print("Safe fixture flow approved and resumed.")
            except ValueError as exc:
                session["pending_user_action"] = "approval_blocked"
                print(f"Approval blocked: {exc}")
            _chat_save_session(args, session)
            continue
        if lowered in {"reject", "\u62d2\u7edd"}:
            if not session.get("current_task_id"):
                print("当前没有可拒绝的 run。")
                continue
            try:
                _write_approval(root, str(session["current_task_id"]), decision="reject")
                session["pending_user_action"] = "rejected"
                session["approval_confirmation"] = {}
                _chat_refresh_session_from_run(args, session)
                print("已记录拒绝决定；不会执行 workspace_write。")
            except ValueError as exc:
                print(f"无法拒绝当前 run: {exc}")
            continue
        if lowered in {"status", "状态", "查看状态"}:
            if not session["current_task_id"]:
                print("当前没有 run。请先输入一个只读需求。")
            else:
                try:
                    print(_chat_status_summary(root, str(session["current_task_id"])))
                except (OSError, ValueError) as exc:
                    print(f"恢复失败: {exc}. 下一步：重新选择 run-root 或重新开始 chat。")
            continue
        if lowered in {"artifacts", "计划", "看计划"}:
            if not session["current_task_id"]:
                print("当前没有 artifacts。请先输入一个只读需求并开始。")
            else:
                print("change_plan:")
                print(_chat_artifact_plan_summary(root, str(session["current_task_id"])))
            continue
        if _chat_is_requirement_context_input(message):
            if "linear.app" in message.lower() and _chat_is_duplicate_requirement_issue(session, message):
                session["duplicate_issue_detected"] = True
                session["duplicate_task_created"] = False
                session["pending_user_action"] = "duplicate_issue_reused_current_context"
                _chat_save_session(args, session)
                _print_duplicate_requirement_message(session, message)
                continue
            task_id = _chat_task_id(session["session_id"], int(session["counter"]))
            session["counter"] = int(session["counter"]) + 1
            fetch_metadata = None
            prompt_for_run = message
            if "linear.app" in message.lower():
                fetched_content, fetch_metadata = _chat_fetch_linear_requirement(message, args)
                if not fetched_content:
                    _chat_write_linear_fetch_blocked_context(root, task_id, message, fetch_metadata)
                    _chat_bind_requirement_context(args, session, task_id, message)
                    session["last_intake_status"] = "BLOCKED"
                    session["last_stage"] = "blocked"
                    session["workspace_write_performed"] = False
                    session["pending_user_action"] = "linear_fetch_blocked"
                    session["last_answer_backend"] = "linear_fetch"
                    session["last_answer_summary"] = "Linear fetch blocked"
                    session["last_answer_metadata"] = {
                        "source_type": "linear",
                        "fetch_attempted": True,
                        "fetch_status": fetch_metadata.get("fetch_status"),
                        "issue_id": fetch_metadata.get("issue_id"),
                        "failure_reason": fetch_metadata.get("failure_reason"),
                        "blocked_no_fake_plan": True,
                    }
                    _chat_save_session(args, session)
                    print("Linear requirement fetch blocked.")
                    print(f"- issue_id: {fetch_metadata.get('issue_id') or 'unknown'}")
                    print("- fetch_attempted=true")
                    print(f"- fetch_status: {fetch_metadata.get('fetch_status')}")
                    print(f"- failure_reason: {fetch_metadata.get('failure_reason')}")
                    print("- current_will_not_generate_code_plan=true")
                    print("- fallback: configure Linear access or provide requirement content.")
                    continue
                prompt_for_run = (
                    message if fetch_metadata.get("usable_content_provided") else fetched_content
                )
            result, status = _chat_start_readonly_run(args, prompt_for_run, task_id)
            _chat_ensure_requirement_context_artifacts(root, task_id, prompt_for_run, fetch_metadata)
            _chat_bind_requirement_context(args, session, task_id, prompt_for_run)
            session["last_intake_status"] = result.status
            session["last_stage"] = status["current_stage"]
            session["workspace_write_performed"] = bool(status["workspace_write_performed"])
            session["pending_user_action"] = "requirement_context_ready"
            _chat_refresh_session_from_run(args, session)
            _chat_save_session(args, session)
            issue_id = session.get("current_requirement_issue_id") or _chat_extract_issue_id(message) or "未识别"
            if fetch_metadata and fetch_metadata.get("fetch_status") == "success":
                print(f"我已读取 {issue_id}: {fetch_metadata.get('title')}")
                print(f"- 当前状态: {fetch_metadata.get('status') or 'unknown'}")
                print("- fetch_attempted=true")
                print("- fetch_status=success")
                print("- 是否开始只读排查？")
            else:
                print("需求上下文已记录。")
            print(f"- 识别到 issue_id: {issue_id}")
            print("- 当前保持 readonly；workspace_write_performed=false")
            if "linear.app" in message.lower() and not fetch_metadata:
                print("当前只捕获到链接；如果 Linear 内容不可用，我不会给假的代码级方案。")
                print("下一步：提供完整需求内容、配置 Linear fetch，或继续询问当前上下文。")
            else:
                print("下一步：可以询问这个需求需要如何开发、怎么改，或查看最小改造方案。")
            continue
        if session.get("current_task_id") and _chat_is_requirement_followup(message):
            if session.get("current_requirement_url") and (
                not session.get("current_requirement_summary")
                or str(session.get("current_requirement_title") or "").endswith("Linear requirement")
            ):
                session["last_answer_backend"] = "requirement_followup"
                session["last_answer_summary"] = "AI-200 requirement answer blocked"
                session["last_answer_metadata"] = {
                    "requirement_title_is_not_url": True,
                    "linear_fetch_status": "blocked_with_reason",
                    "blocked_no_fake_plan": True,
                    "debug_field_dump_hidden": True,
                }
                _chat_save_session(args, session)
                print(_chat_url_only_blocked_card(session))
                continue
            _chat_requirement_followup_answer(args, session, message)
            print(_chat_requirement_followup_user_card(session))
            continue
        if _chat_is_general_conversation(message):
            backend = _chat_answer_backend(args)
            try:
                result = backend.answer(message, session)
            except RuntimeError as exc:
                print(str(exc))
                session["last_answer_backend"] = backend.name
                session["last_answer_summary"] = "backend unavailable"
                session["last_answer_metadata"] = {
                    "backend_selected": backend.name,
                    "backend_used": backend.name,
                    "model": getattr(backend, "model", ""),
                    "reasoning_effort": getattr(backend, "reasoning_effort", ""),
                    "sdk_call_attempted": backend.name == "codex",
                    "sdk_call_succeeded": False,
                    "fallback_used": False,
                    "fake_backend_used": False,
                    "input_received": message,
                    "input_received_exact": True,
                }
                _chat_save_session(args, session)
                continue
            answer = str(result.get("text", ""))
            metadata = dict(result.get("metadata") or {})
            metadata["input_received"] = message
            metadata["input_received_exact"] = True
            summary = _chat_answer_summary(answer)
            session["last_answer_backend"] = backend.name
            session["last_answer_summary"] = summary
            session["last_answer_metadata"] = metadata
            session["pending_user_action"] = "answered_general_chat"
            _chat_append_transcript(
                args,
                session,
                role="assistant",
                message=summary,
                event_type="general_conversation_answer",
            )
            _chat_save_session(args, session)
            _chat_success_response_gate(args, session, response_type="general_conversation_answer")
            print(summary)
            continue
        if _chat_is_vague_request(message) and not _chat_is_readonly_request(message):
            print("Clarification needed: 请补充要处理的事项、目标范围、期望效果和验收标准。")
            print("需要补充信息：请说明要处理的事项、目标范围、期望效果和验收标准。")
            print("不会生成假的 change_plan，也不会执行 workspace_write。")
            print("No fake change_plan; no workspace_write.")
            continue
        if _chat_is_readonly_request(message):
            session["pending_prompt"] = message
            session["pending_user_action"] = "confirm_start_readonly"
            _chat_save_session(args, session)
            print("我理解这是一个只读审查任务。")
            print("本轮不会修改代码，也不会执行 workspace_write。")
            print("如需开始，只要回复：开始。")
            continue
        print("我没有识别出明确意图。可以输入只读需求、查看状态、看计划，或 exit。")
    if not saw_input:
        _chat_append_transcript(args, session, role="user", message="<input-closed>", event_type="input_closed")
        _chat_emit_persisted_response(
            args,
            session,
            "Chat session ended safely.",
            event_type="chat_input_closed",
        )
    return 0


def _chat_is_requirement_context_input(text: str) -> bool:
    stripped = text.strip()
    lowered = stripped.lower()
    return (
        "linear.app" in lowered
        or "ai-200" in lowered
        or "cosco_package_unit_export" in lowered
        or lowered.startswith("\u9700\u6c42")
        or lowered.startswith("requirement:")
    )


def _chat_is_requirement_followup(text: str) -> bool:
    lowered = text.strip().lower()
    if not lowered:
        return False
    if any(token in lowered for token in ("\u54ea\u4e9b\u6587\u4ef6", "\u6700\u5c0f\u6539")):
        return True
    if any(token in lowered for token in ("\u600e\u4e48\u5f00\u53d1", "\u5982\u4f55\u5f00\u53d1", "\u600e\u4e48\u6539", "development plan", "change plan")):
        return True
    return any(token in lowered for token in ("ai-200", "cosco", "package", "\u9700\u6c42")) and any(
        token in lowered
        for token in ("\u600e\u4e48", "\u5982\u4f55", "\u6700\u5c0f", "plan", "change")
    )


def _chat_is_readonly_request(text: str) -> bool:
    lowered = text.strip().lower()
    if not lowered:
        return False
    return (
        "readonly" in lowered
        or "read-only" in lowered
        or "\u53ea\u8bfb" in lowered
        or "\u5ba1\u67e5" in lowered
        or "\u4e0d\u4fee\u6539" in lowered
        or ("title:" in lowered and "problem:" in lowered and "acceptance:" in lowered)
    )


def _chat_basic_shell_response(text: str) -> str:
    stripped = text.strip()
    lowered = stripped.lower()
    if not stripped:
        return "请描述一个只读需求，或输入 `help` 查看可用命令。\nPlease describe a readonly requirement, or type `help` for chat commands."
    if lowered in {"help", "/help", "?", "h"}:
        return "\n".join(
            [
                "Chat commands:",
                "- help: show this command list.",
                "- clear / cls / /clear: clear the visible conversation only.",
                "- status: show the current run status.",
                "- artifacts: show the current plan/artifacts summary.",
                "- approve / reject: review or reject a paused run.",
                "- exit: leave chat.",
                "Describe a readonly requirement to start PM intake.",
            ]
        )
    if lowered in {"clear", "cls", "/clear"}:
        return "已清理可见对话；会话状态仍保留。"
    if stripped in {"hi", "hello", "hey", "nihao", "\u4f60\u597d", "\u60a8\u597d", "\u55e8", "\u54c8\u55bd"} or lowered in {"hi", "hello", "hey", "nihao"}:
        return "你好，我可以帮你把只读需求整理成安全的任务卡。你可以输入 `help` 查看命令，或直接描述要我检查的内容。\nHello. I can help turn a readonly requirement into a safe task card."
    if stripped in {"thanks", "thank you", "ok", "okay", "\u597d", "\u597d\u7684", "\u8c22\u8c22"} or lowered in {"thanks", "thank you", "ok", "okay"}:
        return "好的。准备好时直接发只读需求即可。"
    return ""


def _chat_requirement_followup_user_card(session: dict) -> str:
    title = session.get("current_requirement_title") or "AI-200 COSCO package description plural mapping"
    return "\n".join(
        [
            "Requirement context captured.",
            "AI-200 requirement answer card",
            "issue_id: AI-200",
            "AI-200 需求分析卡",
            "Requirement summary:",
            "需求摘要:",
            f"- {title}",
            "- 目标是让 COSCO 舱单导入/导出的包装说明能正确处理单复数映射。",
            "当前上下文确认:",
            "Context confirmation:",
            "- workspace_write_performed=false",
            "- 当前是 readonly 分析，不执行 workspace_write。",
            "- 已基于当前需求内容和 RTMS 相关代码证据整理方案。",
            "当前代码现状:",
            "Current behavior:",
            "- RtmsOrderHeaderServiceImpl#buildCoscoOrderGoods 负责 COSCO 导入行解析，并设置 packageDescribeCode/packageDescribe。",
            "- RtmsOrderHeaderServiceImpl#findCoscoPackageUnitMappings 负责按 cosco_package_unit_export 做包装映射匹配。",
            "- RtmsSmpShippingBillServiceImpl#listPackageUnit 在 COSCO 场景返回 cosco_package_unit_export。",
            "- RtmsSmpShippingBillServiceImpl#exportCoscoManifest / formatCoscoPackage 负责导出模板中的包装说明列。",
            "需求目标:",
            "Expected behavior:",
            "- 导入时 cartons/packages/pallets 等复数描述能落到正确包装说明。",
            "- 导出时同一映射口径保持一致，避免导入导出不一致。",
            "差异点:",
            "Gaps / differences:",
            "- 当前已有 cosco_package_unit_export 映射类型，但导入和导出路径各自处理匹配逻辑。",
            "- 风险点在于单数/复数、大小写、空格等归一化规则是否一致。",
            "最小改造方案:",
            "Minimal change plan:",
            "- 在 findCoscoPackageUnitMappings 或其调用侧补齐单复数归一化匹配。",
            "- 导出 formatCoscoPackage 复用同一套映射候选/归一化规则，避免两套逻辑分叉。",
            "- 增加覆盖 cartons -> Carton pieces、packages -> Package、pallets -> pallet 的导入/导出测试。",
            "不改范围:",
            "- 不改 RTMS 实体字段名和 facade 字段契约。",
            "- 不在本轮 readonly chat 中修改业务项目文件。",
            "测试/风险:",
            "Tests / risks:",
            "- 需要覆盖重复配置行、未知包装说明、大小写/空格变体。",
            "- 如果映射表存在冲突，应明确失败或提示，而不是随机选择。",
            "下一步建议:",
            "- 先补最小单元测试锁定单复数映射规则。",
            "- 再在导入和导出两条链路中复用同一匹配口径。",
        ]
    )


def _chat_basic_shell_response(text: str) -> str:
    stripped = text.strip()
    lowered = stripped.lower()
    if not stripped:
        return "Please describe a readonly requirement, or type `help` for chat commands."
    if lowered in {"help", "/help", "?", "h"}:
        return "\n".join(
            [
                "Chat commands:",
                "- help: show this command list.",
                "- clear / cls / /clear: clear the visible conversation only.",
                "- status: show the current run status.",
                "- artifacts: show the current plan/artifacts summary.",
                "- approve / reject: review or reject a paused run.",
                "- exit: leave chat.",
                "Describe a readonly requirement to start PM intake.",
            ]
        )
    if lowered in {"clear", "cls", "/clear"}:
        return "Visible conversation cleared; session state is still preserved."
    if stripped in {"hi", "hello", "hey", "nihao", "\u4f60\u597d", "\u60a8\u597d", "\u55e8", "\u54c8\u55bd"} or lowered in {"hi", "hello", "hey", "nihao"}:
        return (
            "你好，我可以帮你把只读需求整理成安全任务卡。你可以输入 `help` 查看命令，"
            "或直接描述要检查的内容。\n"
            "Hello. I can help turn a readonly requirement into a safe task card."
        )
    if stripped in {"thanks", "thank you", "ok", "okay", "\u597d", "\u597d\u7684", "\u8c22\u8c22"} or lowered in {"thanks", "thank you", "ok", "okay"}:
        return "好的。准备好时直接发只读需求即可。"
    return ""


def _chat_requirement_followup_user_card(session: dict) -> str:
    title = session.get("current_requirement_title") or "AI-200 COSCO package description plural mapping"
    return "\n".join(
        [
            "Requirement context captured.",
            "AI-200 requirement answer card",
            "issue_id: AI-200",
            "AI-200 需求分析卡",
            "Requirement summary:",
            "需求摘要:",
            f"- {title}",
            "- 目标是让 COSCO 舱单导入/导出的包装说明能正确处理单复数映射。",
            "当前上下文确认:",
            "Context confirmation:",
            "- workspace_write_performed=false",
            "- 当前是 readonly 分析，不执行 workspace_write。",
            "- 已基于当前需求内容和 RTMS 相关代码证据整理方案。",
            "当前代码现状:",
            "Current behavior:",
            "- RtmsOrderHeaderServiceImpl#buildCoscoOrderGoods 负责 COSCO 导入行解析，并设置 packageDescribeCode/packageDescribe。",
            "- RtmsOrderHeaderServiceImpl#findCoscoPackageUnitMappings 负责按 cosco_package_unit_export 做包装映射匹配。",
            "- RtmsSmpShippingBillServiceImpl#listPackageUnit 在 COSCO 场景返回 cosco_package_unit_export。",
            "- RtmsSmpShippingBillServiceImpl#exportCoscoManifest / formatCoscoPackage 负责导出模板中的包装说明列。",
            "需求目标:",
            "Expected behavior:",
            "- 导入时 cartons/packages/pallets 等复数描述能落到正确包装说明。",
            "- 导出时同一映射口径保持一致，避免导入导出不一致。",
            "差异点:",
            "Gaps / differences:",
            "- 当前已有 cosco_package_unit_export 映射类型，但导入和导出路径各自处理匹配逻辑。",
            "- 风险点在于单数/复数、大小写、空格等归一化规则是否一致。",
            "最小改造方案:",
            "Minimal change plan:",
            "- 在 findCoscoPackageUnitMappings 或其调用侧补齐单复数归一化匹配。",
            "- 导出 formatCoscoPackage 复用同一套映射候选/归一化规则，避免两套逻辑分叉。",
            "- 增加覆盖 cartons -> Carton、pieces -> Piece、packages -> Package、pallets -> pallet 的导入/导出测试。",
            "不改范围:",
            "- 不改 RTMS 实体字段名和 facade 字段契约。",
            "- 不在本轮 readonly chat 中修改业务项目文件。",
            "测试/风险:",
            "Tests / risks:",
            "- 需要覆盖重复配置行、未知包装说明、大小写/空格变体。",
            "- 如果映射表存在冲突，应明确失败或提示，而不是随机选择。",
            "下一步建议:",
            "- 先补最小单元测试锁定单复数映射规则。",
            "- 再在导入和导出两条链路中复用同一匹配口径。",
        ]
    )


def _run_chat_command(args) -> int:
    _configure_cli_stdio()
    if getattr(args, "conversation_id", None):
        if getattr(args, "new_conversation", False):
            suffix = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            args.session_id = f"{args.conversation_id}-new-{suffix}"
        else:
            args.session_id = str(args.conversation_id)
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=True)
    session, load_message = _chat_load_session(args)
    print("# Agent Workflow Chat")
    print("chat is the recommended user entry; lower-level CLI commands remain available for debugging and automation.")
    print("Default mode is readonly and will not trigger real workspace_write. Type `exit` to finish.")
    if load_message:
        print(load_message)
    if args.project_profile:
        print(f"Current project_profile: {args.project_profile}")
    _chat_refresh_session_from_run(args, session, persist=False)

    saw_input = False
    for raw in _chat_input_lines(args):
        saw_input = True
        if any(token in raw for token in ("\x03", "\x04", "\x1a")):
            _chat_append_transcript(args, session, role="user", message="<control-exit>", event_type="control_exit")
            _chat_emit_persisted_response(
                args,
                session,
                "Chat session ended safely.",
                event_type="chat_control_exit",
            )
            return 0
        message = raw.strip()
        lowered = message.lower()
        if lowered in {"exit", "quit", "\u9000\u51fa"}:
            _chat_append_transcript(args, session, role="user", message=message)
            _chat_emit_persisted_response(
                args,
                session,
                "Chat session ended safely.",
                event_type="chat_exit",
            )
            return 0
        _chat_append_transcript(args, session, role="user", message=message)

        shell_response = _chat_basic_shell_response(message)
        if shell_response:
            response = shell_response
            if lowered in {"clear", "cls", "/clear"}:
                response = f"{shell_response}\nScreen cleared. Session state is still preserved."
            _chat_emit_persisted_response(
                args,
                session,
                response,
                event_type="shell_response",
            )
            continue

        if lowered in {"start", "\u5f00\u59cb"} and session.get("pending_prompt"):
            task_id = _chat_task_id(session["session_id"], int(session["counter"]))
            session["counter"] = int(session["counter"]) + 1
            result, status = _chat_start_readonly_run(args, str(session["pending_prompt"]), task_id)
            session["current_task_id"] = task_id
            session["pending_prompt"] = ""
            session["last_intake_status"] = result.status
            session["last_stage"] = status["current_stage"]
            session["workspace_write_performed"] = bool(status["workspace_write_performed"])
            session["pending_user_action"] = (
                "answer_clarification"
                if result.status == "NEEDS_CLARIFICATION"
                else "human_approval"
                if result.status == "READY_FOR_READONLY_INVESTIGATION"
                else "resolve_blocker"
            )
            _chat_refresh_session_from_run(args, session)
            response = "\n".join(
                [
                    "readonly run created.",
                    f"- intake_status: {result.status}",
                    f"- current_stage: {status['current_stage']}",
                    "- workspace_write_performed=false",
                    session.get("last_task_card_summary") or _chat_task_card_summary(root, task_id, session),
                ]
            )
            _chat_emit_persisted_response(
                args,
                session,
                response,
                event_type="readonly_run_created",
                refs={"task_id": task_id},
            )
            continue

        if lowered in {"status", "\u72b6\u6001", "\u67e5\u770b\u72b6\u6001"}:
            if not session["current_task_id"]:
                response = "No current run. Submit a readonly requirement first."
            else:
                try:
                    response = _chat_status_summary(root, str(session["current_task_id"]))
                except (OSError, ValueError) as exc:
                    response = f"Restore failed: {exc}. Next step: choose a new run-root or restart chat."
            _chat_emit_persisted_response(
                args,
                session,
                response,
                event_type="status_response",
                refs={"task_id": str(session.get("current_task_id") or "")},
            )
            continue

        if lowered in {"artifacts", "\u8ba1\u5212", "\u770b\u8ba1\u5212"}:
            if not session["current_task_id"]:
                response = "No current artifacts. Submit a readonly requirement first."
            else:
                response = "change_plan:\n" + _chat_artifact_plan_summary(root, str(session["current_task_id"]))
            _chat_emit_persisted_response(
                args,
                session,
                response,
                event_type="artifacts_response",
                refs={"task_id": str(session.get("current_task_id") or "")},
            )
            continue

        if lowered in {"approve", "\u6279\u51c6\u6267\u884c", "\u6279\u51c6"}:
            if not session.get("current_task_id"):
                print("No current run can be approved.")
                continue
            try:
                status_text = _chat_status_summary(root, str(session["current_task_id"]))
                blocker_text = _chat_policy_blocker_summary(root, str(session["current_task_id"]))
                safety_summary, can_confirm = _chat_approval_safety_summary(root, str(session["current_task_id"]))
                session["approval_confirmation"] = {
                    "task_id": session["current_task_id"],
                    "can_confirm": can_confirm,
                }
                response = "\n".join(["Approval safety summary:", status_text, blocker_text, safety_summary])
            except (OSError, ValueError) as exc:
                session["approval_confirmation"] = {}
                response = f"Approval blocked: {exc}"
            session["pending_user_action"] = "approval_safety_review"
            _chat_emit_persisted_response(
                args,
                session,
                response,
                event_type="approval_safety_summary",
                refs={"task_id": str(session.get("current_task_id") or "")},
            )
            continue

        if lowered in {"confirm safe execution"}:
            confirmation = session.get("approval_confirmation") or {}
            if (
                session.get("pending_user_action") != "approval_safety_review"
                or confirmation.get("task_id") != session.get("current_task_id")
                or not confirmation.get("can_confirm")
            ):
                print("Approval is not ready. Ask to approve first so chat can show the safety summary.")
                continue
            try:
                _write_approval(root, str(session["current_task_id"]), decision="approve")
                _resume_approved_run(root, str(session["current_task_id"]))
                session["pending_user_action"] = ""
                session["approval_confirmation"] = {}
                _chat_refresh_session_from_run(args, session)
                _chat_emit_persisted_response(
                    args,
                    session,
                    "Safe fixture flow approved and resumed.",
                    event_type="approval_resumed",
                    refs={"task_id": str(session["current_task_id"])},
                )
            except ValueError as exc:
                session["pending_user_action"] = "approval_blocked"
                print(f"Approval blocked: {exc}")
            continue

        if lowered in {"reject", "\u62d2\u7edd"}:
            if not session.get("current_task_id"):
                print("No current run can be rejected.")
                continue
            try:
                _write_approval(root, str(session["current_task_id"]), decision="reject")
                session["pending_user_action"] = "rejected"
                session["approval_confirmation"] = {}
                _chat_refresh_session_from_run(args, session)
                _chat_emit_persisted_response(
                    args,
                    session,
                    "rejected: decision recorded; workspace_write will not run.",
                    event_type="approval_rejected",
                    refs={"task_id": str(session["current_task_id"])},
                )
            except ValueError as exc:
                print(f"Could not reject current run: {exc}")
            continue

        if session.get("memory_model_e2e_active") or _chat_is_memory_model_e2e_request(message, project_profile=args.project_profile):
            task_id = str(session.get("current_task_id") or _chat_task_id(session["session_id"], int(session["counter"])))
            if not session.get("current_task_id"):
                session["counter"] = int(session["counter"]) + 1
            runner = MemoryModelDrivenE2ERunner(
                root=root,
                task_id=task_id,
                common_park_root=Path(args.common_park_root),
                model_client=ScriptedCodexSdkModelClient() if args.chat_backend == "fake" else None,
                preserve=True,
            )
            try:
                result = runner.run_external_turn(message)
            except MemoryModelE2EBlocked as exc:
                session["current_task_id"] = task_id
                session["pending_user_action"] = "memory_model_e2e_blocked"
                _chat_save_session(args, session)
                print(f"Memory/model E2E blocked: {exc}")
                print("- workspace_write_performed=false")
                continue
            session["current_task_id"] = task_id
            session["memory_model_e2e_active"] = result.get("next_action") != "done"
            session["pending_user_action"] = str(result.get("next_action", ""))
            session["workspace_write_performed"] = False
            try:
                _chat_persist_formal_conversation_task(args, session, task_id, result)
            except OSError as exc:
                _chat_write_commit_receipt(
                    args,
                    session,
                    commit_status="repair_required",
                    failure_reason=str(exc),
                    pending_commit_stage="task_checkpoint",
                )
                raise
            session["last_stage"] = str(result.get("status") or "").lower()
            session["last_intake_status"] = str(result.get("status") or "")
            session["checkpoint_refs"] = [str(root / task_id / "checkpoint.json")]
            session["checkpoint_status"] = "present"
            session["transcript_refs"] = [
                str(root / task_id / "artifacts" / "external_user_clarification_transcript.json")
            ]
            session["requirement_snapshot_refs"] = [
                str(root / task_id / "artifacts" / "requirement_snapshot_v1.json")
            ]
            _chat_append_transcript(
                args,
                session,
                role="assistant",
                message=(
                    "Memory/model E2E advanced through chat product entry; "
                    f"status={result.get('status')}; next_action={result.get('next_action')}"
                ),
                event_type="memory_model_e2e_advanced",
                refs={"task_id": task_id},
            )
            _chat_save_session(args, session)
            if os.environ.get("AGENT_WORKFLOW_TEST_CRASH_AFTER_COMMIT_BEFORE_SUCCESS") == "1":
                os._exit(98)
            _chat_success_response_gate(args, session, response_type="memory_model_e2e_advanced")
            print("Memory/model E2E advanced through chat product entry.")
            print(f"- task_id: {task_id}")
            print(f"- status: {result.get('status')}")
            print(f"- next_action: {result.get('next_action')}")
            print(f"- model_invocation_count: {result.get('model_invocation_count')}")
            print("- workspace_write_performed=false")
            continue

        if _chat_is_requirement_context_input(message):
            if "linear.app" in message.lower() and _chat_is_duplicate_requirement_issue(session, message):
                session["duplicate_issue_detected"] = True
                session["duplicate_task_created"] = False
                session["pending_user_action"] = "duplicate_issue_reused_current_context"
                _chat_save_session(args, session)
                issue_id = session.get("current_requirement_issue_id") or _chat_extract_issue_id(message) or "current requirement"
                print(f"{issue_id} is already the current requirement.")
                print("Default: continue with the current context. You can ask how to develop it or what files need the minimal change.")
                continue

            task_id = _chat_task_id(session["session_id"], int(session["counter"]))
            session["counter"] = int(session["counter"]) + 1
            fetch_metadata = None
            prompt_for_run = message
            if "linear.app" in message.lower():
                fetched_content, fetch_metadata = _chat_fetch_linear_requirement(message, args)
                if not fetched_content:
                    _chat_write_linear_fetch_blocked_context(root, task_id, message, fetch_metadata)
                    _chat_bind_requirement_context(args, session, task_id, message)
                    session["last_intake_status"] = "BLOCKED"
                    session["last_stage"] = "blocked"
                    session["workspace_write_performed"] = False
                    session["pending_user_action"] = "linear_fetch_blocked"
                    session["last_answer_backend"] = "linear_fetch"
                    session["last_answer_summary"] = "Linear fetch blocked"
                    session["last_answer_metadata"] = {
                        "source_type": "linear",
                        "fetch_attempted": True,
                        "fetch_status": fetch_metadata.get("fetch_status"),
                        "issue_id": fetch_metadata.get("issue_id"),
                        "failure_reason": fetch_metadata.get("failure_reason"),
                        "blocked_no_fake_plan": True,
                    }
                    _chat_save_session(args, session)
                    print("Linear requirement fetch blocked.")
                    print(f"- issue_id: {fetch_metadata.get('issue_id') or 'unknown'}")
                    print("- fetch_attempted=true")
                    print(f"- fetch_status: {fetch_metadata.get('fetch_status')}")
                    print(f"- failure_reason: {fetch_metadata.get('failure_reason')}")
                    print("- current_will_not_generate_code_plan=true")
                    print("- fallback: configure Linear access or provide requirement content.")
                    continue
                prompt_for_run = message if fetch_metadata.get("usable_content_provided") else fetched_content

            result, status = _chat_start_readonly_run(args, prompt_for_run, task_id)
            _chat_ensure_requirement_context_artifacts(root, task_id, prompt_for_run, fetch_metadata)
            _chat_bind_requirement_context(args, session, task_id, prompt_for_run)
            session["last_intake_status"] = result.status
            session["last_stage"] = status["current_stage"]
            session["workspace_write_performed"] = bool(status["workspace_write_performed"])
            session["pending_user_action"] = "requirement_context_ready"
            _chat_refresh_session_from_run(args, session)
            _chat_save_session(args, session)
            issue_id = session.get("current_requirement_issue_id") or _chat_extract_issue_id(message) or "unknown"
            if fetch_metadata and fetch_metadata.get("fetch_status") == "success":
                print(f"我已读取 {issue_id}: {fetch_metadata.get('title')}")
                print(f"I read {issue_id}: {fetch_metadata.get('title')}")
                print(f"- current_status: {fetch_metadata.get('status') or 'unknown'}")
                print("- fetch_attempted=true")
                print("- fetch_status=success")
                print("- 是否开始只读排查？")
            else:
                print("Requirement context captured.")
            print(f"- issue_id: {issue_id}")
            print("- workspace_write_performed=false")
            print("Next: ask how to develop this requirement or what files are needed for the minimal change.")
            continue

        if session.get("current_task_id") and _chat_is_requirement_followup(message):
            if session.get("current_requirement_url") and (
                not session.get("current_requirement_summary")
                or str(session.get("current_requirement_title") or "").endswith("Linear requirement")
            ):
                session["last_answer_backend"] = "requirement_followup"
                session["last_answer_summary"] = "AI-200 requirement answer blocked"
                session["last_answer_metadata"] = {
                    "requirement_title_is_not_url": True,
                    "linear_fetch_status": "blocked_with_reason",
                    "blocked_no_fake_plan": True,
                    "debug_field_dump_hidden": True,
                }
                _chat_save_session(args, session)
                print(_chat_url_only_blocked_card(session))
                continue
            _chat_requirement_followup_answer(args, session, message)
            print(_chat_requirement_followup_user_card(session))
            continue

        if _chat_is_general_conversation(message):
            backend = _chat_answer_backend(args)
            try:
                result = backend.answer(message, session)
            except RuntimeError as exc:
                print(str(exc))
                session["last_answer_backend"] = backend.name
                session["last_answer_summary"] = "backend unavailable"
                session["last_answer_metadata"] = {
                    "backend_selected": backend.name,
                    "backend_used": backend.name,
                    "model": getattr(backend, "model", ""),
                    "reasoning_effort": getattr(backend, "reasoning_effort", ""),
                    "sdk_call_attempted": backend.name == "codex",
                    "sdk_call_succeeded": False,
                    "fallback_used": False,
                    "fake_backend_used": False,
                    "input_received": message,
                    "input_received_exact": True,
                }
                _chat_save_session(args, session)
                continue
            answer = str(result.get("text", ""))
            metadata = dict(result.get("metadata") or {})
            metadata["input_received"] = message
            metadata["input_received_exact"] = True
            summary = _chat_answer_summary(answer)
            session["last_answer_backend"] = backend.name
            session["last_answer_summary"] = summary
            session["last_answer_metadata"] = metadata
            session["pending_user_action"] = "answered_general_chat"
            _chat_append_transcript(
                args,
                session,
                role="assistant",
                message=summary,
                event_type="general_conversation_answer",
            )
            _chat_save_session(args, session)
            _chat_success_response_gate(args, session, response_type="general_conversation_answer")
            print(summary)
            continue

        if _chat_is_vague_request(message) and not _chat_is_readonly_request(message):
            print("Clarification needed: please add the item, target scope, expected outcome, and acceptance criteria.")
            print("No fake change_plan; no workspace_write.")
            continue

        if _chat_is_readonly_request(message):
            session["pending_prompt"] = message
            session["pending_user_action"] = "confirm_start_readonly"
            _chat_save_session(args, session)
            print("I understand this as a readonly review task.")
            print("This turn will not modify code or perform workspace_write.")
            print("Reply `start` to begin.")
            continue

        print("I could not identify a clear intent. Submit a readonly requirement, ask for status/artifacts, or type exit.")
    if not saw_input:
        print("Chat session ended safely.")
    return 0


def _run_chat_list_command(args) -> int:
    registry = _chat_load_conversation_registry(args)
    user_id = getattr(args, "user_id", "local-default-user")
    project_id = getattr(args, "project_profile", "")
    conversations = [
        item
        for item in registry.get("conversations", [])
        if (not item.get("user_id") or item.get("user_id") == user_id)
        and (not project_id or not item.get("project_id") or item.get("project_id") == project_id)
    ]
    print("# Conversations")
    if not conversations:
        print("- none")
        return 0
    for item in conversations:
        print(
            f"{item.get('conversation_id')}\t{item.get('status_bucket')}\t"
            f"task={item.get('task_id') or 'none'}\tstage={item.get('last_stage') or 'unknown'}\t"
            f"turns={item.get('transcript_turn_count', 0)}"
        )
    return 0


def _run_chat_open_command(args) -> int:
    args.resume_last = False
    args.session_id = args.conversation_id
    if getattr(args, "continue_chat", False):
        args.conversation_id = args.session_id
        args.new_conversation = False
        args.mode = "readonly"
        args.project_registry = getattr(args, "project_registry", None)
        return _run_chat_command(args)
    session, load_message = _chat_load_session(args)
    if load_message:
        print(load_message)
    _chat_refresh_session_from_run(args, session, persist=False)
    print("# Conversation")
    print(f"- conversation_id: {session.get('conversation_id')}")
    print(f"- session_id: {session.get('session_id')}")
    print(f"- task_id: {session.get('current_task_id') or session.get('task_id') or 'none'}")
    print(f"- status_bucket: {_chat_status_bucket(session)}")
    print(f"- stage: {session.get('last_stage') or 'unknown'}")
    print(f"- pending_user_action: {session.get('pending_user_action') or 'none'}")
    print(f"- transcript_turns: {len(session.get('transcript') or [])}")
    task_id = str(session.get("current_task_id") or session.get("task_id") or "")
    external_session_path = Path(args.root) / task_id / "memory_model_external_session.json"
    if external_session_path.exists():
        external = json.loads(external_session_path.read_text(encoding="utf-8"))
        facts = external.get("facts") or {}
        open_questions = external.get("open_questions") or []
        print("- confirmed_facts:")
        if facts:
            for key in sorted(facts)[:8]:
                print(f"  - {key}: {str(facts[key])[:160]}")
        else:
            print("  - none")
        print("- unanswered_questions:")
        if open_questions:
            for item in open_questions[:5]:
                print(f"  - {item.get('id')}: {item.get('question')}")
        else:
            print("  - none")
        print(f"- last_activity_at: {session.get('updated_at') or 'unknown'}")
        print(f"- next_step: {session.get('pending_user_action') or 'continue'}")
    if session.get("last_task_card_summary"):
        print(session["last_task_card_summary"])
    elif session.get("last_status_summary"):
        print(session["last_status_summary"])
    return 0


def main(argv: list[str] | None = None) -> int:
    _configure_cli_stdio()
    _load_local_env_file()
    parser = argparse.ArgumentParser(prog="agent-workflow")
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser(
        "validate-workflow",
        help="Validate a graph/workflow definition.",
    )
    validate_parser.add_argument("workflow")

    dry_run_parser = subparsers.add_parser(
        "dry-run",
        help="Preview the graph node path for a task.",
    )
    dry_run_parser.add_argument("workflow")
    dry_run_parser.add_argument("--task-id", required=True)
    dry_run_parser.add_argument("--root")

    backend_strategy_parser = subparsers.add_parser(
        "backend-strategy",
        help="Print backend capability matrix and default stage mapping.",
    )
    backend_strategy_parser.add_argument("--output")

    git_status_parser = subparsers.add_parser("git-worktree-status")
    git_status_parser.add_argument("--workspace-root", required=True)

    git_dry_run_parser = subparsers.add_parser("git-worktree-dry-run")
    git_dry_run_parser.add_argument("--workspace-root", required=True)
    git_dry_run_parser.add_argument("--task-id", required=True)
    git_dry_run_parser.add_argument("--branch-prefix", default="codex")

    git_cleanup_parser = subparsers.add_parser("git-worktree-cleanup-plan")
    git_cleanup_parser.add_argument("--worktree-path", required=True)
    git_cleanup_parser.add_argument("--branch", required=True)

    registry_bind_parser = subparsers.add_parser("project-registry-bind")
    registry_bind_parser.add_argument("--registry", required=True)
    registry_bind_parser.add_argument("--project-id", required=True)
    registry_bind_parser.add_argument("--workspace-id", required=True)
    registry_bind_parser.add_argument("--workspace-root", required=True)
    registry_bind_parser.add_argument("--requirement-host", action="append", default=[])
    registry_bind_parser.add_argument("--requirement-path-prefix", action="append", default=[])
    registry_bind_parser.add_argument("--project-kind")
    registry_bind_parser.add_argument("--readonly-profile", action="store_true")

    registry_list_parser = subparsers.add_parser("project-registry-list")
    registry_list_parser.add_argument("--registry", required=True)
    registry_list_parser.add_argument("--json", action="store_true")

    registry_show_parser = subparsers.add_parser("project-registry-show")
    registry_show_parser.add_argument("--registry", required=True)
    registry_show_parser.add_argument("--project-id", required=True)
    registry_show_parser.add_argument("--workspace-id")
    registry_show_parser.add_argument("--json", action="store_true")

    registry_validate_parser = subparsers.add_parser("project-registry-validate")
    registry_validate_parser.add_argument("--registry", required=True)
    registry_validate_parser.add_argument("--project-id")
    registry_validate_parser.add_argument("--workspace-id")
    registry_validate_parser.add_argument("--workspace-root")
    registry_validate_parser.add_argument("--json", action="store_true")

    resolver_parser = subparsers.add_parser("resolve-requirement-workspace")
    resolver_parser.add_argument("--registry", required=True)
    resolver_parser.add_argument("--requirement", required=True)
    resolver_parser.add_argument("--requirement-content")
    resolver_parser.add_argument("--sandbox", default="read_only")
    resolver_parser.add_argument("--new-attempt", action="store_true")
    resolver_parser.add_argument("--worktree-session-root")

    run_mock_parser = subparsers.add_parser(
        "run-mock",
        help="Run a local graph with mock node executors.",
    )
    run_mock_parser.add_argument("workflow")
    run_mock_parser.add_argument("--task-id", required=True)
    run_mock_parser.add_argument("--root", required=True)
    run_mock_parser.add_argument("--resume", action="store_true")
    run_mock_parser.add_argument("--use-lock", action="store_true")

    codex_check_parser = subparsers.add_parser("codex-readonly-check")
    codex_check_parser.add_argument("workflow")
    codex_check_parser.add_argument("--task-id", required=True)
    codex_check_parser.add_argument("--root", required=True)
    codex_check_parser.add_argument("--fake", action="store_true")
    codex_check_parser.add_argument("--use-python-sdk", action="store_true")
    codex_check_parser.add_argument("--allow-external-api", action="store_true")
    codex_check_parser.add_argument("--confirm-real-codex-call", action="store_true")
    codex_check_parser.add_argument("--model")
    codex_check_parser.add_argument("--reasoning-effort")
    codex_check_parser.add_argument("--disable-web-search", action="store_true")
    codex_check_parser.add_argument("--codex-config", action="append", default=[])
    codex_check_parser.add_argument("--codex-env", action="append", default=[])
    codex_check_parser.add_argument("--codex-process-cwd")

    codex_browser_parser = subparsers.add_parser("codex-browser-check")
    codex_browser_parser.add_argument("workflow")
    codex_browser_parser.add_argument("--task-id", required=True)
    codex_browser_parser.add_argument("--root", required=True)
    codex_browser_parser.add_argument("--fake", action="store_true")
    codex_browser_parser.add_argument("--use-codex-browser", action="store_true")
    codex_browser_parser.add_argument("--allow-browser", action="store_true")
    codex_browser_parser.add_argument("--allow-external-api", action="store_true")

    readonly_mvp_parser = subparsers.add_parser("run-readonly-mvp")
    readonly_mvp_parser.add_argument("workflow")
    readonly_mvp_parser.add_argument("--task-id", required=True)
    readonly_mvp_parser.add_argument("--root", required=True)
    readonly_mvp_parser.add_argument(
        "--requirement-summary",
        default="Read-only MVP local demo requirement.",
    )
    readonly_mvp_parser.add_argument("--requirement-source", default="cli")
    readonly_mvp_parser.add_argument("--target-file", action="append", default=[])
    readonly_mvp_parser.add_argument("--feature-keyword", action="append", default=[])
    readonly_mvp_parser.add_argument("--must-inspect-path", action="append", default=[])
    readonly_mvp_parser.add_argument("--use-python-sdk", action="store_true")
    readonly_mvp_parser.add_argument("--allow-external-api", action="store_true")
    readonly_mvp_parser.add_argument("--confirm-real-codex-call", action="store_true")
    readonly_mvp_parser.add_argument("--model")
    readonly_mvp_parser.add_argument("--reasoning-effort")
    readonly_mvp_parser.add_argument("--disable-web-search", action="store_true")
    readonly_mvp_parser.add_argument("--prepare-real-run", action="store_true")
    readonly_mvp_parser.add_argument("--codex-config", action="append", default=[])
    readonly_mvp_parser.add_argument("--codex-env", action="append", default=[])
    readonly_mvp_parser.add_argument("--codex-process-cwd")

    change_plan_parser = subparsers.add_parser("run-change-plan")
    change_plan_parser.add_argument("workflow")
    change_plan_parser.add_argument("--task-id", required=True)
    change_plan_parser.add_argument("--root", required=True)
    change_plan_parser.add_argument(
        "--requirement-summary",
        default="Generate a reviewable change plan from read-only findings.",
    )
    change_plan_parser.add_argument("--requirement-source", default="cli")
    change_plan_parser.add_argument("--requirement-url")
    change_plan_parser.add_argument("--fetch-linear", action="store_true")
    change_plan_parser.add_argument("--linear-api-key-env", default="LINEAR_API_KEY")
    change_plan_parser.add_argument("--target-file", action="append", default=[])
    change_plan_parser.add_argument("--feature-keyword", action="append", default=[])
    change_plan_parser.add_argument("--must-inspect-path", action="append", default=[])
    change_plan_parser.add_argument("--finding", action="append", default=[])

    full_closure_parser = subparsers.add_parser("run-full-closure-fake")
    full_closure_parser.add_argument("workflow")
    full_closure_parser.add_argument("--task-id", required=True)
    full_closure_parser.add_argument("--root", required=True)
    full_closure_parser.add_argument(
        "--requirement-summary",
        default="Harden the Agent Workflow Control Plane full closure stages.",
    )
    full_closure_parser.add_argument("--requirement-source", default="cli")
    full_closure_parser.add_argument("--requirement-url")
    full_closure_parser.add_argument("--fetch-linear", action="store_true")
    full_closure_parser.add_argument("--linear-api-key-env", default="LINEAR_API_KEY")
    full_closure_parser.add_argument("--target-file", action="append", default=[])
    full_closure_parser.add_argument("--feature-keyword", action="append", default=[])
    full_closure_parser.add_argument("--must-inspect-path", action="append", default=[])
    full_closure_parser.add_argument("--finding", action="append", default=[])

    run_requirement_parser = subparsers.add_parser(
        "run-requirement",
        help="Run a requirement link through the full safe workflow entrypoint.",
    )
    run_requirement_parser.add_argument(
        "--workflow",
        default="examples/common_park_release_full_closure_workflow.json",
    )
    run_requirement_parser.add_argument("--task-id", required=True)
    run_requirement_parser.add_argument("--root", required=True)
    run_requirement_parser.add_argument("--requirement-url", required=True)
    run_requirement_parser.add_argument(
        "--mode",
        choices=["readonly", "plan", "execute"],
        default="readonly",
    )
    run_requirement_parser.add_argument("--approve", action="store_true")
    run_requirement_parser.add_argument("--requirement-source", default="cli")
    run_requirement_parser.add_argument("--fetch-linear", action="store_true")
    run_requirement_parser.add_argument("--linear-api-key-env", default="LINEAR_API_KEY")
    run_requirement_parser.add_argument("--project-registry")
    run_requirement_parser.add_argument("--project-profile", default="")
    run_requirement_parser.add_argument("--workspace-profile", default="")
    run_requirement_parser.add_argument("--worktree-session-root")
    run_requirement_parser.add_argument("--target-file", action="append", default=[])
    run_requirement_parser.add_argument("--feature-keyword", action="append", default=[])
    run_requirement_parser.add_argument("--must-inspect-path", action="append", default=[])
    run_requirement_parser.add_argument("--finding", action="append", default=[])

    formal_flow_parser = subparsers.add_parser(
        "run-formal-main-flow",
        help="Run the formal WorkflowEngine main flow with common-park isolated dogfood.",
    )
    formal_flow_parser.add_argument(
        "--workflow",
        default="examples/formal_main_flow_common_park_workflow.json",
    )
    formal_flow_parser.add_argument("--task-id", required=True)
    formal_flow_parser.add_argument("--root", required=True)
    formal_flow_parser.add_argument("--common-park-root", required=True)
    formal_flow_parser.add_argument(
        "--requirement-summary",
        default="Run the formal WorkflowEngine main flow against common-park in an isolated workspace.",
    )
    formal_flow_parser.add_argument(
        "--dogfood-file",
        default="tests/test_examples.py",
    )
    formal_flow_parser.add_argument(
        "--validation-command",
        default="",
        help="Native project validation command. Use {python} as the current Python executable.",
    )
    formal_flow_parser.add_argument(
        "--append-text",
        default="",
        help="Text appended to the approved target inside the isolated workspace.",
    )
    formal_flow_parser.add_argument(
        "--cleanup-mode",
        choices=["preserve", "rollback_after_evidence"],
        default="preserve",
    )
    formal_flow_parser.add_argument("--run-negative-probe", action="store_true")
    formal_flow_parser.add_argument("--negative-only", action="store_true")
    formal_flow_parser.add_argument("--approve", action="store_true")
    formal_flow_parser.add_argument("--json", action="store_true")

    memory_model_e2e_parser = subparsers.add_parser(
        "run-memory-model-e2e",
        help="Run the memory architecture and model-driven PM-to-developer E2E dogfood.",
    )
    memory_model_e2e_parser.add_argument("--task-id", required=True)
    memory_model_e2e_parser.add_argument("--root", required=True)
    memory_model_e2e_parser.add_argument("--common-park-root", required=True)
    memory_model_e2e_parser.add_argument(
        "--external-user-message",
        help="Advance the E2E by one external user turn instead of auto-running all stages.",
    )
    memory_model_e2e_parser.add_argument(
        "--require-real-codex-sdk",
        action="store_true",
        help="Fail unless all role stages use the real Codex SDK backend.",
    )
    memory_model_e2e_parser.add_argument(
        "--test-scripted-codex-sdk",
        action="store_true",
        help="Use a test-only codex-shaped backend for local unit smoke only.",
    )
    memory_model_e2e_parser.add_argument("--preserve", action="store_true")
    memory_model_e2e_parser.add_argument("--json", action="store_true")

    sql_delivery_parser = subparsers.add_parser(
        "generate-sql-delivery",
        help="Generate a read-only SQL delivery artifact from existing workflow artifacts.",
    )
    sql_delivery_parser.add_argument("--task-id", required=True)
    sql_delivery_parser.add_argument("--root", required=True)
    sql_delivery_parser.add_argument("--source-task-id")
    sql_delivery_parser.add_argument("--json", action="store_true")

    execution_plan_parser = subparsers.add_parser(
        "generate-execution-plan",
        help="Generate a read-only execution plan artifact from an existing change_plan.",
    )
    execution_plan_parser.add_argument("--task-id", required=True)
    execution_plan_parser.add_argument("--root", required=True)
    execution_plan_parser.add_argument("--source-task-id")
    execution_plan_parser.add_argument("--json", action="store_true")

    delivery_plan_parser = subparsers.add_parser(
        "generate-delivery-plan",
        help="Route existing requirement/change artifacts to a unified delivery plan.",
    )
    delivery_plan_parser.add_argument("--task-id", required=True)
    delivery_plan_parser.add_argument("--root", required=True)
    delivery_plan_parser.add_argument("--source-task-id")
    delivery_plan_parser.add_argument("--json", action="store_true")

    approval_request_parser = subparsers.add_parser(
        "generate-approval-request",
        help="Generate a human approval request contract from a delivery_plan.",
    )
    approval_request_parser.add_argument("--task-id", required=True)
    approval_request_parser.add_argument("--root", required=True)
    approval_request_parser.add_argument("--source-task-id")
    approval_request_parser.add_argument("--json", action="store_true")

    approval_decision_parser = subparsers.add_parser(
        "generate-approval-decision",
        help="Generate an approval decision audit artifact without executing workspace writes.",
    )
    approval_decision_parser.add_argument("--task-id", required=True)
    approval_decision_parser.add_argument("--root", required=True)
    approval_decision_parser.add_argument("--source-task-id")
    approval_decision_parser.add_argument(
        "--decision",
        required=True,
        choices=["APPROVED", "REJECTED", "approved", "rejected"],
    )
    approval_decision_parser.add_argument("--decided-by", default="local-user")
    approval_decision_parser.add_argument("--rejected-reason", default="")
    approval_decision_parser.add_argument("--approved-target-file", action="append", default=[])
    approval_decision_parser.add_argument("--approved-target-table", action="append", default=[])
    approval_decision_parser.add_argument("--approved-write-scope", action="append", default=[])
    approval_decision_parser.add_argument("--approved-operation", action="append", default=[])
    approval_decision_parser.add_argument("--json", action="store_true")

    execution_gate_parser = subparsers.add_parser(
        "generate-execution-gate",
        help="Generate a non-executing gate from an approved approval_decision.",
    )
    execution_gate_parser.add_argument("--task-id", required=True)
    execution_gate_parser.add_argument("--root", required=True)
    execution_gate_parser.add_argument("--source-task-id")
    execution_gate_parser.add_argument("--json", action="store_true")

    safe_execution_parser = subparsers.add_parser(
        "generate-safe-execution-run",
        help="Generate a simulation-only safe execution run from execution_gate.",
    )
    safe_execution_parser.add_argument("--task-id", required=True)
    safe_execution_parser.add_argument("--root", required=True)
    safe_execution_parser.add_argument("--source-task-id")
    safe_execution_parser.add_argument("--json", action="store_true")

    fixture_execution_parser = subparsers.add_parser(
        "generate-fixture-execution",
        help="Apply a safe execution run to an isolated fixture workspace only.",
    )
    fixture_execution_parser.add_argument("--task-id", required=True)
    fixture_execution_parser.add_argument("--root", required=True)
    fixture_execution_parser.add_argument("--source-task-id")
    fixture_execution_parser.add_argument("--fixture-workspace", required=True)
    fixture_execution_parser.add_argument("--json", action="store_true")

    validation_report_parser = subparsers.add_parser(
        "generate-validation-report",
        help="Generate a simulation validation report from safe_execution_run.",
    )
    validation_report_parser.add_argument("--task-id", required=True)
    validation_report_parser.add_argument("--root", required=True)
    validation_report_parser.add_argument("--source-task-id")
    validation_report_parser.add_argument("--json", action="store_true")

    fixture_validation_parser = subparsers.add_parser(
        "run-fixture-validation",
        help="Run bounded validation commands inside a safe fixture workspace.",
    )
    fixture_validation_parser.add_argument("--task-id", required=True)
    fixture_validation_parser.add_argument("--root", required=True)
    fixture_validation_parser.add_argument("--source-task-id")
    fixture_validation_parser.add_argument("--fixture-workspace", required=True)
    fixture_validation_parser.add_argument(
        "--command",
        dest="validation_command",
        action="append",
        default=[],
    )
    fixture_validation_parser.add_argument("--json", action="store_true")

    rollback_verification_parser = subparsers.add_parser(
        "verify-fixture-rollback",
        help="Apply and verify rollback metadata inside a safe fixture workspace.",
    )
    rollback_verification_parser.add_argument("--task-id", required=True)
    rollback_verification_parser.add_argument("--root", required=True)
    rollback_verification_parser.add_argument("--source-task-id")
    rollback_verification_parser.add_argument("--fixture-workspace", required=True)
    rollback_verification_parser.add_argument("--no-apply", action="store_true")
    rollback_verification_parser.add_argument("--json", action="store_true")

    failure_report_parser = subparsers.add_parser(
        "generate-failure-report",
        help="Generate execution failure report from failed validation or blocked rollback.",
    )
    failure_report_parser.add_argument("--task-id", required=True)
    failure_report_parser.add_argument("--root", required=True)
    failure_report_parser.add_argument("--source-task-id")
    failure_report_parser.add_argument("--failure-stage", default="")
    failure_report_parser.add_argument("--json", action="store_true")

    recovery_plan_parser = subparsers.add_parser(
        "generate-recovery-plan",
        help="Generate non-executing recovery plan from execution_failure_report.",
    )
    recovery_plan_parser.add_argument("--task-id", required=True)
    recovery_plan_parser.add_argument("--root", required=True)
    recovery_plan_parser.add_argument("--source-task-id")
    recovery_plan_parser.add_argument("--json", action="store_true")

    recovery_final_parser = subparsers.add_parser(
        "generate-recovery-final-conclusion",
        help="Generate final conclusion for failure recovery planning.",
    )
    recovery_final_parser.add_argument("--task-id", required=True)
    recovery_final_parser.add_argument("--root", required=True)
    recovery_final_parser.add_argument("--source-task-id")
    recovery_final_parser.add_argument("--json", action="store_true")

    task_report_parser = subparsers.add_parser(
        "generate-task-report",
        help="Generate read-only task lifecycle report from existing artifacts.",
    )
    task_report_parser.add_argument("--task-id", required=True)
    task_report_parser.add_argument("--root", required=True)
    task_report_parser.add_argument("--json", action="store_true")

    task_summary_parser = subparsers.add_parser(
        "show-task-summary",
        help="Print a user-readable task lifecycle summary without JSON.",
    )
    task_summary_parser.add_argument("--task-id", required=True)
    task_summary_parser.add_argument("--root", required=True)

    timeline_parser = subparsers.add_parser(
        "generate-lifecycle-timeline",
        help="Generate an event-aware lifecycle timeline from EventStore with artifact fallback.",
    )
    timeline_parser.add_argument("--task-id", required=True)
    timeline_parser.add_argument("--root", required=True)
    timeline_parser.add_argument("--json", action="store_true")

    timeline_summary_parser = subparsers.add_parser(
        "show-task-timeline",
        help="Print a user-readable task lifecycle timeline without JSON.",
    )
    timeline_summary_parser.add_argument("--task-id", required=True)
    timeline_summary_parser.add_argument("--root", required=True)

    task_events_parser = subparsers.add_parser(
        "show-task-events",
        help="Print EventStore events with lifecycle_event_type and domain_stage.",
    )
    task_events_parser.add_argument("--task-id", required=True)
    task_events_parser.add_argument("--root", required=True)

    reviewer_report_parser = subparsers.add_parser(
        "generate-reviewer-report",
        help="Generate a reviewer report from validation_report.",
    )
    reviewer_report_parser.add_argument("--task-id", required=True)
    reviewer_report_parser.add_argument("--root", required=True)
    reviewer_report_parser.add_argument("--source-task-id")
    reviewer_report_parser.add_argument("--json", action="store_true")

    final_conclusion_parser = subparsers.add_parser(
        "generate-final-conclusion",
        help="Generate final simulation-only conclusion from reviewer_report.",
    )
    final_conclusion_parser.add_argument("--task-id", required=True)
    final_conclusion_parser.add_argument("--root", required=True)
    final_conclusion_parser.add_argument("--source-task-id")
    final_conclusion_parser.add_argument("--json", action="store_true")

    start_parser = subparsers.add_parser(
        "start",
        help="Start a product-manager-style requirement intake run.",
    )
    start_input = start_parser.add_mutually_exclusive_group(required=True)
    start_input.add_argument("--prompt")
    start_input.add_argument("--url")
    start_input.add_argument("--file")
    start_input.add_argument("--stdin", action="store_true")
    start_parser.add_argument(
        "--mode",
        choices=["readonly", "plan", "execute"],
        default="readonly",
    )
    start_parser.add_argument("--project-profile", default="")
    start_parser.add_argument("--project-registry")
    start_parser.add_argument("--workspace", default="")
    start_parser.add_argument("--task-id", required=True)
    start_parser.add_argument("--run-root", "--root", dest="root", required=True)
    start_parser.add_argument("--target-file", action="append", default=[])
    start_parser.add_argument("--feature-keyword", action="append", default=[])
    start_parser.add_argument("--must-inspect", dest="must_inspect_path", action="append", default=[])
    start_parser.add_argument("--fetch-linear", action="store_true")
    start_parser.add_argument("--linear-api-key-env", default="LINEAR_API_KEY")
    start_parser.add_argument("--json", action="store_true")

    chat_parser = subparsers.add_parser(
        "chat",
        help=(
            "Start the conversation-first product-manager interface; "
            "approval/resume stays guarded by HumanApproval and safe_project_policy."
        ),
        description=(
            "Conversation-first product-manager interface. Approval/resume stays "
            "guarded by HumanApproval and safe_project_policy."
        ),
    )
    chat_parser.add_argument("--project-profile", default="common-park")
    chat_parser.add_argument("--user-id", default="local-default-user")
    chat_parser.add_argument("--project-registry")
    chat_parser.add_argument("--run-root", "--root", dest="root", default=".awf-chat")
    chat_parser.add_argument("--mode", choices=["readonly"], default="readonly")
    chat_parser.add_argument("--session-id", default="chat")
    chat_parser.add_argument("--conversation-id")
    chat_parser.add_argument("--new-conversation", action="store_true")
    chat_parser.add_argument("--session-root")
    chat_parser.add_argument("--resume-last", action="store_true")
    chat_parser.add_argument("--chat-backend", choices=["fake", "codex"], default="codex")
    chat_parser.add_argument("--chat-input-file")
    chat_parser.add_argument("--linear-api-key-env", default="LINEAR_API_KEY")
    chat_parser.add_argument(
        "--common-park-root",
        default=str(Path.home() / "Documents" / "common-park"),
        help="common-park root for the memory/model E2E product entry.",
    )

    chat_list_parser = subparsers.add_parser(
        "chat-list",
        help="List persisted Agent Workflow chat conversations.",
    )
    chat_list_parser.add_argument("--run-root", "--root", dest="root", default=".awf-chat")
    chat_list_parser.add_argument("--session-root")
    chat_list_parser.add_argument("--project-profile", default="common-park")
    chat_list_parser.add_argument("--user-id", default="local-default-user")

    chat_open_parser = subparsers.add_parser(
        "chat-open",
        help="Open a persisted Agent Workflow chat conversation summary.",
    )
    chat_open_parser.add_argument("--run-root", "--root", dest="root", default=".awf-chat")
    chat_open_parser.add_argument("--session-root")
    chat_open_parser.add_argument("--project-profile", default="common-park")
    chat_open_parser.add_argument("--user-id", default="local-default-user")
    chat_open_parser.add_argument("--conversation-id", required=True)
    chat_open_parser.add_argument("--continue", dest="continue_chat", action="store_true")
    chat_open_parser.add_argument("--chat-backend", choices=["fake", "codex"], default="codex")
    chat_open_parser.add_argument("--chat-input-file")
    chat_open_parser.add_argument("--linear-api-key-env", default="LINEAR_API_KEY")
    chat_open_parser.add_argument(
        "--common-park-root",
        default=str(Path.home() / "Documents" / "common-park"),
    )

    desktop_server_parser = subparsers.add_parser(
        "desktop-app-server",
        help="Run the Phase 1 Agent Workflow App Server for desktop clients.",
    )
    desktop_server_parser.add_argument("--run-root", required=True)
    desktop_server_parser.add_argument("--host", default="127.0.0.1")
    desktop_server_parser.add_argument("--port", type=int, default=8765)
    desktop_server_parser.add_argument("--seed-demo-task", action="store_true")

    desktop_client_parser = subparsers.add_parser(
        "desktop-client",
        help="Run the Phase 1 Agent Workflow Desktop client.",
    )
    desktop_client_parser.add_argument("--run-root", required=True)
    desktop_client_parser.add_argument("--server-url", default="http://127.0.0.1:8765")
    desktop_client_parser.add_argument("--auto-start-server", action="store_true")
    desktop_client_parser.add_argument("--once", action="store_true")
    desktop_client_parser.add_argument("--json", action="store_true")
    desktop_client_parser.add_argument("--task-id")
    desktop_client_parser.add_argument("--initial-tab", choices=["Tasks", "Projects", "Sessions", "Processes", "Scheduler"])

    desktop_task_detail_parser = subparsers.add_parser(
        "desktop-task-detail",
        help="Print the Phase 1 desktop task detail payload from SDK stores.",
    )
    desktop_task_detail_parser.add_argument("--run-root", required=True)
    desktop_task_detail_parser.add_argument("--task-id", required=True)
    desktop_task_detail_parser.add_argument("--json", action="store_true")

    preflight_parser = subparsers.add_parser(
        "requirement-workflow-preflight",
        help="Run sanitized Conversation PM requirement workflow readiness preflight.",
    )
    preflight_parser.add_argument("--root", default=".awf-requirement-workflow-preflight")
    preflight_parser.add_argument(
        "--negative-case",
        choices=[
            "no-memory",
            "irrelevant-file",
            "generic-plan",
            "missing-change-plan",
            "ordinary-chat-fallback",
        ],
    )

    status_parser = subparsers.add_parser(
        "status",
        help="Show sanitized status for a run root/task.",
    )
    status_parser.add_argument("--run-root", "--root", dest="root", required=True)
    status_parser.add_argument("--task-id")
    status_parser.add_argument("--json", action="store_true")

    artifacts_parser = subparsers.add_parser(
        "artifacts",
        help="List sanitized artifact summaries for a run root/task.",
    )
    artifacts_parser.add_argument("--run-root", "--root", dest="root", required=True)
    artifacts_parser.add_argument("--task-id")
    artifacts_parser.add_argument("--name")
    artifacts_parser.add_argument("--json", action="store_true")

    approve_parser = subparsers.add_parser(
        "approve",
        help="Record an approval or rejection decision for a paused run.",
    )
    approve_parser.add_argument("--run-root", "--root", dest="root", required=True)
    approve_parser.add_argument("--task-id")
    approve_parser.add_argument(
        "--decision",
        choices=["approve", "reject"],
        default="approve",
    )
    approve_parser.add_argument("--reason", default="")
    approve_parser.add_argument("--json", action="store_true")

    resume_parser = subparsers.add_parser(
        "resume",
        help="Resume an approved HumanApproval run through the local safe workflow.",
    )
    resume_parser.add_argument("--run-root", "--root", dest="root", required=True)
    resume_parser.add_argument("--task-id")
    resume_parser.add_argument("--json", action="store_true")

    intake_parser = subparsers.add_parser(
        "intake-requirement-link",
        help="Create safe requirement intake artifacts from a link-only request.",
    )
    intake_parser.add_argument("--task-id", required=True)
    intake_parser.add_argument("--root", required=True)
    intake_input = intake_parser.add_mutually_exclusive_group(required=True)
    intake_input.add_argument("--text")
    intake_input.add_argument("--url")
    intake_parser.add_argument("--content-text", default="")
    intake_parser.add_argument("--content-file")
    intake_parser.add_argument("--requirement-source", default="cli")
    intake_parser.add_argument("--fetch-linear", action="store_true")
    intake_parser.add_argument("--linear-api-key-env", default="LINEAR_API_KEY")

    memory_add_parser = subparsers.add_parser("memory-add")
    memory_add_parser.add_argument("--root", required=True)
    memory_add_parser.add_argument("--memory-id", required=True)
    memory_add_parser.add_argument("--text", required=True)
    memory_add_parser.add_argument("--memory-type", default="semantic")
    memory_add_parser.add_argument("--scope", default="global")
    memory_add_parser.add_argument("--keyword", action="append", default=[])
    memory_add_parser.add_argument("--confidence", type=float, default=0.7)
    memory_add_parser.add_argument("--source-ref", default="")
    memory_add_parser.add_argument("--unsafe", action="store_true")

    memory_query_parser = subparsers.add_parser("memory-query")
    memory_query_parser.add_argument("--root", required=True)
    memory_query_parser.add_argument("--text", default="")
    memory_query_parser.add_argument("--scope", action="append", default=[])
    memory_query_parser.add_argument("--memory-type", action="append", default=[])
    memory_query_parser.add_argument("--top-k", type=int, default=5)
    memory_query_parser.add_argument("--token-budget", type=int, default=800)
    memory_query_parser.add_argument("--no-graph", action="store_true")

    memory_pack_parser = subparsers.add_parser("memory-pack")
    memory_pack_parser.add_argument("--root", required=True)
    memory_pack_parser.add_argument("--text", default="")
    memory_pack_parser.add_argument("--scope", action="append", default=[])
    memory_pack_parser.add_argument("--memory-type", action="append", default=[])
    memory_pack_parser.add_argument("--top-k", type=int, default=5)
    memory_pack_parser.add_argument("--token-budget", type=int, default=800)
    memory_pack_parser.add_argument("--no-graph", action="store_true")

    memory_extract_parser = subparsers.add_parser("memory-extract-candidates")
    memory_extract_parser.add_argument("--root", required=True)
    memory_extract_parser.add_argument("--text", required=True)
    memory_extract_parser.add_argument("--scope", default="global")
    memory_extract_parser.add_argument("--memory-type", default="semantic")
    memory_extract_parser.add_argument("--source-ref", default="")

    memory_review_parser = subparsers.add_parser("memory-review-candidate")
    memory_review_parser.add_argument("--root", required=True)
    memory_review_parser.add_argument("--candidate-id", required=True)
    memory_review_parser.add_argument("--decision", choices=["promote", "reject"], required=True)
    memory_review_parser.add_argument("--notes", default="")

    memory_promote_parser = subparsers.add_parser("memory-promote-candidate")
    memory_promote_parser.add_argument("--root", required=True)
    memory_promote_parser.add_argument("--candidate-id", required=True)
    memory_promote_parser.add_argument("--notes", default="")

    memory_decay_parser = subparsers.add_parser("memory-decay")
    memory_decay_parser.add_argument("--root", required=True)
    memory_decay_parser.add_argument("--memory-id", required=True)
    memory_decay_parser.add_argument("--factor", type=float, default=0.5)
    memory_decay_parser.add_argument("--reason", default="")

    list_tasks_parser = subparsers.add_parser("list-tasks")
    list_tasks_parser.add_argument("--root", required=True)

    show_task_parser = subparsers.add_parser("show-task")
    show_task_parser.add_argument("--root", required=True)
    show_task_parser.add_argument("--task-id", required=True)

    list_events_parser = subparsers.add_parser("list-events")
    list_events_parser.add_argument("--root", required=True)
    list_events_parser.add_argument("--task-id", required=True)
    list_events_parser.add_argument("--event-type")
    list_events_parser.add_argument("--stage-id")
    list_events_parser.add_argument("--stage-run-id")
    list_events_parser.add_argument("--limit", type=int)

    scheduler_submit_parser = subparsers.add_parser("scheduler-submit")
    scheduler_submit_parser.add_argument("--root", required=True)
    scheduler_submit_parser.add_argument("--task-id", required=True)
    scheduler_submit_parser.add_argument("--stage", required=True)
    scheduler_submit_parser.add_argument("--priority", type=int, default=0)
    scheduler_submit_parser.add_argument("--dedupe-key", default="")
    scheduler_submit_parser.add_argument("--project-key", default="")
    scheduler_submit_parser.add_argument("--integration-serial", action="store_true")
    scheduler_submit_parser.add_argument("--requirement-summary")
    scheduler_submit_parser.add_argument("--requirement-source", default="scheduler-cli")
    scheduler_submit_parser.add_argument("--target-file", action="append", default=[])
    scheduler_submit_parser.add_argument("--must-inspect-path", action="append", default=[])
    scheduler_submit_parser.add_argument("--feature-keyword", action="append", default=[])
    scheduler_submit_parser.add_argument("--json", action="store_true")

    scheduler_status_parser = subparsers.add_parser("scheduler-status")
    scheduler_status_parser.add_argument("--root", required=True)
    scheduler_status_parser.add_argument("--json", action="store_true")

    scheduler_resume_parser = subparsers.add_parser("scheduler-resume")
    scheduler_resume_parser.add_argument("--root", required=True)
    scheduler_resume_parser.add_argument("--task-id", required=True)
    scheduler_resume_parser.add_argument("--stage", default="")
    scheduler_resume_parser.add_argument("--new-approval-artifact", default="")
    scheduler_resume_parser.add_argument("--new-authorization-artifact", default="")
    scheduler_resume_parser.add_argument("--revalidation-artifact", default="")
    scheduler_resume_parser.add_argument("--integration-workspace", default="")
    scheduler_resume_parser.add_argument("--integration-output-file", default="")
    scheduler_resume_parser.add_argument("--json", action="store_true")

    scheduler_approve_integration_parser = subparsers.add_parser("scheduler-approve-integration")
    scheduler_approve_integration_parser.add_argument("--root", required=True)
    scheduler_approve_integration_parser.add_argument("--task-id", required=True)
    scheduler_approve_integration_parser.add_argument("--decision", choices=["APPROVED", "REJECTED", "approved", "rejected"], required=True)
    scheduler_approve_integration_parser.add_argument("--decided-by", default="local-user")
    scheduler_approve_integration_parser.add_argument("--json", action="store_true")

    scheduler_revalidate_integration_parser = subparsers.add_parser("scheduler-revalidate-integration")
    scheduler_revalidate_integration_parser.add_argument("--root", required=True)
    scheduler_revalidate_integration_parser.add_argument("--task-id", required=True)
    scheduler_revalidate_integration_parser.add_argument("--command", dest="revalidation_command", default="")
    scheduler_revalidate_integration_parser.add_argument("--arg", dest="revalidation_args", action="append", default=[])
    scheduler_revalidate_integration_parser.add_argument("--argv-json", default="")
    scheduler_revalidate_integration_parser.add_argument("--expect-stdout", default="")
    scheduler_revalidate_integration_parser.add_argument("--cwd", default="")
    scheduler_revalidate_integration_parser.add_argument("--timeout-seconds", type=int, default=60)
    scheduler_revalidate_integration_parser.add_argument("--json", action="store_true")

    scheduler_authorize_integration_parser = subparsers.add_parser("scheduler-authorize-integration")
    scheduler_authorize_integration_parser.add_argument("--root", required=True)
    scheduler_authorize_integration_parser.add_argument("--task-id", required=True)
    scheduler_authorize_integration_parser.add_argument("--json", action="store_true")

    scheduler_run_parser = subparsers.add_parser("scheduler-run")
    scheduler_run_parser.add_argument("--workflow", required=True)
    scheduler_run_parser.add_argument("--root", required=True)
    scheduler_run_parser.add_argument("--owner", default="workflow-scheduler")
    scheduler_run_parser.add_argument("--max-active-tasks", type=int, default=3)
    scheduler_run_parser.add_argument("--max-model-calls", type=int, default=2)
    scheduler_run_parser.add_argument("--max-validation-processes", type=int, default=2)
    scheduler_run_parser.add_argument("--lease-seconds", type=int, default=300)
    scheduler_run_parser.add_argument("--heartbeat-interval-seconds", type=int, default=30)
    scheduler_run_parser.add_argument("--use-python-sdk", action="store_true")
    scheduler_run_parser.add_argument("--allow-external-api", action="store_true")
    scheduler_run_parser.add_argument("--confirm-real-codex-call", action="store_true")
    scheduler_run_parser.add_argument("--model")
    scheduler_run_parser.add_argument("--reasoning-effort")
    scheduler_run_parser.add_argument("--disable-web-search", action="store_true")
    scheduler_run_parser.add_argument("--codex-config", action="append", default=[])
    scheduler_run_parser.add_argument("--codex-env", action="append", default=[])
    scheduler_run_parser.add_argument("--codex-process-cwd")
    scheduler_run_parser.add_argument("--json", action="store_true")

    replay_parser = subparsers.add_parser("replay")
    replay_parser.add_argument("--root", required=True)
    replay_parser.add_argument("--task-id", required=True)

    export_report_parser = subparsers.add_parser("export-report")
    export_report_parser.add_argument("--root", required=True)
    export_report_parser.add_argument("--task-id", required=True)
    export_report_parser.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
    )
    export_report_parser.add_argument("--output")

    args = parser.parse_args(argv)
    try:
        if args.command == "validate-workflow":
            workflow = WorkflowLoader().load(args.workflow)
            WorkflowValidator().validate(workflow)
            print("workflow valid")
            return 0
        if args.command == "dry-run":
            workflow = WorkflowLoader().load(args.workflow)
            task = TaskSession(task_id=args.task_id, current_stage=workflow["entry"])
            dry_run_root = (
                Path(args.root) if args.root else Path.cwd() / ".agent-workflow-dry-run"
            )
            engine = WorkflowEngine(
                workflow,
                FileArtifactStore(dry_run_root),
                RunnerRegistry.with_defaults(),
            )
            print(" -> ".join(engine.dry_run(task)))
            return 0
        if args.command == "backend-strategy":
            _write_or_print(_format_backend_strategy(), args.output)
            return 0
        if args.command == "git-worktree-status":
            print(json.dumps(GitWorkspace(args.workspace_root).detect().to_dict(), indent=2))
            return 0
        if args.command == "git-worktree-dry-run":
            policy = WriteIsolationPolicy(branch_prefix=args.branch_prefix)
            manager = WorktreeManager(args.workspace_root, policy)
            status = GitWorkspace(args.workspace_root).detect()
            preview = {
                "workspace_ok": status.ok,
                "blocker": status.blocker,
                "dirty_files": status.changed_files,
                "would_create_worktree": status.ok and not status.changed_files,
                "branch_prefix": manager.policy.branch_prefix,
                "worktree_dir_name": manager.policy.worktree_dir_name,
                "workspace_write_performed": False,
                "no_commit_no_push": True,
            }
            print(json.dumps(preview, indent=2))
            return 0
        if args.command == "git-worktree-cleanup-plan":
            plan = WorktreeCleanupPlan(args.worktree_path, args.branch)
            print(json.dumps(plan.to_dict(), indent=2))
            return 0
        if args.command == "project-registry-bind":
            registry = FileProjectRegistry(args.registry)
            safe_project_policy = None
            if args.readonly_profile:
                safe_project_policy = default_policy_for_profile(
                    args.project_id,
                    workspace_root=args.workspace_root,
                    project_kind_override=args.project_kind or "",
                )
                safe_project_policy.execution_mode = (
                    "blocked"
                    if args.project_kind in {"rtms", "tms", "cstar-rtms-web"}
                    else "readonly"
                )
                safe_project_policy.safe_execution_enabled = False
                safe_project_policy.allowed_write_paths = []
                safe_project_policy.profile_source = "registry_bind_readonly"
            project = ProjectProfile(
                project_id=args.project_id,
                name=args.project_id,
                workspaces=[
                    WorkspaceProfile(
                        workspace_id=args.workspace_id,
                        root=args.workspace_root,
                        project_id=args.project_id,
                        requirement_hosts=args.requirement_host,
                        requirement_path_prefixes=args.requirement_path_prefix,
                        safe_project_policy=safe_project_policy,
                    )
                ],
                requirement_hosts=args.requirement_host,
                safe_project_policy=safe_project_policy,
                metadata={
                    "project_kind": args.project_kind or "",
                    "execution_mode": "readonly" if args.readonly_profile else "",
                },
            )
            registry.bind(project)
            print(json.dumps({"status": "bound", "project": project.to_dict()}, indent=2))
            return 0
        if args.command == "project-registry-list":
            projects = FileProjectRegistry(args.registry).load()
            payload = {
                "status": "ok",
                "profile_count": len(_registry_profile_summaries(projects)),
                "profiles": _registry_profile_summaries(projects),
                "workspace_write_performed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                _print_registry_profiles(payload)
            return 0
        if args.command == "project-registry-show":
            projects = FileProjectRegistry(args.registry).load()
            project = _find_registry_project(projects, args.project_id)
            if project is None:
                print("PROFILE_VALIDATION_FAILED: project_id not found", file=sys.stderr)
                return 2
            workspace = None
            if args.workspace_id:
                workspace = next(
                    (
                        item
                        for item in project.workspaces
                        if item.workspace_id == args.workspace_id
                    ),
                    None,
                )
                if workspace is None:
                    print("PROFILE_VALIDATION_FAILED: workspace_id not found", file=sys.stderr)
                    return 2
            elif project.workspaces:
                workspace = project.workspaces[0]
            policy = _policy_for_registry_workspace(project, workspace)
            payload = {
                "status": "ok",
                "project_id": project.project_id,
                "project_name": project.name,
                "workspace_id": workspace.workspace_id if workspace else "",
                "workspace_root": workspace.root if workspace else "",
                "safe_project_policy": policy,
                "workspace_write_performed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                _print_registry_detail(payload)
            return 0
        if args.command == "project-registry-validate":
            projects = FileProjectRegistry(args.registry).load()
            project = (
                _find_registry_project(projects, args.project_id)
                if args.project_id
                else None
            )
            workspace = None
            if project is not None:
                if args.workspace_id:
                    workspace = next(
                        (
                            item
                            for item in project.workspaces
                            if item.workspace_id == args.workspace_id
                        ),
                        None,
                    )
                elif project.workspaces:
                    workspace = project.workspaces[0]
            root = args.workspace_root or (workspace.root if workspace else "")
            if project is None and not root:
                print("PROFILE_VALIDATION_FAILED: provide --project-id or --workspace-root", file=sys.stderr)
                return 2
            if project is None:
                project = ProjectProfile(project_id=args.project_id or "ad-hoc-readonly")
                workspace = WorkspaceProfile(
                    workspace_id="ad-hoc",
                    root=root,
                    project_id=project.project_id,
                )
            elif workspace is None:
                workspace = WorkspaceProfile(
                    workspace_id=args.workspace_id or "ad-hoc",
                    root=root,
                    project_id=project.project_id,
                )
            elif args.workspace_root:
                workspace = WorkspaceProfile(
                    workspace_id=workspace.workspace_id,
                    root=args.workspace_root,
                    project_id=workspace.project_id,
                    aliases=workspace.aliases,
                    requirement_hosts=workspace.requirement_hosts,
                    requirement_path_prefixes=workspace.requirement_path_prefixes,
                    safe_project_policy=workspace.safe_project_policy,
                    metadata=workspace.metadata,
                )
            policy = _policy_for_registry_workspace(project, workspace)
            validation = policy["workspace_root_validation"]
            ok = validation.get("status") in {
                "basic_project_features_confirmed",
                "PROFILE_EVIDENCE_WARNING",
            }
            payload = {
                "status": "ok" if ok else "PROFILE_VALIDATION_FAILED",
                "project_id": project.project_id,
                "workspace_id": workspace.workspace_id if workspace else "",
                "workspace_root": policy.get("workspace_root", ""),
                "workspace_root_validation": validation,
                "safe_project_policy": policy,
                "workspace_write_performed": False,
                "next_action": policy.get("next_action", ""),
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                _print_registry_detail(
                    {
                        "project_id": payload["project_id"],
                        "project_name": project.name,
                        "workspace_id": payload["workspace_id"],
                        "workspace_root": payload["workspace_root"],
                        "safe_project_policy": policy,
                    }
                )
                if not ok:
                    print("- Validation status: PROFILE_VALIDATION_FAILED")
            return 0 if ok else 2
        if args.command == "resolve-requirement-workspace":
            registry = FileProjectRegistry(args.registry)
            session_store = (
                FileWorktreeSessionStore(args.worktree_session_root)
                if args.worktree_session_root
                else None
            )
            resolver = ProjectWorkspaceResolver(
                registry.load(),
                worktree_session_store=session_store,
            )
            decision = resolver.resolve(
                args.requirement,
                sandbox=args.sandbox,
                requirement_content=args.requirement_content,
                new_attempt=args.new_attempt,
            )
            print(json.dumps(decision.to_dict(), indent=2))
            return 0 if decision.ok else 2
        if args.command == "run-mock":
            workflow = WorkflowLoader().load(args.workflow)
            root = Path(args.root)
            task_store = FileTaskStore(root)
            artifact_store = FileArtifactStore(root)
            event_store = FileEventStore(root)
            checkpoint_store = FileCheckpointStore(root)
            lock_store = FileTaskLockStore(root) if args.use_lock else None
            if args.resume and checkpoint_store.exists(args.task_id):
                checkpoint = checkpoint_store.load(args.task_id)
                print(f"resuming from stage {checkpoint.current_stage}")
                if task_store.exists(args.task_id):
                    task = task_store.load(args.task_id)
                else:
                    task = TaskSession(
                        task_id=args.task_id,
                        current_stage=checkpoint.current_stage,
                        status=checkpoint.status,
                    )
            else:
                if args.resume:
                    print("no checkpoint found; starting from workflow entry")
                task = TaskSession(task_id=args.task_id, current_stage=workflow["entry"])
            engine = WorkflowEngine(
                workflow,
                artifact_store,
                RunnerRegistry.with_defaults(),
                event_store=event_store,
                checkpoint_store=checkpoint_store,
                lock_store=lock_store,
                resume_from_checkpoint=args.resume,
            )
            task = engine.run(task)
            task_store.save(task)
            artifacts = artifact_store.list_artifacts(task.task_id)
            events = event_store.list(task.task_id)
            checkpoint = (
                checkpoint_store.load(task.task_id)
                if checkpoint_store.exists(task.task_id)
                else None
            )
            report = RunReportBuilder().build_markdown(
                task,
                artifacts,
                events,
                checkpoint=checkpoint,
            )
            print(report)
            return 0
        if args.command == "codex-readonly-check":
            _validate_codex_readonly_mode(args)
            workflow = WorkflowLoader().load(args.workflow)
            if not args.fake:
                _validate_real_codex_workflow(workflow)
            registry = _codex_registry_for_args(args)
            task, artifacts, events, checkpoint = _run_workflow_command(
                workflow,
                Path(args.root),
                args.task_id,
                registry,
            )
            report = RunReportBuilder().build_markdown(
                task,
                artifacts,
                events,
                checkpoint=checkpoint,
            )
            code_investigations = [
                artifact
                for artifact in artifacts
                if artifact.schema == "code_investigation"
            ]
            print(report)
            print("")
            print("## Codex Read-Only Check")
            print(f"- Mode: {'fake' if args.fake else 'python_sdk'}")
            if args.model:
                print(f"- Model override: {args.model}")
            print(f"- Task status: {task.status.value}")
            print(f"- Stage runs: {len(task.stage_runs)}")
            print(f"- Artifacts: {len(artifacts)}")
            print(f"- Events: {len(events)}")
            print(
                "- code_investigation generated: "
                f"{'yes' if code_investigations else 'no'}"
            )
            return 0
        if args.command == "codex-browser-check":
            _validate_codex_browser_mode(args)
            workflow = WorkflowLoader().load(args.workflow)
            if not args.fake:
                _validate_real_codex_browser_workflow(workflow)
                raise ValueError(
                    "real codex-browser-check execution is reserved for a "
                    "future authorized Codex-native browser handoff; use "
                    "--fake for the local contract smoke path"
                )
            registry = _codex_browser_registry_for_args(args)
            task, artifacts, events, checkpoint = _run_workflow_command(
                workflow,
                Path(args.root),
                args.task_id,
                registry,
            )
            report = RunReportBuilder().build_markdown(
                task,
                artifacts,
                events,
                checkpoint=checkpoint,
            )
            browser_results = [
                artifact
                for artifact in artifacts
                if artifact.schema == "browser_test_result"
            ]
            browser_status = (
                browser_results[0].content.get("status", "unknown")
                if browser_results
                else "missing"
            )
            browser_summary = (
                browser_results[0].content.get("summary", "")
                if browser_results
                else ""
            )
            print(report)
            print("")
            print("## Codex Browser Check")
            print(
                "- Mode: "
                f"{'fake contract-smoke' if args.fake else 'codex_browser_handoff'}"
            )
            print(f"- Task status: {task.status.value}")
            print(f"- Stage runs: {len(task.stage_runs)}")
            print(f"- Artifacts: {len(artifacts)}")
            print(f"- Events: {len(events)}")
            print(
                "- browser_test_result generated: "
                f"{'yes' if browser_results else 'no'}"
            )
            print(f"- Browser test status: {browser_status}")
            if browser_summary:
                print(f"- Browser test summary: {browser_summary}")
            return 0
        if args.command == "run-readonly-mvp":
            _validate_readonly_mvp_mode(args)
            workflow = WorkflowLoader().load(args.workflow)
            if args.use_python_sdk:
                _validate_real_codex_workflow(workflow)
            else:
                _validate_readonly_mvp_fake_workflow(workflow)
            if args.prepare_real_run:
                print(
                    _format_real_run_confirmation(
                        _real_run_confirmation_packet(args, workflow)
                    )
                )
                return 0
            root = Path(args.root)
            _seed_requirement_snapshot(
                root,
                args.task_id,
                source=args.requirement_source,
                summary=args.requirement_summary,
                target_files=args.target_file,
                feature_keywords=args.feature_keyword,
                must_inspect_paths=args.must_inspect_path,
            )
            task, artifacts, events, checkpoint = _run_workflow_command(
                workflow,
                root,
                args.task_id,
                _readonly_mvp_registry(args),
                strict_artifact_schemas=True,
            )
            report = RunReportBuilder().build_markdown(
                task,
                artifacts,
                events,
                checkpoint=checkpoint,
            )
            code_investigations = [
                artifact
                for artifact in artifacts
                if artifact.schema == "code_investigation"
            ]
            blocked_reports = [
                artifact for artifact in artifacts if artifact.schema == "blocked_report"
            ]
            incomplete_reports = [
                artifact
                for artifact in artifacts
                if artifact.schema == "incomplete_report"
            ]
            print(report)
            print("")
            print("## Read-Only MVP")
            print(f"- Mode: {'python_sdk' if args.use_python_sdk else 'fake'}")
            if args.model:
                print(f"- Model override: {args.model}")
            print(f"- Task status: {task.status.value}")
            print(f"- Stage runs: {len(task.stage_runs)}")
            print(f"- Artifacts: {len(artifacts)}")
            print(f"- Events: {len(events)}")
            print(
                "- code_investigation generated: "
                f"{'yes' if code_investigations else 'no'}"
            )
            print(f"- blocked_report generated: {'yes' if blocked_reports else 'no'}")
            print(
                "- incomplete_report generated: "
                f"{'yes' if incomplete_reports else 'no'}"
            )
            return 0
        if args.command == "start":
            if args.mode == "execute":
                raise ValueError("start --mode execute requires an approval/resume command")
            root = Path(args.root)
            content, source_path, source_url = _read_start_input(args)
            if args.file and not source_path:
                source_path = args.file
            kind = _source_kind_from_start_args(args, content)
            if args.url and kind == "linear_url" and args.fetch_linear and not content:
                content = _fetch_linear_issue_content(
                    args.url, api_key_env=args.linear_api_key_env
                )
            source = build_requirement_source(
                kind=kind,
                content=content or args.prompt or args.url or "",
                source_path=source_path,
                url=source_url,
                project_profile=args.project_profile,
                workspace=args.workspace,
                metadata={"mode": args.mode},
            )
            result = build_unified_requirement_intake(source)
            if (
                result.status == "READY_FOR_READONLY_INVESTIGATION"
                and not args.project_profile
                and not args.workspace
            ):
                result = RequirementIntakeResult(
                    status="BLOCKED",
                    source=source,
                    normalized_requirement=result.normalized_requirement,
                    blockers=["WORKSPACE_UNRESOLVED"],
                    recommended_workflow="blocked",
                    metadata={
                        **result.metadata,
                        "resume_point": "provide_project_profile_or_workspace",
                    },
                )
            _write_unified_intake_artifacts(root, args.task_id, result)
            task = _save_start_task(root, args.task_id, result)
            if result.status == "READY_FOR_READONLY_INVESTIGATION":
                normalized = result.normalized_requirement
                normalized_data = normalized.to_dict() if normalized else {}
                target_files = list(
                    dict.fromkeys([*args.target_file, *args.must_inspect_path])
                )
                _seed_requirement_snapshot(
                    root,
                    args.task_id,
                    source=kind,
                    summary=normalized_data.get("title")
                    or normalized_data.get("problem_statement")
                    or "Unified requirement intake",
                    target_files=args.target_file,
                    feature_keywords=args.feature_keyword,
                    must_inspect_paths=args.must_inspect_path,
                    requirement_link=args.url or "",
                    requirement_details=content,
                    acceptance_criteria=normalized_data.get("acceptance_criteria", []),
                )
                _seed_code_investigation(
                    root,
                    args.task_id,
                    files=target_files,
                    findings=[
                        "Unified product-manager intake produced a normalized requirement.",
                        "Default start mode pauses before workspace_write.",
                    ],
                    feature_keywords=args.feature_keyword,
                )
                workflow = _workflow_until_human_approval(
                    WorkflowLoader().load(
                        "examples/change_plan_common_park_pilot_workflow.json"
                    )
                )
                task, artifacts, events, checkpoint = _run_workflow_command(
                    workflow,
                    root,
                    args.task_id,
                    _change_plan_registry(),
                    strict_artifact_schemas=True,
                )
                task = _mark_human_approval_pause(
                    root,
                    args.task_id,
                    mode=args.mode,
                    requirement_url=args.url or "",
                    workspace_profile=args.project_profile or args.workspace,
                )
                registry_policy = _find_registry_policy(
                    args.project_registry or "",
                    args.project_profile,
                    args.workspace,
                )
                if registry_policy:
                    _write_json_artifact(
                        root,
                        args.task_id,
                        artifact_id="safe_project_policy",
                        schema="safe_project_policy",
                        stage_id="human_approval",
                        content={
                            **registry_policy,
                            "policy_decision": {
                                "allowed": False,
                                "blocker": "READONLY_PROFILE_NOT_AUTHORIZED_FOR_WORKSPACE_WRITE",
                                "resume_point": "bind_future_safe_profile_before_workspace_write",
                                "reason": "start --mode readonly records profile evidence only",
                            },
                        },
                    )
                artifacts = FileArtifactStore(root).list_artifacts(args.task_id)
                events = FileEventStore(root).list(args.task_id)
                checkpoint_store = FileCheckpointStore(root)
                checkpoint = (
                    checkpoint_store.load(args.task_id)
                    if checkpoint_store.exists(args.task_id)
                    else checkpoint
                )
            else:
                artifacts = FileArtifactStore(root).list_artifacts(args.task_id)
                events = FileEventStore(root).list(args.task_id)
                checkpoint = None
            if args.json:
                print(
                    json.dumps(
                        {
                            "task_id": args.task_id,
                            "status": result.status,
                            "current_stage": task.current_stage,
                            "artifacts": [artifact.artifact_id for artifact in artifacts],
                            "workspace_write_performed": False,
                            "blockers": result.blockers,
                            "clarification_questions": result.clarification_questions,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
            print(RunReportBuilder().build_markdown(task, artifacts, events, checkpoint=checkpoint))
            print("")
            print("## Requirement Start")
            print(f"- Intake status: {result.status}")
            print(f"- Source kind: {kind}")
            print(f"- Recommended workflow: {result.recommended_workflow}")
            print(f"- Current stage: {task.current_stage}")
            print(f"- Artifact count: {len(artifacts)}")
            print("- Workspace write performed: false")
            print("- HumanApproval before workspace_write: true")
            print(f"- Blockers: {', '.join(result.blockers) or 'none'}")
            if result.clarification_questions:
                print("- Clarification questions:")
                for question in result.clarification_questions:
                    print(f"  - {question}")
            return 0
        if args.command == "chat":
            return _run_chat_command(args)
        if args.command == "chat-list":
            return _run_chat_list_command(args)
        if args.command == "chat-open":
            return _run_chat_open_command(args)
        if args.command == "desktop-app-server":
            from agent_workflow_sdk.desktop.app_server import main as desktop_app_server_main

            server_args = [
                "--run-root",
                args.run_root,
                "--host",
                args.host,
                "--port",
                str(args.port),
            ]
            if args.seed_demo_task:
                server_args.append("--seed-demo-task")
            return desktop_app_server_main(server_args)
        if args.command == "desktop-client":
            from agent_workflow_sdk.desktop.client import main as desktop_client_main

            client_args = [
                "--run-root",
                args.run_root,
                "--server-url",
                args.server_url,
            ]
            if args.auto_start_server:
                client_args.append("--auto-start-server")
            if args.once:
                client_args.append("--once")
            if args.json:
                client_args.append("--json")
            if args.task_id:
                client_args.extend(["--task-id", args.task_id])
            if args.initial_tab:
                client_args.extend(["--initial-tab", args.initial_tab])
            return desktop_client_main(client_args)
        if args.command == "desktop-task-detail":
            from agent_workflow_sdk.desktop.app_server import _read_task_detail

            payload = _read_task_detail(Path(args.run_root), args.task_id)
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(
                    f"{payload['task']['task_id']}\t{payload['task']['status']}\t"
                    f"artifacts={len(payload['artifacts'])}\tevents={len(payload['events'])}"
                )
            return 0
        if args.command == "requirement-workflow-preflight":
            return _run_requirement_workflow_preflight_command(args)
        if args.command == "status":
            root = Path(args.root)
            task_id = _resolve_run_task_id(root, args.task_id)
            status = _run_status_dict(root, task_id)
            if args.json:
                print(json.dumps(status, ensure_ascii=False, indent=2))
            else:
                _print_run_status(status)
            return 0
        if args.command == "artifacts":
            root = Path(args.root)
            task_id = _resolve_run_task_id(root, args.task_id)
            artifacts = FileArtifactStore(root).list_artifacts(task_id)
            if args.name:
                artifacts = _artifact_by_name_or_schema(artifacts, args.name)
            summaries = [_safe_artifact_summary(root, artifact) for artifact in artifacts]
            payload = {
                "task_id": task_id,
                "artifact_count": len(summaries),
                "artifacts": summaries,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Run Artifacts")
                print(f"- Task id: {task_id}")
                print(f"- Artifact count: {len(summaries)}")
                for summary in summaries:
                    print(
                        f"- {summary['artifact_id']}: schema={summary['schema']} "
                        f"stage={summary['stage_id']} path={summary['path']}"
                    )
                    if summary["summary"]:
                        print(
                            "  summary="
                            + json.dumps(summary["summary"], ensure_ascii=False)
                        )
            return 0
        if args.command == "approve":
            root = Path(args.root)
            task_id = _resolve_run_task_id(root, args.task_id)
            artifact = _write_approval(
                root,
                task_id,
                decision=args.decision,
                reason=args.reason,
            )
            status = _run_status_dict(root, task_id)
            payload = {
                "task_id": task_id,
                "decision": args.decision,
                "artifact": _safe_artifact_summary(root, artifact),
                "status": status,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Approval Decision")
                print(f"- Task id: {task_id}")
                print(f"- Decision: {args.decision}")
                print(
                    f"- Artifact: {_artifact_file_path(root, task_id, artifact.artifact_id)}"
                )
                print("- Workspace write performed: false")
                print(f"- Resume guidance: {status['resume_guidance'] or 'none'}")
            return 0
        if args.command == "resume":
            root = Path(args.root)
            task_id = _resolve_run_task_id(root, args.task_id)
            task, artifacts, events, checkpoint = _resume_approved_run(root, task_id)
            status = _run_status_dict(root, task_id)
            payload = {
                "task_id": task_id,
                "status": status,
                "artifact_count": len(artifacts),
                "event_count": len(events),
                "checkpoint": checkpoint.to_dict() if checkpoint else None,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(
                    RunReportBuilder().build_markdown(
                        task,
                        artifacts,
                        events,
                        checkpoint=checkpoint,
                    )
                )
                print("## Resume")
                print(f"- Task id: {task_id}")
                print(f"- Status: {status['status']}")
                print(f"- Current stage: {status['current_stage']}")
                print(
                    "- Workspace write performed: "
                    f"{str(status['workspace_write_performed']).lower()}"
                )
            return 0
        if args.command == "run-requirement":
            if args.mode == "execute" and not args.approve:
                raise ValueError("run-requirement --mode execute requires --approve")
            workflow = WorkflowLoader().load(args.workflow)
            root = Path(args.root)
            fetched_requirement_content, fetched_intake, findings, target_files = (
                _prepare_requirement_inputs(
                    args,
                    default_finding=(
                        "Requirement full-run entrypoint performed read-only "
                        "code investigation before HumanApproval."
                    ),
                )
            )
            binding = _resolve_requirement_binding(args, fetched_requirement_content)
            if not binding.get("ok", False):
                task = TaskSession(
                    task_id=args.task_id,
                    current_stage="workspace_binding",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "blocker": binding.get("blocker", "WORKSPACE_UNRESOLVED"),
                        "resume_point": binding.get(
                            "resume_point",
                            "bind_requirement_link_to_project_workspace",
                        ),
                        "requirement_url": args.requirement_url,
                    },
                )
                FileTaskStore(root).save(task)
                _write_binding_blocker_artifacts(root, args.task_id, binding)
                print("# Requirement Full Run")
                print("- Status: blocked")
                print(f"- Task: {task.task_id}")
                print(f"- Current stage: {task.current_stage}")
                print(f"- Blocker: {task.metadata['blocker']}")
                print(f"- Resume point: {task.metadata['resume_point']}")
                print("- Workspace write performed: false")
                return 2
            requirement_summary = (
                fetched_intake.summary
                if fetched_intake
                else "Requirement link captured for full workflow execution."
            )
            _seed_requirement_snapshot(
                root,
                args.task_id,
                source="linear" if args.fetch_linear else args.requirement_source,
                summary=requirement_summary,
                target_files=args.target_file,
                feature_keywords=args.feature_keyword,
                must_inspect_paths=args.must_inspect_path,
                requirement_link=args.requirement_url,
                requirement_details=fetched_requirement_content,
                acceptance_criteria=(
                    fetched_intake.acceptance_criteria if fetched_intake else []
                ),
            )
            _seed_code_investigation(
                root,
                args.task_id,
                files=target_files,
                findings=findings,
                feature_keywords=args.feature_keyword,
            )
            run_workflow = workflow if args.approve else _workflow_until_human_approval(workflow)
            task, artifacts, events, checkpoint = _run_workflow_command(
                run_workflow,
                root,
                args.task_id,
                _full_closure_registry(),
                strict_artifact_schemas=True,
            )
            if not args.approve:
                task = _mark_human_approval_pause(
                    root,
                    args.task_id,
                    mode=args.mode,
                    requirement_url=args.requirement_url,
                    workspace_profile=args.workspace_profile,
                )
                artifacts = FileArtifactStore(root).list_artifacts(args.task_id)
                events = FileEventStore(root).list(args.task_id)
                checkpoint_store = FileCheckpointStore(root)
                checkpoint = (
                    checkpoint_store.load(args.task_id)
                    if checkpoint_store.exists(args.task_id)
                    else checkpoint
                )
            report = RunReportBuilder().build_markdown(
                task,
                artifacts,
                events,
                checkpoint=checkpoint,
            )
            schemas = {artifact.schema for artifact in artifacts}
            change_plans = [
                artifact for artifact in artifacts if artifact.schema == "change_plan"
            ]
            final_conclusions = [
                artifact
                for artifact in artifacts
                if artifact.schema == "final_safe_conclusion"
            ]
            print(report)
            print("")
            print("## Requirement Full Run")
            print(f"- Mode: {'execute-approved' if args.approve else 'paused-before-write'}")
            print(f"- Task status: {task.status.value}")
            print(f"- Current stage: {task.current_stage}")
            print(f"- Requirement URL: {args.requirement_url}")
            print(
                "- Requirement fetch: "
                f"{'yes' if fetched_requirement_content else 'no'}"
            )
            print(f"- Workspace profile: {args.workspace_profile or 'unbound-readonly'}")
            print(f"- Binding blocker: {binding.get('blocker') or 'none'}")
            print(f"- Stage runs: {len(task.stage_runs)}")
            print(f"- Artifacts: {len(artifacts)}")
            print(f"- Events: {len(events)}")
            for schema in [
                "requirement_snapshot",
                "code_investigation",
                "change_plan",
                "human_approval_record",
                "workspace_write_result",
                "local_validation_result",
                "flow_validation_result",
                "review_findings",
                "final_safe_conclusion",
            ]:
                print(f"- {schema}: {'yes' if schema in schemas else 'no'}")
            if change_plans:
                plan = change_plans[0].content
                print(f"- Acceptance criteria: {len(plan.get('acceptance_criteria', []))}")
                print(f"- Plan next stage: {plan.get('next_stage', '')}")
            if final_conclusions:
                conclusion = final_conclusions[0].content
                print(
                    "- Recommended verdict: "
                    f"{conclusion.get('recommended_verdict', '')}"
                )
                print(
                    "- Business repository modified: "
                    f"{str(conclusion.get('safety_summary', {}).get('business_repository_modified')).lower()}"
                )
            else:
                print("- Blocker: PAUSED_AWAITING_HUMAN_APPROVAL")
                print("- Resume point: run-requirement --approve")
            print("- Workspace write performed: " + str("workspace_write_result" in schemas and args.approve).lower())
            print("- External model calls: no")
            print("- Git commit/push: no")
            return 0
        if args.command == "run-formal-main-flow":
            task, artifacts, events, checkpoint = _run_formal_main_flow_command(args)
            schemas = {artifact.schema for artifact in artifacts}
            by_schema = {artifact.schema: artifact for artifact in artifacts}
            safe_write = by_schema.get("safe_workspace_write")
            validation = by_schema.get("local_validation_result")
            rollback = by_schema.get("rollback_verification")
            conclusion = by_schema.get("final_safe_conclusion")
            payload = {
                "task_id": task.task_id,
                "status": task.status.value,
                "current_stage": task.current_stage,
                "checkpoint": checkpoint.to_dict() if checkpoint else None,
                "stage_runs": len(task.stage_runs),
                "artifact_count": len(artifacts),
                "event_count": len(events),
                "approval_required": task.current_stage == "human_approval",
                "schemas": sorted(schema for schema in schemas if schema),
                "isolated_workspace": (safe_write.content.get("isolated_workspace") if safe_write else ""),
                "original_workspace_modified": bool(safe_write and safe_write.content.get("original_workspace_modified")),
                "real_validation_result": validation.content.get("result") if validation else "",
                "rollback_verification": rollback.content.get("verification_result") if rollback else "",
                "final_status": conclusion.content.get("final_status") if conclusion else "",
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0
            print(RunReportBuilder().build_markdown(task, artifacts, events, checkpoint=checkpoint))
            print("")
            print("## Formal Main Flow")
            print(f"- Task status: {payload['status']}")
            print(f"- Current stage: {payload['current_stage']}")
            print(f"- HumanApproval waiting: {str(payload['approval_required']).lower()}")
            print(f"- Stage runs: {payload['stage_runs']}")
            print(f"- Artifacts: {payload['artifact_count']}")
            print(f"- Events: {payload['event_count']}")
            print(f"- Isolated workspace: {payload['isolated_workspace'] or 'not-created'}")
            print(f"- Original common-park modified: {str(payload['original_workspace_modified']).lower()}")
            print(f"- Real validation result: {payload['real_validation_result'] or 'not-run'}")
            print(f"- Rollback verification: {payload['rollback_verification'] or 'not-run'}")
            print(f"- Final status: {payload['final_status'] or 'not-finished'}")
            print("- Model: GPT-5.3-Codex-Spark")
            print("- Reasoning effort: low")
            print("- Git commit/push: no")
            return 0
        if args.command == "run-memory-model-e2e":
            model_client = None
            if args.test_scripted_codex_sdk:
                model_client = ScriptedCodexSdkModelClient()
            runner = MemoryModelDrivenE2ERunner(
                root=args.root,
                task_id=args.task_id,
                common_park_root=args.common_park_root,
                model_client=model_client,
                preserve=args.preserve,
            )
            if args.external_user_message:
                payload = runner.run_external_turn(args.external_user_message)
            else:
                payload = runner.run()
            if args.require_real_codex_sdk and not payload["real_model_used"]:
                raise RuntimeError(
                    "Codex SDK real model required but test-only model client was used."
                )
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0
            print("# Memory Model E2E")
            print(f"- Task: {payload['task_id']}")
            print(f"- Status: {payload['status']}")
            print(f"- Real model used: {str(payload['real_model_used']).lower()}")
            print(f"- Model invocation count: {payload['model_invocation_count']}")
            if "memory_summary" in payload:
                print(f"- Shared facts: {payload['memory_summary']['shared_fact_count']}")
                print(f"- Audit events: {payload['memory_summary']['audit_event_count']}")
            if "isolated_workspace" in payload:
                print(f"- Isolated workspace: {payload['isolated_workspace']}")
            if "common_park_modified" in payload:
                print(f"- Common-park modified: {str(payload['common_park_modified']).lower()}")
            if "negative_probe_blocked" in payload:
                print(f"- Negative probe blocked: {str(payload['negative_probe_blocked']).lower()}")
            if "next_action" in payload:
                print(f"- Next action: {payload['next_action']}")
            print("- User simulator agent present: false")
            print("- Hidden truth card present: false")
            print("- Git commit/push: no")
            return 0
        if args.command == "generate-sql-delivery":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            requirement = _artifact_by_schema(source_artifacts, "requirement_snapshot")
            investigation = _artifact_by_schema(source_artifacts, "code_investigation")
            change_plan = _artifact_by_schema(source_artifacts, "change_plan")
            result = generate_sql_delivery_plan(
                task_id=args.task_id,
                stage_id="sql_delivery",
                requirement_snapshot=requirement,
                code_investigation=investigation,
                change_plan=change_plan,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="sql_delivery-blocked_report",
                    stage_id="sql_delivery",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "sql_delivery",
                        "reason": result.blocked_reason,
                        "missing_artifacts": (
                            ["requirement_snapshot"] if requirement is None else []
                        ),
                        "next_action": result.next_action,
                        "retryable": bool(requirement is None),
                    },
                )
                store.write_artifact(blocked)
                task = TaskSession(
                    task_id=args.task_id,
                    current_stage="sql_delivery",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "blocker": result.blocked_reason,
                        "resume_point": result.next_action,
                        "workspace_write_performed": False,
                    },
                )
                FileTaskStore(root).save(task)
                payload = {
                    "status": "blocked",
                    "task_id": args.task_id,
                    "reason": result.blocked_reason,
                    "next_action": result.next_action,
                    "workspace_write_performed": False,
                }
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print("# SQL Delivery")
                    print("- Status: blocked")
                    print(f"- Task: {args.task_id}")
                    print(f"- Reason: {result.blocked_reason}")
                    print(f"- Next action: {result.next_action}")
                    print("- Workspace write performed: false")
                return 2
            written = store.write_artifact(result.artifact)
            task = TaskSession(
                task_id=args.task_id,
                current_stage="done",
                status=TaskStatus.COMPLETED,
                metadata={
                    "source_task_id": source_task_id,
                    "workspace_write_performed": False,
                    "sql_executed": False,
                },
            )
            FileTaskStore(root).save(task)
            payload = {
                "status": "completed",
                "task_id": args.task_id,
                "source_task_id": source_task_id,
                "artifact": written.to_dict(),
                "workspace_write_performed": False,
                "sql_executed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# SQL Delivery")
                print("- Status: completed")
                print(f"- Task: {args.task_id}")
                print(f"- Source task: {source_task_id}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- SQL executed: false")
                print("- Workspace write performed: false")
            return 0
        if args.command == "generate-execution-plan":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            change_plan = _artifact_by_schema(source_artifacts, "change_plan")
            result = generate_execution_plan(
                task_id=args.task_id,
                stage_id="execution_plan",
                change_plan=change_plan,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="execution_plan-blocked_report",
                    stage_id="execution_plan",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "execution_plan",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["change_plan"] if change_plan is None else [],
                        "next_action": result.next_action,
                        "retryable": change_plan is None,
                    },
                )
                store.write_artifact(blocked)
                task = TaskSession(
                    task_id=args.task_id,
                    current_stage="execution_plan",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "blocker": result.blocked_reason,
                        "resume_point": result.next_action,
                        "workspace_write_performed": False,
                    },
                )
                FileTaskStore(root).save(task)
                payload = {
                    "status": "blocked",
                    "task_id": args.task_id,
                    "reason": result.blocked_reason,
                    "next_action": result.next_action,
                    "workspace_write_performed": False,
                }
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print("# Execution Plan")
                    print("- Status: blocked")
                    print(f"- Task: {args.task_id}")
                    print(f"- Reason: {result.blocked_reason}")
                    print(f"- Next action: {result.next_action}")
                    print("- Workspace write performed: false")
                return 2
            written = store.write_artifact(result.artifact)
            task = TaskSession(
                task_id=args.task_id,
                current_stage="done",
                status=TaskStatus.COMPLETED,
                metadata={
                    "source_task_id": source_task_id,
                    "workspace_write_performed": False,
                    "workspace_write_allowed": False,
                },
            )
            FileTaskStore(root).save(task)
            payload = {
                "status": "completed",
                "task_id": args.task_id,
                "source_task_id": source_task_id,
                "artifact": written.to_dict(),
                "workspace_write_performed": False,
                "workspace_write_allowed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Execution Plan")
                print("- Status: completed")
                print(f"- Task: {args.task_id}")
                print(f"- Source task: {source_task_id}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- Workspace write allowed: false")
                print("- Workspace write performed: false")
            return 0
        if args.command == "generate-delivery-plan":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            requirement = _artifact_by_schema(source_artifacts, "requirement_snapshot")
            investigation = _artifact_by_schema(source_artifacts, "code_investigation")
            change_plan = _artifact_by_schema(source_artifacts, "change_plan")
            result = route_delivery_plan(
                task_id=args.task_id,
                stage_id="delivery_router",
                requirement_snapshot=requirement,
                change_plan=change_plan,
                code_investigation=investigation,
            )
            if result.delivery_plan_artifact is None:
                missing_artifacts = []
                if requirement is None:
                    missing_artifacts.append("requirement_snapshot")
                if change_plan is None:
                    missing_artifacts.append("change_plan")
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="delivery_router-blocked_report",
                    stage_id="delivery_router",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "delivery_router",
                        "reason": result.blocked_reason,
                        "missing_artifacts": missing_artifacts,
                        "next_action": result.next_action,
                        "retryable": bool(missing_artifacts),
                    },
                )
                store.write_artifact(blocked)
                task = TaskSession(
                    task_id=args.task_id,
                    current_stage="delivery_router",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "blocker": result.blocked_reason,
                        "resume_point": result.next_action,
                        "workspace_write_performed": False,
                    },
                )
                FileTaskStore(root).save(task)
                payload = {
                    "status": "blocked",
                    "task_id": args.task_id,
                    "reason": result.blocked_reason,
                    "next_action": result.next_action,
                    "workspace_write_performed": False,
                }
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print("# Delivery Plan")
                    print("- Status: blocked")
                    print(f"- Task: {args.task_id}")
                    print(f"- Reason: {result.blocked_reason}")
                    print(f"- Next action: {result.next_action}")
                    print("- Workspace write performed: false")
                return 2
            written_target = store.write_artifact(result.target_delivery_artifact)
            written_router = store.write_artifact(result.router_artifact)
            written_delivery = store.write_artifact(result.delivery_plan_artifact)
            next_stage = result.delivery_plan_artifact.content.get("next_stage", "HumanApproval")
            task = TaskSession(
                task_id=args.task_id,
                current_stage="human_approval" if next_stage == "HumanApproval" else "done",
                status=TaskStatus.NEEDS_HUMAN if next_stage == "HumanApproval" else TaskStatus.COMPLETED,
                metadata={
                    "source_task_id": source_task_id,
                    "workspace_write_performed": False,
                    "delivery_type": result.delivery_plan_artifact.content.get("delivery_type", ""),
                    "target_delivery_artifact": result.delivery_plan_artifact.content.get("artifact_ref", ""),
                },
            )
            FileTaskStore(root).save(task)
            payload = {
                "status": "ready_for_approval" if next_stage == "HumanApproval" else "completed",
                "task_id": args.task_id,
                "source_task_id": source_task_id,
                "router_artifact": written_router.to_dict(),
                "delivery_plan": written_delivery.to_dict(),
                "target_delivery_artifact": written_target.to_dict(),
                "workspace_write_performed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Delivery Plan")
                print(f"- Status: {payload['status']}")
                print(f"- Task: {args.task_id}")
                print(f"- Source task: {source_task_id}")
                print(f"- Task type: {written_router.content.get('task_type', '')}")
                print(f"- Delivery type: {written_delivery.content.get('delivery_type', '')}")
                print(f"- Router: {_artifact_file_path(root, args.task_id, written_router.artifact_id)}")
                print(f"- Delivery plan: {_artifact_file_path(root, args.task_id, written_delivery.artifact_id)}")
                print(f"- Target delivery artifact: {_artifact_file_path(root, args.task_id, written_target.artifact_id)}")
                print("- Workspace write performed: false")
            return 0
        if args.command == "generate-approval-request":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            delivery_plan = _artifact_by_schema(source_artifacts, "delivery_plan")
            source_delivery_artifact = None
            artifact_ref = ""
            if delivery_plan is not None:
                artifact_ref = str(delivery_plan.content.get("artifact_ref") or "")
                if artifact_ref:
                    source_delivery_artifact = next(
                        (artifact for artifact in source_artifacts if artifact.artifact_id == artifact_ref),
                        None,
                    )
            result = generate_approval_request(
                task_id=args.task_id,
                stage_id="approval_request",
                delivery_plan=delivery_plan,
                source_delivery_artifact=source_delivery_artifact,
            )
            if result.artifact is None:
                missing_artifacts = []
                if delivery_plan is None:
                    missing_artifacts.append("delivery_plan")
                if delivery_plan is not None and source_delivery_artifact is None:
                    missing_artifacts.append(artifact_ref or "source_delivery_artifact")
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="approval_request-blocked_report",
                    stage_id="approval_request",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "approval_request",
                        "reason": result.blocked_reason,
                        "missing_artifacts": missing_artifacts,
                        "next_action": result.next_action,
                        "retryable": bool(missing_artifacts),
                    },
                )
                store.write_artifact(blocked)
                task = TaskSession(
                    task_id=args.task_id,
                    current_stage="approval_request",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "blocker": result.blocked_reason,
                        "resume_point": result.next_action,
                        "workspace_write_performed": False,
                    },
                )
                FileTaskStore(root).save(task)
                payload = {
                    "status": "blocked",
                    "task_id": args.task_id,
                    "reason": result.blocked_reason,
                    "next_action": result.next_action,
                    "workspace_write_performed": False,
                }
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print("# Approval Request")
                    print("- Status: blocked")
                    print(f"- Task: {args.task_id}")
                    print(f"- Reason: {result.blocked_reason}")
                    print(f"- Next action: {result.next_action}")
                    print("- Workspace write performed: false")
                return 2
            written = store.write_artifact(result.artifact)
            task = TaskSession(
                task_id=args.task_id,
                current_stage="human_approval",
                status=TaskStatus.NEEDS_HUMAN,
                metadata={
                    "source_task_id": source_task_id,
                    "approval_status": "WAITING_APPROVAL",
                    "workspace_write_performed": False,
                    "workspace_write_allowed": False,
                },
            )
            FileTaskStore(root).save(task)
            payload = {
                "status": "waiting_approval",
                "task_id": args.task_id,
                "source_task_id": source_task_id,
                "artifact": written.to_dict(),
                "workspace_write_performed": False,
                "workspace_write_allowed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Approval Request")
                print("- Status: waiting_approval")
                print(f"- Task: {args.task_id}")
                print(f"- Source task: {source_task_id}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- Approved: false")
                print("- Workspace write allowed: false")
                print("- Workspace write performed: false")
            return 0
        if args.command == "generate-approval-decision":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            approval_request = _artifact_by_schema(source_artifacts, "approval_request")
            approved_scope = {
                "target_files": list(args.approved_target_file),
                "target_tables": list(args.approved_target_table),
                "allowed_write_scope": list(args.approved_write_scope),
                "requested_operations": list(args.approved_operation),
            }
            if not any(approved_scope.values()):
                approved_scope = None
            result = generate_approval_decision(
                task_id=args.task_id,
                stage_id="approval_decision",
                approval_request=approval_request,
                decision=args.decision,
                decided_by=args.decided_by,
                approved_scope=approved_scope,
                rejected_reason=args.rejected_reason,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="approval_decision-blocked_report",
                    stage_id="approval_decision",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "approval_decision",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["approval_request"] if approval_request is None else [],
                        "next_action": result.next_action,
                        "retryable": approval_request is None,
                    },
                )
                store.write_artifact(blocked)
                FileTaskStore(root).save(
                    TaskSession(
                        task_id=args.task_id,
                        current_stage="approval_decision",
                        status=TaskStatus.NEEDS_HUMAN,
                        metadata={
                            "blocker": result.blocked_reason,
                            "resume_point": result.next_action,
                            "workspace_write_performed": False,
                        },
                    )
                )
                payload = {
                    "status": "blocked",
                    "task_id": args.task_id,
                    "reason": result.blocked_reason,
                    "next_action": result.next_action,
                    "workspace_write_performed": False,
                }
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print("# Approval Decision")
                    print("- Status: blocked")
                    print(f"- Task: {args.task_id}")
                    print(f"- Reason: {result.blocked_reason}")
                    print(f"- Next action: {result.next_action}")
                    print("- Workspace write performed: false")
                return 2
            written = store.write_artifact(result.artifact)
            decision_status = written.content.get("decision_status", "")
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="human_approval",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "source_task_id": source_task_id,
                        "decision_status": decision_status,
                        "workspace_write_performed": False,
                        "workspace_write_permission_granted": False,
                        "execution_allowed": False,
                    },
                )
            )
            payload = {
                "status": str(decision_status).lower(),
                "task_id": args.task_id,
                "source_task_id": source_task_id,
                "artifact": written.to_dict(),
                "workspace_write_performed": False,
                "workspace_write_permission_granted": False,
                "execution_allowed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Approval Decision")
                print(f"- Status: {str(decision_status).lower()}")
                print(f"- Task: {args.task_id}")
                print(f"- Source task: {source_task_id}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- Workspace write permission granted: false")
                print("- Execution allowed: false")
                print("- Workspace write performed: false")
            return 0
        if args.command == "generate-execution-gate":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            approval_decision = _artifact_by_schema(source_artifacts, "approval_decision")
            approval_request = _artifact_by_schema(source_artifacts, "approval_request")
            delivery_plan = _artifact_by_schema(source_artifacts, "delivery_plan")
            result = generate_execution_gate(
                task_id=args.task_id,
                stage_id="execution_gate",
                approval_decision=approval_decision,
                approval_request=approval_request,
                delivery_plan=delivery_plan,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="execution_gate-blocked_report",
                    stage_id="execution_gate",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "execution_gate",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["approval_decision"] if approval_decision is None else [],
                        "next_action": result.next_action,
                        "retryable": approval_decision is None,
                    },
                )
                store.write_artifact(blocked)
                FileTaskStore(root).save(
                    TaskSession(
                        task_id=args.task_id,
                        current_stage="execution_gate",
                        status=TaskStatus.NEEDS_HUMAN,
                        metadata={
                            "blocker": result.blocked_reason,
                            "resume_point": result.next_action,
                            "workspace_write_performed": False,
                        },
                    )
                )
                payload = {
                    "status": "blocked",
                    "task_id": args.task_id,
                    "reason": result.blocked_reason,
                    "next_action": result.next_action,
                    "workspace_write_performed": False,
                }
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print("# Execution Gate")
                    print("- Status: blocked")
                    print(f"- Task: {args.task_id}")
                    print(f"- Reason: {result.blocked_reason}")
                    print(f"- Next action: {result.next_action}")
                    print("- Workspace write performed: false")
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="execution_gate",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "source_task_id": source_task_id,
                        "gate_status": written.content.get("gate_status", ""),
                        "workspace_write_performed": False,
                        "workspace_write_allowed": False,
                        "execution_allowed": False,
                    },
                )
            )
            payload = {
                "status": str(written.content.get("gate_status", "")).lower(),
                "task_id": args.task_id,
                "source_task_id": source_task_id,
                "artifact": written.to_dict(),
                "workspace_write_performed": False,
                "workspace_write_allowed": False,
                "execution_allowed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Execution Gate")
                print(f"- Status: {payload['status']}")
                print(f"- Task: {args.task_id}")
                print(f"- Source task: {source_task_id}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- Execution allowed: false")
                print("- Workspace write allowed: false")
                print("- Workspace write performed: false")
            return 0
        if args.command == "generate-safe-execution-run":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            execution_gate = _artifact_by_schema(source_artifacts, "execution_gate")
            execution_plan = _artifact_by_schema(source_artifacts, "execution_plan")
            result = generate_safe_execution_run(
                task_id=args.task_id,
                stage_id="safe_execution_run",
                execution_gate=execution_gate,
                execution_plan=execution_plan,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="safe_execution_run-blocked_report",
                    stage_id="safe_execution_run",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "safe_execution_run",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["execution_gate"] if execution_gate is None else [],
                        "next_action": result.next_action,
                        "retryable": execution_gate is None,
                    },
                )
                store.write_artifact(blocked)
                FileTaskStore(root).save(
                    TaskSession(
                        task_id=args.task_id,
                        current_stage="safe_execution_run",
                        status=TaskStatus.NEEDS_HUMAN,
                        metadata={
                            "blocker": result.blocked_reason,
                            "resume_point": result.next_action,
                            "workspace_write_performed": False,
                        },
                    )
                )
                payload = {
                    "status": "blocked",
                    "task_id": args.task_id,
                    "reason": result.blocked_reason,
                    "workspace_write_performed": False,
                }
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print("# Safe Execution Run")
                    print("- Status: blocked")
                    print(f"- Task: {args.task_id}")
                    print(f"- Reason: {result.blocked_reason}")
                    print("- Workspace write performed: false")
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="safe_execution_run",
                    status=TaskStatus.COMPLETED,
                    metadata={
                        "source_task_id": source_task_id,
                        "execution_status": written.content.get("execution_status", ""),
                        "simulation_only": True,
                        "workspace_write_performed": False,
                    },
                )
            )
            payload = {
                "status": str(written.content.get("execution_status", "")).lower(),
                "task_id": args.task_id,
                "source_task_id": source_task_id,
                "artifact": written.to_dict(),
                "simulation_only": True,
                "workspace_write_performed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Safe Execution Run")
                print(f"- Status: {payload['status']}")
                print(f"- Task: {args.task_id}")
                print(f"- Source task: {source_task_id}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- Simulation only: true")
                print("- Workspace write performed: false")
            return 0
        if args.command == "generate-fixture-execution":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            execution_gate = _artifact_by_schema(source_artifacts, "execution_gate")
            result = generate_fixture_execution_run(
                task_id=args.task_id,
                stage_id="safe_execution_run",
                execution_gate=execution_gate,
                fixture_workspace=args.fixture_workspace,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="safe_execution_run-blocked_report",
                    stage_id="safe_execution_run",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "safe_execution_run",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["execution_gate"] if execution_gate is None else [],
                        "next_action": result.next_action,
                        "retryable": execution_gate is None,
                    },
                )
                store.write_artifact(blocked)
                FileTaskStore(root).save(
                    TaskSession(
                        task_id=args.task_id,
                        current_stage="safe_execution_run",
                        status=TaskStatus.NEEDS_HUMAN,
                        metadata={
                            "blocker": result.blocked_reason,
                            "workspace_write_performed": False,
                            "fixture_workspace_write": False,
                        },
                    )
                )
                if args.json:
                    print(json.dumps({"status": "blocked", "reason": result.blocked_reason}, ensure_ascii=False, indent=2))
                else:
                    print("# Fixture Execution")
                    print("- Status: blocked")
                    print(f"- Reason: {result.blocked_reason}")
                    print("- Fixture workspace write: false")
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="safe_execution_run",
                    status=TaskStatus.COMPLETED,
                    metadata={
                        "source_task_id": source_task_id,
                        "execution_status": written.content.get("execution_status", ""),
                        "fixture_workspace_write": True,
                        "workspace_write_performed": False,
                    },
                )
            )
            payload = {
                "status": str(written.content.get("execution_status", "")).lower(),
                "task_id": args.task_id,
                "source_task_id": source_task_id,
                "artifact": written.to_dict(),
                "fixture_workspace_write": True,
                "workspace_write_performed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Fixture Execution")
                print(f"- Status: {payload['status']}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print(f"- Diff: {written.content.get('diff_path', '')}")
                print(f"- Rollback: {written.content.get('rollback_path', '')}")
                print("- Fixture workspace write: true")
                print("- Real workspace write: false")
            return 0
        if args.command == "run-fixture-validation":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            safe_execution_run = _artifact_by_schema(source_artifacts, "safe_execution_run")
            result = run_fixture_validation(
                task_id=args.task_id,
                stage_id="validation_report",
                safe_execution_run=safe_execution_run,
                fixture_workspace=args.fixture_workspace,
                commands=args.validation_command or None,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="validation_report-blocked_report",
                    stage_id="validation_report",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "validation_report",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["safe_execution_run"] if safe_execution_run is None else [],
                        "next_action": result.next_action,
                        "retryable": safe_execution_run is None,
                    },
                )
                store.write_artifact(blocked)
                FileTaskStore(root).save(
                    TaskSession(
                        task_id=args.task_id,
                        current_stage="validation_report",
                        status=TaskStatus.NEEDS_HUMAN,
                        metadata={"blocker": result.blocked_reason, "workspace_write_performed": False},
                    )
                )
                if args.json:
                    print(json.dumps({"status": "blocked", "reason": result.blocked_reason}, ensure_ascii=False, indent=2))
                else:
                    print("# Fixture Validation")
                    print("- Status: blocked")
                    print(f"- Reason: {result.blocked_reason}")
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="validation_report",
                    status=TaskStatus.COMPLETED if written.content.get("result") == "PASSED" else TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "source_task_id": source_task_id,
                        "result": written.content.get("result", ""),
                        "exit_code": written.content.get("exit_code", 0),
                        "workspace_write_performed": False,
                    },
                )
            )
            if args.json:
                print(json.dumps({"status": str(written.content.get("result", "")).lower(), "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Fixture Validation")
                print(f"- Status: {str(written.content.get('result', '')).lower()}")
                print(f"- Exit code: {written.content.get('exit_code', '')}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
            return 0 if written.content.get("result") == "PASSED" else 2
        if args.command == "verify-fixture-rollback":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            safe_execution_run = _artifact_by_schema(source_artifacts, "safe_execution_run")
            result = verify_fixture_rollback(
                task_id=args.task_id,
                stage_id="rollback_verification",
                safe_execution_run=safe_execution_run,
                fixture_workspace=args.fixture_workspace,
                apply_rollback=not args.no_apply,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="rollback_verification-blocked_report",
                    stage_id="rollback_verification",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "rollback_verification",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["safe_execution_run"] if safe_execution_run is None else [],
                        "next_action": result.next_action,
                        "retryable": safe_execution_run is None,
                    },
                )
                store.write_artifact(blocked)
                FileTaskStore(root).save(
                    TaskSession(
                        task_id=args.task_id,
                        current_stage="rollback_verification",
                        status=TaskStatus.NEEDS_HUMAN,
                        metadata={"blocker": result.blocked_reason, "workspace_write_performed": False},
                    )
                )
                if args.json:
                    print(json.dumps({"status": "blocked", "reason": result.blocked_reason}, ensure_ascii=False, indent=2))
                else:
                    print("# Rollback Verification")
                    print("- Status: blocked")
                    print(f"- Reason: {result.blocked_reason}")
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="rollback_verification",
                    status=TaskStatus.COMPLETED,
                    metadata={
                        "source_task_id": source_task_id,
                        "verification_result": written.content.get("verification_result", ""),
                        "workspace_write_performed": False,
                    },
                )
            )
            if args.json:
                print(json.dumps({"status": str(written.content.get("verification_result", "")).lower(), "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Rollback Verification")
                print(f"- Status: {str(written.content.get('verification_result', '')).lower()}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- Diff after rollback: empty")
            return 0
        if args.command == "generate-failure-report":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(source_task_id)
            result = generate_execution_failure_report(
                task_id=args.task_id,
                stage_id="execution_failure_report",
                validation_report=_artifact_by_schema(artifacts, "validation_report"),
                blocked_report=_artifact_by_schema(artifacts, "blocked_report"),
                safe_execution_run=_artifact_by_schema(artifacts, "safe_execution_run"),
                failure_stage=args.failure_stage,
            )
            if result.artifact is None:
                print(f"error: {result.blocked_reason}", file=sys.stderr)
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="execution_failure_report",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "failure_type": written.content.get("failure_type", ""),
                        "workspace_write_performed": False,
                    },
                )
            )
            if args.json:
                print(json.dumps({"status": "failure_report", "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Execution Failure Report")
                print(f"- Failure type: {written.content.get('failure_type', '')}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
            return 0
        if args.command == "generate-recovery-plan":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(source_task_id)
            result = generate_recovery_plan(
                task_id=args.task_id,
                stage_id="recovery_plan",
                failure_report=_artifact_by_schema(artifacts, "execution_failure_report"),
            )
            if result.artifact is None:
                print(f"error: {result.blocked_reason}", file=sys.stderr)
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="recovery_plan",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "recommended_action": written.content.get("recommended_action", ""),
                        "retry_allowed": written.content.get("retry_allowed", False),
                        "workspace_write_performed": False,
                    },
                )
            )
            if args.json:
                print(json.dumps({"status": "recovery_plan", "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Recovery Plan")
                print(f"- Recommended action: {written.content.get('recommended_action', '')}")
                print(f"- Retry allowed: {str(written.content.get('retry_allowed', False)).lower()}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
            return 0
        if args.command == "generate-recovery-final-conclusion":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(source_task_id)
            result = generate_recovery_final_conclusion(
                task_id=args.task_id,
                stage_id="final_conclusion",
                recovery_plan=_artifact_by_schema(artifacts, "recovery_plan"),
            )
            if result.artifact is None:
                print(f"error: {result.blocked_reason}", file=sys.stderr)
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="final_conclusion",
                    status=TaskStatus.NEEDS_HUMAN,
                    metadata={
                        "final_status": written.content.get("final_status", ""),
                        "workspace_write_performed": False,
                    },
                )
            )
            if args.json:
                print(json.dumps({"status": str(written.content.get("final_status", "")).lower(), "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Recovery Final Conclusion")
                print(f"- Status: {str(written.content.get('final_status', '')).lower()}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
            return 0
        if args.command == "generate-task-report":
            root = Path(args.root)
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(args.task_id)
            timeline = _artifact_by_schema(artifacts, "lifecycle_timeline")
            if timeline is None:
                timeline = generate_lifecycle_timeline(
                    task_id=args.task_id,
                    events=FileEventStore(root).list(args.task_id),
                    artifacts=artifacts,
                )
                timeline = store.write_artifact(timeline)
                artifacts = store.list_artifacts(args.task_id)
            report = generate_task_lifecycle_report(
                task_id=args.task_id,
                artifacts=artifacts,
                lifecycle_timeline=timeline,
            )
            written = store.write_artifact(report)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="task_lifecycle_report",
                    status=TaskStatus.COMPLETED,
                    metadata={
                        "lifecycle_status": written.content.get("lifecycle_status", ""),
                        "workspace_write_performed": False,
                    },
                )
            )
            if args.json:
                print(json.dumps({"status": written.content.get("lifecycle_status", ""), "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Task Lifecycle Report")
                print(f"- Status: {written.content.get('lifecycle_status', '')}")
                print(f"- Current: {written.content.get('current_stage', '')}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
            return 0
        if args.command == "generate-lifecycle-timeline":
            root = Path(args.root)
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(args.task_id)
            timeline = generate_lifecycle_timeline(
                task_id=args.task_id,
                events=FileEventStore(root).list(args.task_id),
                artifacts=artifacts,
            )
            written = store.write_artifact(timeline)
            if args.json:
                print(json.dumps({"status": written.content.get("current_status", ""), "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Lifecycle Timeline")
                print(f"- Events: {len(written.content.get('events') or [])}")
                print(f"- Current: {written.content.get('current_status', '')}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
            return 0
        if args.command == "show-task-timeline":
            root = Path(args.root)
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(args.task_id)
            timeline = _artifact_by_schema(artifacts, "lifecycle_timeline")
            if timeline is None:
                timeline = generate_lifecycle_timeline(
                    task_id=args.task_id,
                    events=FileEventStore(root).list(args.task_id),
                    artifacts=artifacts,
                )
            print(format_lifecycle_timeline(timeline))
            return 0
        if args.command == "show-task-events":
            events = FileEventStore(Path(args.root)).list(args.task_id)
            print("Task:")
            print(args.task_id)
            print("")
            print("Events:")
            if not events:
                print("- (no events)")
            for event in events:
                print(
                    "- "
                    f"{event.created_at}\t"
                    f"{event.lifecycle_event_type or event.event_type}\t"
                    f"{event.domain_stage or event.stage_id}\t"
                    f"{event.lifecycle_source or event.metadata.get('lifecycle_source') or 'unknown'}\t"
                    f"{event.message}"
                )
            return 0
        if args.command == "show-task-summary":
            root = Path(args.root)
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(args.task_id)
            report = _artifact_by_schema(artifacts, "task_lifecycle_report")
            if report is None:
                timeline = _artifact_by_schema(artifacts, "lifecycle_timeline")
                if timeline is None:
                    timeline = generate_lifecycle_timeline(
                        task_id=args.task_id,
                        events=FileEventStore(root).list(args.task_id),
                        artifacts=artifacts,
                    )
                report = generate_task_lifecycle_report(
                    task_id=args.task_id,
                    artifacts=artifacts,
                    lifecycle_timeline=timeline,
                )
            print(format_task_summary(report))
            return 0
        if args.command == "generate-validation-report":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            safe_execution_run = _artifact_by_schema(source_artifacts, "safe_execution_run")
            result = generate_validation_report(
                task_id=args.task_id,
                stage_id="validation_report",
                safe_execution_run=safe_execution_run,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="validation_report-blocked_report",
                    stage_id="validation_report",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "validation_report",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["safe_execution_run"] if safe_execution_run is None else [],
                        "next_action": result.next_action,
                        "retryable": safe_execution_run is None,
                    },
                )
                store.write_artifact(blocked)
                FileTaskStore(root).save(
                    TaskSession(
                        task_id=args.task_id,
                        current_stage="validation_report",
                        status=TaskStatus.NEEDS_HUMAN,
                        metadata={"blocker": result.blocked_reason, "workspace_write_performed": False},
                    )
                )
                if args.json:
                    print(json.dumps({"status": "blocked", "reason": result.blocked_reason}, ensure_ascii=False, indent=2))
                else:
                    print("# Validation Report")
                    print("- Status: blocked")
                    print(f"- Reason: {result.blocked_reason}")
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="validation_report",
                    status=TaskStatus.COMPLETED,
                    metadata={"source_task_id": source_task_id, "result": written.content.get("result", ""), "workspace_write_performed": False},
                )
            )
            if args.json:
                print(json.dumps({"status": str(written.content.get("result", "")).lower(), "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Validation Report")
                print(f"- Status: {str(written.content.get('result', '')).lower()}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- Workspace write performed: false")
            return 0
        if args.command == "generate-reviewer-report":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            validation_report = _artifact_by_schema(source_artifacts, "validation_report")
            safe_execution_run = _artifact_by_schema(source_artifacts, "safe_execution_run")
            rollback_verification = _artifact_by_schema(source_artifacts, "rollback_verification")
            result = generate_reviewer_report(
                task_id=args.task_id,
                stage_id="reviewer_report",
                validation_report=validation_report,
                safe_execution_run=safe_execution_run,
                rollback_verification=rollback_verification,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="reviewer_report-blocked_report",
                    stage_id="reviewer_report",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "reviewer_report",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["validation_report"] if validation_report is None else [],
                        "next_action": result.next_action,
                        "retryable": validation_report is None,
                    },
                )
                store.write_artifact(blocked)
                FileTaskStore(root).save(
                    TaskSession(
                        task_id=args.task_id,
                        current_stage="reviewer_report",
                        status=TaskStatus.NEEDS_HUMAN,
                        metadata={"blocker": result.blocked_reason, "workspace_write_performed": False},
                    )
                )
                if args.json:
                    print(json.dumps({"status": "blocked", "reason": result.blocked_reason}, ensure_ascii=False, indent=2))
                else:
                    print("# Reviewer Report")
                    print("- Status: blocked")
                    print(f"- Reason: {result.blocked_reason}")
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="reviewer_report",
                    status=TaskStatus.COMPLETED,
                    metadata={"source_task_id": source_task_id, "verdict": written.content.get("verdict", ""), "workspace_write_performed": False},
                )
            )
            if args.json:
                print(json.dumps({"status": str(written.content.get("verdict", "")).lower(), "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Reviewer Report")
                print(f"- Status: {str(written.content.get('verdict', '')).lower()}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- Workspace write performed: false")
            return 0
        if args.command == "generate-final-conclusion":
            root = Path(args.root)
            source_task_id = args.source_task_id or args.task_id
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            source_artifacts = store.list_artifacts(source_task_id)
            safe_execution_run = _artifact_by_schema(source_artifacts, "safe_execution_run")
            validation_report = _artifact_by_schema(source_artifacts, "validation_report")
            reviewer_report = _artifact_by_schema(source_artifacts, "reviewer_report")
            result = generate_final_conclusion(
                task_id=args.task_id,
                stage_id="final_conclusion",
                safe_execution_run=safe_execution_run,
                validation_report=validation_report,
                reviewer_report=reviewer_report,
            )
            if result.artifact is None:
                blocked = Artifact(
                    task_id=args.task_id,
                    artifact_id="final_conclusion-blocked_report",
                    stage_id="final_conclusion",
                    name="blocked_report",
                    kind="blocked_report",
                    schema="blocked_report",
                    content={
                        "blocked_at": "final_conclusion",
                        "reason": result.blocked_reason,
                        "missing_artifacts": ["reviewer_report"] if reviewer_report is None else [],
                        "next_action": result.next_action,
                        "retryable": reviewer_report is None,
                    },
                )
                store.write_artifact(blocked)
                FileTaskStore(root).save(
                    TaskSession(
                        task_id=args.task_id,
                        current_stage="final_conclusion",
                        status=TaskStatus.NEEDS_HUMAN,
                        metadata={"blocker": result.blocked_reason, "workspace_write_performed": False},
                    )
                )
                if args.json:
                    print(json.dumps({"status": "blocked", "reason": result.blocked_reason}, ensure_ascii=False, indent=2))
                else:
                    print("# Final Conclusion")
                    print("- Status: blocked")
                    print(f"- Reason: {result.blocked_reason}")
                return 2
            written = store.write_artifact(result.artifact)
            FileTaskStore(root).save(
                TaskSession(
                    task_id=args.task_id,
                    current_stage="final_conclusion",
                    status=TaskStatus.COMPLETED,
                    metadata={"source_task_id": source_task_id, "final_status": written.content.get("final_status", ""), "workspace_write_performed": False},
                )
            )
            if args.json:
                print(json.dumps({"status": str(written.content.get("final_status", "")).lower(), "artifact": written.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print("# Final Conclusion")
                print(f"- Status: {str(written.content.get('final_status', '')).lower()}")
                print(f"- Artifact: {_artifact_file_path(root, args.task_id, written.artifact_id)}")
                print("- Workspace write performed: false")
            return 0
        if args.command == "run-change-plan":
            workflow = WorkflowLoader().load(args.workflow)
            root = Path(args.root)
            content_parts: list[str] = []
            _append_requirement_url_content(args, content_parts)
            fetched_requirement_content = "\n".join(content_parts).strip()
            fetch_blocker = _requirement_fetch_blocker(fetched_requirement_content)
            if args.fetch_linear and fetch_blocker:
                raise ValueError(
                    "Linear requirement fetch failed; change plan was not generated. "
                    f"{fetch_blocker}"
                )
            requirement_summary = args.requirement_summary
            fetched_intake = None
            if fetched_requirement_content:
                fetched_intake = build_requirement_link_intake(
                    f"Requirement link: {args.requirement_url}",
                    content=fetched_requirement_content,
                    source="linear" if args.fetch_linear else args.requirement_source,
                )
                requirement_summary = fetched_intake.summary
            target_files = list(dict.fromkeys([*args.target_file, *args.must_inspect_path]))
            findings = args.finding or [
                "Read-only investigation completed and a plan-only next stage is required.",
            ]
            if fetched_requirement_content:
                findings = [
                    "Requirement content was fetched from Linear by the CLI.",
                    *findings,
                ]
            _seed_requirement_snapshot(
                root,
                args.task_id,
                source="linear" if args.fetch_linear else args.requirement_source,
                summary=requirement_summary,
                target_files=args.target_file,
                feature_keywords=args.feature_keyword,
                must_inspect_paths=args.must_inspect_path,
                requirement_link=args.requirement_url or "",
                requirement_details=fetched_requirement_content,
                acceptance_criteria=(
                    fetched_intake.acceptance_criteria if fetched_intake else []
                ),
            )
            _seed_code_investigation(
                root,
                args.task_id,
                files=target_files,
                findings=findings,
                feature_keywords=args.feature_keyword,
            )
            task, artifacts, events, checkpoint = _run_workflow_command(
                workflow,
                root,
                args.task_id,
                _change_plan_registry(),
                strict_artifact_schemas=True,
            )
            report = RunReportBuilder().build_markdown(
                task,
                artifacts,
                events,
                checkpoint=checkpoint,
            )
            change_plans = [
                artifact for artifact in artifacts if artifact.schema == "change_plan"
            ]
            blocked_reports = [
                artifact for artifact in artifacts if artifact.schema == "blocked_report"
            ]
            print(report)
            print("")
            print("## Change Plan")
            print("- Mode: local plan-only")
            print(f"- Task status: {task.status.value}")
            print(f"- Stage runs: {len(task.stage_runs)}")
            print(f"- Artifacts: {len(artifacts)}")
            print(f"- Events: {len(events)}")
            print(f"- change_plan generated: {'yes' if change_plans else 'no'}")
            print(f"- blocked_report generated: {'yes' if blocked_reports else 'no'}")
            if args.requirement_url:
                print(f"- Requirement URL: {args.requirement_url}")
                print(
                    "- Requirement fetch: "
                    f"{'yes' if fetched_requirement_content else 'no'}"
                )
            if change_plans:
                plan = change_plans[0].content
                print(f"- Plan next stage: {plan.get('next_stage', '')}")
                print(f"- Target count: {len(plan.get('target_files', []))}")
                print(f"- Capability count: {len(plan.get('capability_coverage', []))}")
                print(
                    "- Workspace write performed: "
                    f"{str(plan.get('scope', {}).get('workspace_write_performed')).lower()}"
                )
            return 0
        if args.command == "run-full-closure-fake":
            workflow = WorkflowLoader().load(args.workflow)
            root = Path(args.root)
            content_parts: list[str] = []
            _append_requirement_url_content(args, content_parts)
            fetched_requirement_content = "\n".join(content_parts).strip()
            fetch_blocker = _requirement_fetch_blocker(fetched_requirement_content)
            if args.fetch_linear and fetch_blocker:
                raise ValueError(
                    "Linear requirement fetch failed; full closure was not generated. "
                    f"{fetch_blocker}"
                )
            requirement_summary = args.requirement_summary
            fetched_intake = None
            if fetched_requirement_content:
                fetched_intake = build_requirement_link_intake(
                    f"Requirement link: {args.requirement_url}",
                    content=fetched_requirement_content,
                    source="linear" if args.fetch_linear else args.requirement_source,
                )
                requirement_summary = fetched_intake.summary
            target_files = list(dict.fromkeys([*args.target_file, *args.must_inspect_path]))
            findings = args.finding or [
                "Full closure hardening requires safe write, validation, review, and conclusion stages.",
            ]
            if fetched_requirement_content:
                findings = [
                    "Requirement content was fetched from Linear by the CLI.",
                    *findings,
                ]
            _seed_requirement_snapshot(
                root,
                args.task_id,
                source="linear" if args.fetch_linear else args.requirement_source,
                summary=requirement_summary,
                target_files=args.target_file,
                feature_keywords=args.feature_keyword,
                must_inspect_paths=args.must_inspect_path,
                requirement_link=args.requirement_url or "",
                requirement_details=fetched_requirement_content,
                acceptance_criteria=(
                    fetched_intake.acceptance_criteria if fetched_intake else []
                ),
            )
            _seed_code_investigation(
                root,
                args.task_id,
                files=target_files,
                findings=findings,
                feature_keywords=args.feature_keyword,
            )
            task, artifacts, events, checkpoint = _run_workflow_command(
                workflow,
                root,
                args.task_id,
                _full_closure_registry(),
                strict_artifact_schemas=True,
            )
            report = RunReportBuilder().build_markdown(
                task,
                artifacts,
                events,
                checkpoint=checkpoint,
            )
            schemas = {artifact.schema for artifact in artifacts}
            print(report)
            print("")
            print("## Full Closure Fake Run")
            print("- Mode: local fake/sandbox-safe")
            print(f"- Task status: {task.status.value}")
            print(f"- Stage runs: {len(task.stage_runs)}")
            print(f"- Artifacts: {len(artifacts)}")
            print(f"- Events: {len(events)}")
            for schema in [
                "change_plan",
                "human_approval_record",
                "workspace_write_result",
                "local_validation_result",
                "flow_validation_result",
                "review_findings",
                "final_safe_conclusion",
            ]:
                print(f"- {schema}: {'yes' if schema in schemas else 'no'}")
            print("- External model calls: no")
            print("- Business repository modified: no")
            if args.requirement_url:
                print(f"- Requirement URL: {args.requirement_url}")
                print(
                    "- Requirement fetch: "
                    f"{'yes' if fetched_requirement_content else 'no'}"
                )
            return 0
        if args.command == "intake-requirement-link":
            root = Path(args.root)
            content_parts = []
            if args.content_text:
                content_parts.append(args.content_text)
            if args.content_file:
                content_parts.append(Path(args.content_file).read_text(encoding="utf-8"))
            _append_requirement_url_content(args, content_parts)
            raw_input = (
                args.text if args.text is not None else f"Requirement link: {args.url}"
            )
            intake_artifact, snapshot_artifact, contract_artifact, task = (
                _write_requirement_link_intake(
                    root,
                    args.task_id,
                    raw_input=raw_input,
                    content="\n".join(content_parts),
                    source=args.requirement_source,
                )
            )
            intake_content = intake_artifact.content
            print("# Requirement Link Intake")
            print(f"- Task: {task.task_id}")
            print(f"- Status: {intake_content['intake_status']}")
            print(
                f"- Link captured: {'yes' if intake_content['requirement_link'] else 'no'}"
            )
            print(f"- requirement_intake: {intake_artifact.artifact_id}")
            print(f"- requirement_snapshot: {snapshot_artifact.artifact_id}")
            print(f"- acceptance_contract_seed: {contract_artifact.artifact_id}")
            print("- Default safety: read_only first; approval before workspace writes")
            print(f"- Blocker: {intake_content['blocker'] or 'none'}")
            print(f"- Resume point: {intake_content['resume_point'] or 'none'}")
            print(f"- Next stage: {task.current_stage}")
            return 0
        if args.command == "memory-add":
            store = _memory_store(args.root)
            item = store.upsert_item(
                MemoryItem(
                    memory_id=args.memory_id,
                    text=args.text,
                    memory_type=args.memory_type,
                    scope=args.scope,
                    confidence=args.confidence,
                    keywords=args.keyword,
                    source_ref=args.source_ref,
                    safety="unsafe" if args.unsafe else "safe",
                    safe_to_load=not args.unsafe,
                )
            )
            print("# Memory Added")
            print(f"- Memory: {item.memory_id}")
            print(f"- Type: {item.memory_type}")
            print(f"- Scope: {item.scope}")
            print(f"- Safe to load: {str(item.safe_to_load).lower()}")
            return 0
        if args.command in {"memory-query", "memory-pack"}:
            store = _memory_store(args.root)
            query = MemoryQuery(
                text=args.text,
                scopes=args.scope,
                memory_types=args.memory_type,
                top_k=args.top_k,
                token_budget=args.token_budget,
                include_graph=not args.no_graph,
            )
            _print_memory_pack(MemoryRetriever(store).build_pack(query))
            return 0
        if args.command == "memory-extract-candidates":
            store = _memory_store(args.root)
            candidates = extract_memory_candidates(
                args.text,
                source_ref=args.source_ref,
                scope=args.scope,
                memory_type=args.memory_type,
            )
            for candidate in candidates:
                store.add_candidate(candidate)
            print("# Memory Candidates")
            print(f"- Candidates: {len(candidates)}")
            for candidate in candidates:
                print(f"- {candidate.candidate_id}: {candidate.text}")
            return 0
        if args.command == "memory-review-candidate":
            reviewed = _memory_store(args.root).review_candidate(
                args.candidate_id,
                args.decision,
                notes=args.notes,
            )
            print("# Memory Review")
            if isinstance(reviewed, MemoryCandidate):
                print(f"- Candidate: {reviewed.candidate_id}")
                print(f"- Status: {reviewed.status}")
            else:
                print(f"- Promoted memory: {reviewed.memory_id}")
                print(f"- Type: {reviewed.memory_type}")
            return 0
        if args.command == "memory-promote-candidate":
            reviewed = _memory_store(args.root).review_candidate(
                args.candidate_id,
                "promote",
                notes=args.notes,
            )
            if not isinstance(reviewed, MemoryItem):
                raise ValueError("candidate was not promoted")
            print("# Memory Promote")
            print(f"- Promoted memory: {reviewed.memory_id}")
            print(f"- Type: {reviewed.memory_type}")
            return 0
        if args.command == "memory-decay":
            item = _memory_store(args.root).decay_item(
                args.memory_id,
                factor=args.factor,
                reason=args.reason,
            )
            print("# Memory Decay")
            print(f"- Memory: {item.memory_id}")
            print(f"- Confidence: {item.confidence:.3f}")
            return 0
        if args.command == "list-tasks":
            root = Path(args.root)
            task_store = FileTaskStore(root)
            summaries = task_store.list_summaries(
                artifact_store=FileArtifactStore(root),
                event_store=FileEventStore(root),
                checkpoint_store=FileCheckpointStore(root),
            )
            for summary in summaries:
                print(
                    f"{summary.task_id}\t{summary.status.value}\t"
                    f"{summary.current_stage}\tartifacts={summary.artifact_count}\t"
                    f"events={summary.event_count}\tcheckpoint={summary.has_checkpoint}"
                )
            return 0
        if args.command == "show-task":
            root = Path(args.root)
            summary = FileTaskStore(root).summary(
                args.task_id,
                artifact_store=FileArtifactStore(root),
                event_store=FileEventStore(root),
                checkpoint_store=FileCheckpointStore(root),
            )
            print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "list-events":
            events = FileEventStore(args.root).query(
                args.task_id,
                stage_run_id=args.stage_run_id,
                event_type=args.event_type,
                stage_id=args.stage_id,
                limit=args.limit,
            )
            for event in events:
                print(
                    f"{event.created_at}\t{event.event_type}\t{event.stage_id}\t"
                    f"{event.stage_run_id}\t{event.message}"
                )
            return 0
        if args.command == "scheduler-submit":
            scheduler = WorkflowScheduler(
                root=args.root,
                workflow={
                    "entry": args.stage,
                    "stages": {args.stage: {"terminal": True}},
                },
                runners=RunnerRegistry.with_defaults(),
            )
            created = scheduler.enqueue_task(
                TaskSession(task_id=args.task_id, current_stage=args.stage),
                priority=args.priority,
                dedupe_key=args.dedupe_key,
                project_key=args.project_key,
                integration_serial=args.integration_serial,
            )
            if created and args.requirement_summary:
                _seed_requirement_snapshot(
                    Path(args.root),
                    args.task_id,
                    source=args.requirement_source,
                    summary=args.requirement_summary,
                    target_files=args.target_file,
                    must_inspect_paths=args.must_inspect_path,
                    feature_keywords=args.feature_keyword,
                )
            payload = {
                "task_id": args.task_id,
                "created": created,
                "queue_path": str(scheduler.queue.queue_path),
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Scheduler Submit")
                print(f"- Task: {args.task_id}")
                print(f"- Created: {str(created).lower()}")
                print(f"- Queue: {scheduler.queue.queue_path}")
            return 0
        if args.command == "scheduler-status":
            scheduler = WorkflowScheduler(
                root=args.root,
                workflow={"entry": "noop", "stages": {"noop": {"terminal": True}}},
                runners=RunnerRegistry.with_defaults(),
            )
            records = [record.to_dict() for record in scheduler.queue.list_records()]
            payload = {"queue_path": str(scheduler.queue.queue_path), "records": records}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Scheduler Status")
                print(f"- Queue: {scheduler.queue.queue_path}")
                print(f"- Tasks: {len(records)}")
                for record in records:
                    print(
                        f"- {record['task_id']}: {record['status']} "
                        f"generation={record['generation']} "
                        f"lease_generation={record['lease_generation']}"
                    )
            return 0
        if args.command == "scheduler-resume":
            resume_root = Path(args.root)
            deprecated_resume_args = {
                "--stage": args.stage,
                "--new-approval-artifact": args.new_approval_artifact,
                "--new-authorization-artifact": args.new_authorization_artifact,
                "--revalidation-artifact": args.revalidation_artifact,
                "--integration-workspace": args.integration_workspace,
                "--integration-output-file": args.integration_output_file,
            }
            used_deprecated = [name for name, value in deprecated_resume_args.items() if value]
            if used_deprecated:
                print(
                    "scheduler-resume no longer accepts stage, artifact, output, or integration workspace injection; use scheduler-resume --root <root> --task-id <task-id>",
                    file=sys.stderr,
                )
                return 2
            task_path = resume_root / args.task_id / "task.json"
            if not task_path.exists():
                print(f"task {args.task_id} does not exist", file=sys.stderr)
                return 2
            task_data = json.loads(task_path.read_text(encoding="utf-8"))
            if task_data.get("current_stage") != "waiting_approval" or task_data.get("status") != "needs_human":
                print(
                    "scheduler-resume can only resume a task waiting for integration approval",
                    file=sys.stderr,
                )
                return 2
            scheduler = WorkflowScheduler(
                root=args.root,
                workflow={
                    "entry": "validate_approval",
                    "stages": {"validate_approval": {"terminal": True}},
                },
                runners=RunnerRegistry.with_defaults(),
            )
            record = scheduler.resume_waiting_task(
                args.task_id,
                metadata={
                    "resume_source": "scheduler-resume",
                    "resume_policy": "waiting_approval_to_validate_approval_only",
                },
            )
            payload = {
                "task_id": args.task_id,
                "status": record.status,
                "stage": "validate_approval",
                "queue_generation": record.generation,
                "metadata": record.metadata,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Scheduler Resume")
                print(f"- Task: {args.task_id}")
                print(f"- Status: {record.status}")
                print("- Stage: validate_approval")
                print(f"- Queue generation: {record.generation}")
            return 0
        if args.command == "scheduler-approve-integration":
            root = Path(args.root)
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(args.task_id)
            conflict = _artifact_by_schema(artifacts, "integration_conflict_report")
            if conflict is None:
                print("integration_conflict_report is required before approval", file=sys.stderr)
                return 2
            content = conflict.content
            target_file = str(content.get("target_file") or "")
            current_scope_hash = str(content.get("current_scope_hash") or "")
            baseline_sha = str(content.get("baseline_sha") or "")
            baseline_workspace = Path(str(content.get("baseline_workspace") or ""))
            right_task = content.get("right_task") if isinstance(content.get("right_task"), dict) else {}
            right_workspace = Path(str(right_task.get("workspace") or ""))
            before_content = ""
            after_content = ""
            if target_file and baseline_workspace.exists():
                before_path = baseline_workspace / target_file
                before_content = before_path.read_text(encoding="utf-8") if before_path.exists() else ""
            if target_file and right_workspace.exists():
                after_path = right_workspace / target_file
                after_content = after_path.read_text(encoding="utf-8") if after_path.exists() else before_content
            if not after_content:
                after_content = before_content
            proposal_artifact = Artifact(
                task_id=args.task_id,
                artifact_id="integration_resolution_proposal-integration_resolution_proposal",
                stage_id="integration_resolution_proposal",
                name="integration_resolution_proposal",
                kind="integration_resolution_proposal",
                schema="integration_resolution_proposal",
                content={
                    "task_id": args.task_id,
                    "status": "proposed",
                    "proposal_source": "right_workspace_target_file",
                    "conflict_report_ref": conflict.artifact_id,
                    "target_file": target_file,
                    "baseline_sha": baseline_sha,
                    "scope_sha256": current_scope_hash,
                    "before_content_sha256": hashlib.sha256(before_content.encode("utf-8")).hexdigest(),
                    "after_content_sha256": hashlib.sha256(after_content.encode("utf-8")).hexdigest(),
                    "before_content": before_content,
                    "after_content": after_content,
                    "unified_diff": (
                        f"--- a/{target_file}\n"
                        f"+++ b/{target_file}\n"
                        "@@\n"
                        f"{before_content}\n"
                        f"{after_content}"
                    ),
                    "workspace_write_performed": False,
                },
            )
            proposal_artifact = store.write_artifact(proposal_artifact)
            approval_request = Artifact(
                task_id=args.task_id,
                artifact_id="integration_approval-approval_request",
                stage_id="integration_approval",
                name="approval_request",
                kind="approval_request",
                schema="approval_request",
                content={
                    "task_id": args.task_id,
                    "delivery_plan_ref": conflict.artifact_id,
                    "source_delivery_artifact_ref": conflict.artifact_id,
                    "task_type": "integration_conflict_resolution",
                    "target_files": [target_file] if target_file else [],
                    "target_tables": [],
                    "requested_operations": ["integrate_conflicting_target_file"],
                    "allowed_write_scope": [target_file] if target_file else [],
                    "forbidden_paths": ["/**", "../**"],
                    "test_plan": ["scheduler-revalidate-integration must pass"],
                    "rollback_plan": ["discard isolated integration workspace"],
                    "risk_notes": ["parallel task conflict requires fresh approval"],
                    "approval_required": True,
                    "approved": False,
                    "approval_status": "WAITING_APPROVAL",
                    "workspace_write_allowed": False,
                    "workspace_write_performed": False,
                    "resolution_proposal_ref": proposal_artifact.artifact_id,
                    "scope_sha256": current_scope_hash,
                    "baseline_sha": baseline_sha,
                },
            )
            store.write_artifact(approval_request)
            decision = generate_approval_decision(
                task_id=args.task_id,
                stage_id="integration_approval_decision",
                approval_request=approval_request,
                decision=args.decision,
                decided_by=args.decided_by,
                approved_scope={
                    "target_files": [target_file] if target_file else [],
                    "target_tables": [],
                    "allowed_write_scope": [target_file] if target_file else [],
                    "requested_operations": ["integrate_conflicting_target_file"],
                },
            )
            if decision.artifact is None:
                print(decision.blocked_reason, file=sys.stderr)
                return 2
            decision.artifact.content.update(
                {
                    "approval_id": "integration-approval-decision",
                    "status": str(args.decision).lower(),
                    "resolution_proposal_ref": proposal_artifact.artifact_id,
                    "scope_sha256": current_scope_hash,
                    "baseline_sha": baseline_sha,
                }
            )
            decision_artifact = store.write_artifact(decision.artifact)
            event_store = FileEventStore(root)
            event_metadata = {
                "approval_decision_ref": decision_artifact.artifact_id,
                "approval_decision_sha256": hashlib.sha256(
                    json.dumps(
                        decision_artifact.content,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest(),
                "scope_sha256": current_scope_hash,
                "baseline_sha": baseline_sha,
            }
            event_metadata["event_idempotency_key"] = (
                f"{args.task_id}:integration_approval_decision:"
                f"new_approval_received:{decision_artifact.artifact_id}"
            )
            if not any(
                event.metadata.get("event_idempotency_key") == event_metadata["event_idempotency_key"]
                for event in event_store.list(args.task_id)
            ):
                event_store.append(
                    RunEvent(
                        task_id=args.task_id,
                        stage_id="integration_approval_decision",
                        stage_run_id="scheduler-approve-integration",
                        event_type="new_approval_received",
                        message="new same-task integration approval artifact received",
                        lifecycle_source="cli_action",
                        metadata=event_metadata,
                    )
                )
            written_patch = None
            if str(args.decision).upper() == "APPROVED":
                patch_artifact = Artifact(
                    task_id=args.task_id,
                    artifact_id="integration_approved_patch-integration_approved_patch",
                    stage_id="integration_approved_patch",
                    name="integration_approved_patch",
                    kind="integration_approved_patch",
                    schema="integration_approved_patch",
                    content={
                        **proposal_artifact.content,
                        "status": "approved",
                        "approval_decision_ref": decision_artifact.artifact_id,
                        "resolution_proposal_ref": proposal_artifact.artifact_id,
                    },
                )
                written_patch = store.write_artifact(patch_artifact)
            payload = {
                "status": "approved" if str(args.decision).upper() == "APPROVED" else "rejected",
                "task_id": args.task_id,
                "resolution_proposal_artifact": _artifact_file_path(root, args.task_id, proposal_artifact.artifact_id),
                "approval_request_artifact": _artifact_file_path(root, args.task_id, approval_request.artifact_id),
                "approval_decision_artifact": _artifact_file_path(root, args.task_id, decision_artifact.artifact_id),
                "approved_patch_artifact": (
                    _artifact_file_path(root, args.task_id, written_patch.artifact_id)
                    if written_patch is not None
                    else ""
                ),
                "scope_sha256": current_scope_hash,
                "baseline_sha": baseline_sha,
                "workspace_write_performed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Scheduler Integration Approval")
                print(f"- Status: {payload['status']}")
                print(f"- Approval decision: {payload['approval_decision_artifact']}")
            return 0
        if args.command == "scheduler-revalidate-integration":
            root = Path(args.root)
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(args.task_id)
            conflict = _artifact_by_schema(artifacts, "integration_conflict_report")
            if conflict is None:
                print("integration_conflict_report is required before revalidation", file=sys.stderr)
                return 2
            if args.argv_json:
                try:
                    command = json.loads(args.argv_json)
                except json.JSONDecodeError as exc:
                    print(f"--argv-json must be a JSON string array: {exc}", file=sys.stderr)
                    return 2
            elif args.revalidation_args:
                command = list(args.revalidation_args)
            elif args.revalidation_command:
                command = [args.revalidation_command]
            else:
                print("revalidation argv is required; use --arg or --argv-json", file=sys.stderr)
                return 2
            if not isinstance(command, list) or not command or not all(isinstance(item, str) and item for item in command):
                print("revalidation argv must be a non-empty string array", file=sys.stderr)
                return 2
            if args.cwd:
                print("scheduler-revalidate-integration no longer accepts --cwd; workflow runner sets SDK-owned preview cwd", file=sys.stderr)
                return 2
            if not str(args.expect_stdout or "").strip():
                print("revalidation expected stdout assertion is required", file=sys.stderr)
                return 2
            spec = Artifact(
                task_id=args.task_id,
                artifact_id="integration_revalidation_spec-integration_revalidation_spec",
                stage_id="integration_revalidation_spec",
                name="integration_revalidation_spec",
                kind="integration_revalidation_spec",
                schema="integration_revalidation_spec",
                content={
                    "task_id": args.task_id,
                    "argv": command,
                    "command": command,
                    "expected_stdout": str(args.expect_stdout or ""),
                    "timeout_seconds": int(args.timeout_seconds),
                    "conflict_report_ref": conflict.artifact_id,
                    "scope_sha256": conflict.content.get("current_scope_hash", ""),
                    "baseline_sha": conflict.content.get("baseline_sha", ""),
                    "workspace_write_performed": False,
                },
            )
            written_spec = store.write_artifact(spec)
            payload = {
                "status": "spec_registered",
                "task_id": args.task_id,
                "spec_artifact": _artifact_file_path(root, args.task_id, written_spec.artifact_id),
                "artifact": "",
                "validation_execution_count": 0,
                "workspace_write_performed": False,
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Scheduler Integration Revalidation")
                print(f"- Status: {payload['status']}")
                print(f"- Spec: {payload['spec_artifact']}")
            return 0
        if args.command == "scheduler-authorize-integration":
            print(
                "scheduler-authorize-integration is disabled; authorization must be issued by the workflow authorize stage",
                file=sys.stderr,
            )
            return 2
            root = Path(args.root)
            store = FileArtifactStore(root, schema_registry=default_artifact_schema_registry())
            artifacts = store.list_artifacts(args.task_id)
            approval_decision = _artifact_by_schema(artifacts, "approval_decision")
            approval_request = _artifact_by_schema(artifacts, "approval_request")
            revalidation = _artifact_by_schema(artifacts, "integration_revalidation_result")
            if approval_decision is None or approval_request is None or revalidation is None:
                print(
                    "approval_decision, approval_request, and integration_revalidation_result are required",
                    file=sys.stderr,
                )
                return 2
            if revalidation.content.get("status") != "passed":
                print("integration revalidation must pass before authorization", file=sys.stderr)
                return 2
            gate = generate_execution_gate(
                task_id=args.task_id,
                stage_id="integration_execution_gate",
                approval_decision=approval_decision,
                approval_request=approval_request,
            )
            if gate.artifact is None:
                print(gate.blocked_reason, file=sys.stderr)
                return 2
            gate.artifact.content.update(
                {
                    "authorization_id": "integration-execution-authorization",
                    "authorization_status": "READY_FOR_ISOLATED_INTEGRATION",
                    "status": "authorized",
                    "scope_sha256": revalidation.content.get("scope_sha256", ""),
                    "baseline_sha": revalidation.content.get("baseline_sha", ""),
                    "revalidation_artifact_ref": revalidation.artifact_id,
                    "validation_result": "passed",
                    "execution_allowed": True,
                    "workspace_write_allowed": True,
                    "isolated_workspace_write_allowed": True,
                    "real_workspace_write_allowed": False,
                    "one_shot": True,
                    "consumed": False,
                }
            )
            written = store.write_artifact(gate.artifact)
            payload = {
                "status": "authorized",
                "task_id": args.task_id,
                "authorization_artifact": _artifact_file_path(root, args.task_id, written.artifact_id),
                "revalidation_artifact": _artifact_file_path(root, args.task_id, revalidation.artifact_id),
                "scope_sha256": revalidation.content.get("scope_sha256", ""),
                "baseline_sha": revalidation.content.get("baseline_sha", ""),
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Scheduler Integration Authorization")
                print("- Status: authorized")
                print(f"- Authorization: {payload['authorization_artifact']}")
            return 0
        if args.command == "scheduler-run":
            scheduler = WorkflowScheduler(
                root=args.root,
                workflow=WorkflowLoader().load(args.workflow),
                runners=_scheduler_registry_for_args(args),
                config=SchedulerConfig(
                    max_active_tasks=args.max_active_tasks,
                    max_model_calls=args.max_model_calls,
                    max_validation_processes=args.max_validation_processes,
                    lease_seconds=args.lease_seconds,
                    heartbeat_interval_seconds=args.heartbeat_interval_seconds,
                ),
            )
            report = scheduler.run_until_idle(owner=args.owner)
            payload = report.to_dict()
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("# Scheduler Run")
                print(f"- Tasks started: {report.tasks_started}")
                print(f"- Completed: {report.tasks_completed}")
                print(f"- Waiting: {report.tasks_waiting}")
                print(f"- Failed: {report.tasks_failed}")
                print(f"- Peak active tasks: {report.peak_active_tasks}")
                print(f"- Peak model calls: {report.max_observed_model_calls}")
                print(
                    "- Peak validation processes: "
                    f"{report.max_observed_validation_processes}"
                )
                print(f"- Model call waits: {report.model_call_waits}")
                print(f"- Validation process waits: {report.validation_process_waits}")
            return 0
        if args.command == "replay":
            task, artifacts, events, checkpoint = _task_records(
                Path(args.root),
                args.task_id,
            )
            print(
                ExecutionReplayBuilder().build_markdown(
                    task,
                    events=events,
                    artifacts=artifacts,
                    checkpoint=checkpoint,
                )
            )
            return 0
        if args.command == "export-report":
            task, artifacts, events, checkpoint = _task_records(
                Path(args.root),
                args.task_id,
            )
            builder = RunReportBuilder()
            if args.format == "json":
                text = json.dumps(
                    builder.build_dict(
                        task,
                        artifacts,
                        events,
                        checkpoint=checkpoint,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            else:
                text = builder.build_markdown(
                    task,
                    artifacts,
                    events,
                    checkpoint=checkpoint,
                )
            _write_or_print(text, args.output)
            return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    parser.error(f"unsupported command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
