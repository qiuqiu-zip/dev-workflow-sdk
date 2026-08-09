from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_workflow_sdk.tools.git import GitToolProvider, task_branch_name


WRITE_SANDBOXES = {"workspace_write", "local_validation"}


@dataclass(slots=True)
class WorktreeStatus:
    ok: bool
    blocker: str = ""
    repo_root: str = ""
    base_branch: str = ""
    base_head: str = ""
    branch: str = ""
    worktree_path: str = ""
    changed_files: list[str] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "blocker": self.blocker,
            "repo_root": self.repo_root,
            "base_branch": self.base_branch,
            "base_head": self.base_head,
            "branch": self.branch,
            "worktree_path": self.worktree_path,
            "changed_files": list(self.changed_files),
            "message": self.message,
        }


@dataclass(slots=True)
class WorktreeCleanupPlan:
    worktree_path: str
    branch: str
    requires_approval: bool = True
    destructive: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "worktree_path": self.worktree_path,
            "branch": self.branch,
            "requires_approval": self.requires_approval,
            "destructive": self.destructive,
            "commands": [
                "git worktree remove <worktree>",
                "git branch -D <branch>",
            ],
        }


@dataclass(slots=True)
class WorktreeSession:
    task_id: str
    branch: str
    worktree_path: str
    base_workspace: str
    base_head: str
    cleanup_plan: WorktreeCleanupPlan

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "branch": self.branch,
            "worktree_path": self.worktree_path,
            "base_workspace": self.base_workspace,
            "base_head": self.base_head,
            "cleanup_plan": self.cleanup_plan.to_dict(),
        }

    def safe_summary(self) -> dict[str, Any]:
        return {
            "branch": self.branch,
            "worktree_active": bool(self.worktree_path),
            "base_head": self.base_head[:12],
            "cleanup_requires_approval": self.cleanup_plan.requires_approval,
        }


@dataclass(slots=True)
class WriteIsolationPolicy:
    enabled: bool = True
    branch_prefix: str = "codex"
    worktree_dir_name: str = ".awf-worktrees"
    block_dirty_base: bool = True
    readonly_sandboxes: set[str] = field(
        default_factory=lambda: {"none", "read_only", "change_plan", "human_approval"}
    )
    write_sandboxes: set[str] = field(default_factory=lambda: set(WRITE_SANDBOXES))

    def needs_worktree(self, stage_config: dict[str, Any]) -> bool:
        sandbox = stage_config.get("sandbox", "read_only")
        if sandbox in self.write_sandboxes:
            return True
        return bool(stage_config.get("requires_workspace_write", False))


