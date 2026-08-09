from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from agent_workflow_sdk.execution_policy import (
    SafeProjectPolicy,
    default_policy_for_profile,
    evaluate_workspace_write_policy,
)
from agent_workflow_sdk.requirement_intake import extract_requirement_link
from agent_workflow_sdk.workspace import (
    WorktreeCleanupPlan,
    WorktreeManager,
    WorktreeSession,
    WriteIsolationPolicy,
)


READONLY_STAGES = {"none", "read_only", "change_plan", "human_approval"}
WRITE_STAGES = {"workspace_write", "local_validation"}
WORKTREE_ACTIONS = {
    "none",
    "create_new_worktree",
    "reuse_existing_worktree",
    "create_new_attempt",
    "block",
}


@dataclass(slots=True)
class WorkspaceProfile:
    workspace_id: str
    root: str
    project_id: str = ""
    aliases: list[str] = field(default_factory=list)
    requirement_hosts: list[str] = field(default_factory=list)
    requirement_path_prefixes: list[str] = field(default_factory=list)
    safe_project_policy: SafeProjectPolicy | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "root": self.root,
            "project_id": self.project_id,
            "aliases": list(self.aliases),
            "requirement_hosts": list(self.requirement_hosts),
            "requirement_path_prefixes": list(self.requirement_path_prefixes),
            "safe_project_policy": (
                self.safe_project_policy.to_dict() if self.safe_project_policy else {}
            ),
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkspaceProfile":
        return cls(
            workspace_id=data["workspace_id"],
            root=data["root"],
            project_id=data.get("project_id", ""),
            aliases=list(data.get("aliases", [])),
            requirement_hosts=list(data.get("requirement_hosts", [])),
            requirement_path_prefixes=list(data.get("requirement_path_prefixes", [])),
            safe_project_policy=(
                SafeProjectPolicy.from_dict(data["safe_project_policy"])
                if isinstance(data.get("safe_project_policy"), dict)
                and data.get("safe_project_policy")
                else None
            ),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class ProjectProfile:
    project_id: str
    name: str = ""
    workspaces: list[WorkspaceProfile] = field(default_factory=list)
    requirement_hosts: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    safe_project_policy: SafeProjectPolicy | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "name": self.name,
            "workspaces": [workspace.to_dict() for workspace in self.workspaces],
            "requirement_hosts": list(self.requirement_hosts),
            "aliases": list(self.aliases),
            "safe_project_policy": (
                self.safe_project_policy.to_dict() if self.safe_project_policy else {}
            ),
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProjectProfile":
        return cls(
            project_id=data["project_id"],
            name=data.get("name", ""),
            workspaces=[
                WorkspaceProfile.from_dict(item) for item in data.get("workspaces", [])
            ],
            requirement_hosts=list(data.get("requirement_hosts", [])),
            aliases=list(data.get("aliases", [])),
            safe_project_policy=(
                SafeProjectPolicy.from_dict(data["safe_project_policy"])
                if isinstance(data.get("safe_project_policy"), dict)
                and data.get("safe_project_policy")
                else None
            ),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class RequirementLink:
    raw_input: str
    url: str
    host: str
    path: str
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_input": self.raw_input,
            "url": self.url,
            "host": self.host,
            "path": self.path,
            "fingerprint": self.fingerprint,
        }

    @classmethod
    def from_input(cls, raw_input: str) -> "RequirementLink":
        url = extract_requirement_link(raw_input)
        parsed = urlparse(url)
        fingerprint = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16] if url else ""
        return cls(
            raw_input=raw_input,
            url=url,
            host=parsed.netloc.lower(),
            path=parsed.path or "/",
            fingerprint=fingerprint,
        )


@dataclass(slots=True)
class TaskIdentity:
    task_id: str
    requirement_fingerprint: str
    attempt: int = 1
    mode: str = "new_task"
    previous_task_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "requirement_fingerprint": self.requirement_fingerprint,
            "attempt": self.attempt,
            "mode": self.mode,
            "previous_task_id": self.previous_task_id,
        }


@dataclass(slots=True)
class WorktreeDecision:
    action: str
    task_id: str
    blocker: str = ""
    resume_point: str = ""
    reason: str = ""
    session: WorktreeSession | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "task_id": self.task_id,
            "blocker": self.blocker,
            "resume_point": self.resume_point,
            "reason": self.reason,
            "session": self.session.to_dict() if self.session else {},
        }


@dataclass(slots=True)
class ResolverDecision:
    ok: bool
    blocker: str = ""
    resume_point: str = ""
    requirement: RequirementLink | None = None
    project: ProjectProfile | None = None
    workspace: WorkspaceProfile | None = None
    task: TaskIdentity | None = None
    worktree_decision: WorktreeDecision | None = None
    worktree_session: WorktreeSession | None = None
    worktree_action: str = "none"
    safe_project_policy: SafeProjectPolicy | None = None
    policy_decision: dict[str, Any] = field(default_factory=dict)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "blocker": self.blocker,
            "resume_point": self.resume_point,
            "requirement": self.requirement.to_dict() if self.requirement else {},
            "project": self.project.to_dict() if self.project else {},
            "workspace": self.workspace.to_dict() if self.workspace else {},
            "task": self.task.to_dict() if self.task else {},
            "worktree_decision": (
                self.worktree_decision.to_dict() if self.worktree_decision else {}
            ),
            "worktree_session": (
                self.worktree_session.to_dict() if self.worktree_session else {}
            ),
            "worktree_action": self.worktree_action,
            "safe_project_policy": (
                self.safe_project_policy.to_dict() if self.safe_project_policy else {}
            ),
            "policy_decision": self.policy_decision,
            "message": self.message,
        }