class WorktreeManager:
    def __init__(self, base_workspace: str | Path, policy: WriteIsolationPolicy | None = None) -> None:
        self.base_workspace = Path(base_workspace)
        self.policy = policy or WriteIsolationPolicy()
        self.git = GitToolProvider(self.base_workspace)

    def prepare(self, task_id: str) -> WorktreeStatus:
        if not self.base_workspace.is_dir():
            return WorktreeStatus(
                False,
                blocker="NON_GIT_WORKSPACE",
                message="workspace is not a directory",
            )
        repo = self.git.execute("detect_repo")
        if not repo.ok:
            return WorktreeStatus(False, blocker="NON_GIT_WORKSPACE", message=repo.message)
        worktree_path = self._worktree_path(task_id)
        if worktree_path.exists() and any(worktree_path.iterdir()):
            return WorktreeStatus(
                False,
                blocker="WORKTREE_COLLISION",
                repo_root=repo.data.get("repo_root", ""),
                worktree_path=str(worktree_path),
                message="worktree path already exists and is not empty",
            )
        status = self.git.execute("status")
        if not status.ok:
            return WorktreeStatus(False, blocker=status.blocker, message=status.message)
        dirty = list(status.data.get("lines", []))
        if dirty and self.policy.block_dirty_base:
            return WorktreeStatus(
                False,
                blocker="DIRTY_BASE_WORKTREE",
                repo_root=repo.data.get("repo_root", ""),
                changed_files=_status_paths(dirty),
                message="base workspace has uncommitted changes",
            )
        branch = task_branch_name(task_id, self.policy.branch_prefix)
        head = self.git.execute("current_head")
        branch_result = self.git.execute("create_task_branch", branch=branch)
        if not branch_result.ok and branch_result.blocker != "BRANCH_COLLISION":
            return WorktreeStatus(False, blocker=branch_result.blocker, message=branch_result.message)
        if not branch_result.ok:
            return WorktreeStatus(False, blocker="BRANCH_COLLISION", branch=branch)
        worktree_result = self.git.execute(
            "create_worktree",
            branch=branch,
            path=worktree_path,
        )
        if not worktree_result.ok:
            return WorktreeStatus(
                False,
                blocker=(
                    "WORKTREE_COLLISION"
                    if worktree_result.blocker == "WORKTREE_PATH_COLLISION"
                    else worktree_result.blocker
                ),
                branch=branch,
                worktree_path=str(worktree_path),
                message=worktree_result.message,
            )
        return WorktreeStatus(
            True,
            repo_root=repo.data.get("repo_root", ""),
            base_head=(head.data.get("stdout", "").strip() if head.ok else ""),
            branch=branch,
            worktree_path=str(worktree_path),
        )

    def session_from_status(self, task_id: str, status: WorktreeStatus) -> WorktreeSession:
        return WorktreeSession(
            task_id=task_id,
            branch=status.branch,
            worktree_path=status.worktree_path,
            base_workspace=str(self.base_workspace),
            base_head=status.base_head,
            cleanup_plan=WorktreeCleanupPlan(status.worktree_path, status.branch),
        )

    def status(self, session: WorktreeSession) -> WorktreeStatus:
        git = GitToolProvider(session.worktree_path)
        changed = git.execute("changed_files")
        return WorktreeStatus(
            ok=changed.ok,
            blocker=changed.blocker,
            branch=session.branch,
            worktree_path=session.worktree_path,
            base_head=session.base_head,
            changed_files=list(changed.data.get("lines", [])),
            message=changed.message,
        )

    def _worktree_path(self, task_id: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in task_id.lower())
        safe = "-".join(part for part in safe.split("-") if part)[:64] or "task"
        return self.base_workspace / self.policy.worktree_dir_name / safe


class WorkspaceWriteGuard:
    def __init__(self, original_workspace: str | Path) -> None:
        self.original_workspace = Path(original_workspace).resolve()

    def allows(self, path: str | Path, session: WorktreeSession | None) -> bool:
        target = Path(path).resolve()
        if session and _is_relative_to(target, Path(session.worktree_path).resolve()):
            return True
        return not _is_relative_to(target, self.original_workspace)


def _status_paths(lines: list[str]) -> list[str]:
    paths: list[str] = []
    for line in lines:
        value = line[3:] if len(line) > 3 else line
        if " -> " in value:
            value = value.split(" -> ", 1)[1]
        if value:
            paths.append(value)
    return paths


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class GitWorkspace:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def detect(self) -> WorktreeStatus:
        manager = WorktreeManager(self.root, WriteIsolationPolicy(enabled=False))
        repo = manager.git.execute("detect_repo")
        if not repo.ok:
            return WorktreeStatus(False, blocker="NON_GIT_WORKSPACE", message=repo.message)
        branch = manager.git.execute("current_branch")
        head = manager.git.execute("current_head")
        status = manager.git.execute("status")
        return WorktreeStatus(
            ok=True,
            repo_root=repo.data.get("repo_root", ""),
            base_branch=(branch.data.get("stdout", "").strip() if branch.ok else ""),
            base_head=(head.data.get("stdout", "").strip() if head.ok else ""),
            changed_files=list(status.data.get("lines", [])) if status.ok else [],
        )