class FileProjectRegistry:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> list[ProjectProfile]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        projects = data.get("projects", data if isinstance(data, list) else [])
        return [ProjectProfile.from_dict(item) for item in projects]

    def save(self, projects: list[ProjectProfile]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                {"projects": [project.to_dict() for project in projects]},
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def bind(self, project: ProjectProfile) -> None:
        projects = [item for item in self.load() if item.project_id != project.project_id]
        projects.append(project)
        self.save(sorted(projects, key=lambda item: item.project_id))


class FileWorktreeSessionStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def save(self, session: WorktreeSession) -> WorktreeSession:
        self.root.mkdir(parents=True, exist_ok=True)
        self._path(session.task_id).write_text(
            json.dumps(session.to_dict(), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return session

    def load(self, task_id: str) -> WorktreeSession:
        data = json.loads(self._path(task_id).read_text(encoding="utf-8"))
        return _worktree_session_from_dict(data)

    def exists(self, task_id: str) -> bool:
        return self._path(task_id).exists()

    def load_existing(self, task_id: str) -> WorktreeSession | None:
        return self.load(task_id) if self.exists(task_id) else None

    def _path(self, task_id: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in task_id)
        return self.root / f"{safe}.json"


class WorktreeSessionResolver:
    def __init__(
        self,
        *,
        policy: WriteIsolationPolicy | None = None,
        store: FileWorktreeSessionStore | None = None,
    ) -> None:
        self.policy = policy or WriteIsolationPolicy()
        self.store = store

    def decide(
        self,
        *,
        task: TaskIdentity,
        workspace: WorkspaceProfile,
        sandbox: str,
        existing_session: WorktreeSession | None = None,
        new_attempt: bool = False,
    ) -> WorktreeDecision:
        if sandbox in READONLY_STAGES:
            return WorktreeDecision(
                action="none",
                task_id=task.task_id,
                reason="readonly stage does not create or reuse a worktree",
            )
        if sandbox not in WRITE_STAGES:
            return WorktreeDecision(
                action="block",
                task_id=task.task_id,
                blocker="UNSUPPORTED_SANDBOX",
                resume_point="choose_readonly_or_write_sandbox",
            )
        stored_session = self.store.load_existing(task.task_id) if self.store else None
        session = existing_session or stored_session
        if session and not new_attempt:
            return self._reuse_decision(task, workspace, session)
        manager = WorktreeManager(workspace.root, self.policy)
        status = manager.prepare(task.task_id)
        if not status.ok:
            return WorktreeDecision(
                action="block",
                task_id=task.task_id,
                blocker=status.blocker,
                resume_point=_resume_point_for_worktree_blocker(status.blocker),
                reason=status.message,
            )
        session = manager.session_from_status(task.task_id, status)
        if self.store:
            self.store.save(session)
        return WorktreeDecision(
            action="create_new_attempt" if new_attempt else "create_new_worktree",
            task_id=task.task_id,
            session=session,
            reason="created isolated task worktree",
        )

    def _reuse_decision(
        self,
        task: TaskIdentity,
        workspace: WorkspaceProfile,
        session: WorktreeSession,
    ) -> WorktreeDecision:
        if session.base_workspace != workspace.root:
            return WorktreeDecision(
                action="block",
                task_id=task.task_id,
                blocker="WORKTREE_SESSION_INCONSISTENT",
                resume_point="resolve_task_workspace_session_mismatch",
                reason="stored session belongs to a different workspace",
            )
        if not session.branch.startswith(f"{self.policy.branch_prefix}/"):
            return WorktreeDecision(
                action="block",
                task_id=task.task_id,
                blocker="BRANCH_OWNERSHIP_UNKNOWN",
                resume_point="confirm_branch_ownership_before_reuse",
                reason="stored branch is not owned by the configured task prefix",
            )
        if not Path(session.worktree_path).is_dir():
            return WorktreeDecision(
                action="block",
                task_id=task.task_id,
                blocker="WORKTREE_NOT_FOUND",
                resume_point="repair_or_recreate_missing_worktree",
                reason="stored worktree path is missing",
            )
        return WorktreeDecision(
            action="reuse_existing_worktree",
            task_id=task.task_id,
            session=session,
            reason="same task resumes existing worktree session",
        )


class ProjectWorkspaceResolver:
    def __init__(
        self,
        projects: list[ProjectProfile],
        *,
        worktree_policy: WriteIsolationPolicy | None = None,
        worktree_session_store: FileWorktreeSessionStore | None = None,
    ) -> None:
        self.projects = projects
        self.worktree_policy = worktree_policy or WriteIsolationPolicy()
        self.worktree_session_resolver = WorktreeSessionResolver(
            policy=self.worktree_policy,
            store=worktree_session_store,
        )

    def resolve(
        self,
        raw_input: str,
        *,
        sandbox: str = "read_only",
        requirement_content: str | None = None,
        existing_tasks: list[TaskIdentity] | None = None,
        existing_sessions: dict[str, WorktreeSession] | None = None,
        new_attempt: bool = False,
    ) -> ResolverDecision:
        requirement = RequirementLink.from_input(raw_input)
        if not requirement.url:
            return ResolverDecision(
                False,
                blocker="REQUIREMENT_LINK_MISSING",
                resume_point="provide_requirement_link",
                requirement=requirement,
            )
        if requirement_content is not None and not _requirement_content_sufficient(
            requirement_content
        ):
            return ResolverDecision(
                False,
                blocker="REQUIREMENT_CONTENT_INSUFFICIENT",
                resume_point="provide_goal_scope_and_acceptance_summary",
                requirement=requirement,
                message="requirement link content lacks goal, scope, or acceptance signals",
            )
        workspace_decision = self._resolve_workspace(requirement)
        if not workspace_decision.ok:
            workspace_decision.requirement = requirement
            return workspace_decision
        task = resolve_task_identity(
            requirement,
            existing_tasks=existing_tasks or [],
            new_attempt=new_attempt,
        )
        decision = ResolverDecision(
            True,
            requirement=requirement,
            project=workspace_decision.project,
            workspace=workspace_decision.workspace,
            task=task,
            worktree_action="none",
            safe_project_policy=_policy_for_workspace(
                workspace_decision.project,
                workspace_decision.workspace,
            ),
        )
        if sandbox in READONLY_STAGES:
            decision.worktree_decision = WorktreeDecision(
                action="none",
                task_id=task.task_id,
                reason="readonly stage does not create or reuse a worktree",
            )
            decision.message = "readonly stage does not create or reuse a worktree"
            return decision
        policy_decision = evaluate_workspace_write_policy(
            decision.safe_project_policy
            or default_policy_for_profile("", workspace_root=decision.workspace.root),
            target_files=[],
            approved=True,
            mode="dry_run",
        )
        decision.policy_decision = policy_decision.to_dict()
        if not policy_decision.allowed:
            decision.ok = False
            decision.blocker = policy_decision.blocker
            decision.resume_point = policy_decision.resume_point
            decision.message = policy_decision.reason
            decision.worktree_decision = WorktreeDecision(
                action="block",
                task_id=task.task_id,
                blocker=policy_decision.blocker,
                resume_point=policy_decision.resume_point,
                reason=policy_decision.reason,
            )
            decision.worktree_action = "block"
            return decision
        worktree_decision = self.worktree_session_resolver.decide(
            task=task,
            workspace=decision.workspace,
            sandbox=sandbox,
            existing_session=(existing_sessions or {}).get(task.task_id),
            new_attempt=new_attempt,
        )
        decision.worktree_decision = worktree_decision
        decision.worktree_action = worktree_decision.action
        decision.worktree_session = worktree_decision.session
        if worktree_decision.blocker:
            decision.ok = False
            decision.blocker = worktree_decision.blocker
            decision.resume_point = worktree_decision.resume_point
            decision.message = worktree_decision.reason
            return decision
        return decision

    def _resolve_workspace(self, requirement: RequirementLink) -> ResolverDecision:
        matches: list[tuple[ProjectProfile, WorkspaceProfile]] = []
        for project in self.projects:
            for workspace in project.workspaces:
                if _workspace_matches_requirement(project, workspace, requirement):
                    matches.append((project, workspace))
        if not matches:
            return ResolverDecision(
                False,
                blocker="WORKSPACE_UNRESOLVED",
                resume_point="bind_requirement_link_to_project_workspace",
            )
        if len(matches) > 1:
            return ResolverDecision(
                False,
                blocker="WORKSPACE_AMBIGUOUS",
                resume_point="choose_project_workspace_binding",
            )
        project, workspace = matches[0]
        if not Path(workspace.root).is_dir():
            return ResolverDecision(
                False,
                blocker="PROFILE_VALIDATION_FAILED",
                resume_point="repair_project_workspace_binding",
                project=project,
                workspace=workspace,
                safe_project_policy=_policy_for_workspace(project, workspace),
                message="workspace root does not exist or is not a directory",
            )
        return ResolverDecision(
            True,
            project=project,
            workspace=workspace,
            safe_project_policy=_policy_for_workspace(project, workspace),
        )


def _policy_for_workspace(
    project: ProjectProfile | None,
    workspace: WorkspaceProfile | None,
) -> SafeProjectPolicy:
    if workspace and workspace.safe_project_policy:
        return workspace.safe_project_policy
    if project and project.safe_project_policy:
        return project.safe_project_policy
    return default_policy_for_profile(
        project.project_id if project else "",
        workspace_profile=workspace.workspace_id if workspace else "",
        workspace_root=workspace.root if workspace else "",
    )


def resolve_task_identity(
    requirement: RequirementLink,
    *,
    existing_tasks: list[TaskIdentity],
    new_attempt: bool = False,
) -> TaskIdentity:
    matching = [
        task for task in existing_tasks if task.requirement_fingerprint == requirement.fingerprint
    ]
    if matching and not new_attempt:
        current = sorted(matching, key=lambda task: task.attempt)[-1]
        return TaskIdentity(
            task_id=current.task_id,
            requirement_fingerprint=requirement.fingerprint,
            attempt=current.attempt,
            mode="resume_existing_task",
            previous_task_id=current.previous_task_id,
        )
    attempt = (max((task.attempt for task in matching), default=0) + 1) if new_attempt else 1
    suffix = f"-attempt-{attempt}" if attempt > 1 else ""
    task_id = f"req-{requirement.fingerprint}{suffix}"
    return TaskIdentity(
        task_id=task_id,
        requirement_fingerprint=requirement.fingerprint,
        attempt=attempt,
        mode="new_attempt" if matching and new_attempt else "new_task",
        previous_task_id=(matching[-1].task_id if matching else ""),
    )


def _workspace_matches_requirement(
    project: ProjectProfile,
    workspace: WorkspaceProfile,
    requirement: RequirementLink,
) -> bool:
    hosts = {host.lower() for host in project.requirement_hosts}
    hosts.update(host.lower() for host in workspace.requirement_hosts)
    if requirement.host not in hosts:
        return False
    prefixes = workspace.requirement_path_prefixes
    if not prefixes:
        return True
    return any(requirement.path.startswith(prefix) for prefix in prefixes)


def _worktree_session_from_dict(data: dict[str, Any]) -> WorktreeSession:
    cleanup = data.get("cleanup_plan") or {}
    return WorktreeSession(
        task_id=data["task_id"],
        branch=data["branch"],
        worktree_path=data["worktree_path"],
        base_workspace=data["base_workspace"],
        base_head=data.get("base_head", ""),
        cleanup_plan=WorktreeCleanupPlan(
            cleanup.get("worktree_path", data.get("worktree_path", "")),
            cleanup.get("branch", data.get("branch", "")),
            bool(cleanup.get("requires_approval", True)),
            bool(cleanup.get("destructive", True)),
        ),
    )


def _resume_point_for_worktree_blocker(blocker: str) -> str:
    return {
        "NON_GIT_WORKSPACE": "bind_requirement_to_git_workspace",
        "DIRTY_BASE_WORKTREE": "clean_or_confirm_dirty_base_before_worktree",
        "WORKTREE_COLLISION": "choose_new_attempt_or_cleanup_existing_worktree",
        "BRANCH_COLLISION": "choose_new_attempt_or_confirm_branch_ownership",
        "WORKTREE_NOT_FOUND": "repair_or_recreate_missing_worktree",
        "BRANCH_OWNERSHIP_UNKNOWN": "confirm_branch_ownership_before_reuse",
        "WORKTREE_SESSION_INCONSISTENT": "resolve_task_workspace_session_mismatch",
    }.get(blocker, "resolve_worktree_decision_blocker")


def _requirement_content_sufficient(content: str) -> bool:
    lowered = content.lower()
    signals = [
        "goal",
        "scope",
        "acceptance",
        "must",
        "目标",
        "范围",
        "验收",
        "必须",
    ]
    return sum(1 for signal in signals if signal in lowered) >= 2
