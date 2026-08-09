from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_workflow_sdk.tools.local import ToolExecution, ToolPolicy


SAFE_GIT_ACTIONS = {
    "detect_repo",
    "status",
    "current_branch",
    "current_head",
    "list_worktrees",
    "create_task_branch",
    "create_worktree",
    "changed_files",
    "diff_summary",
    "cleanup_plan",
}

FORBIDDEN_GIT_ACTIONS = {
    "fetch",
    "pull",
    "push",
    "commit",
    "reset_hard",
    "clean",
    "remote_api",
    "pr",
    "mr",
    "read_credentials",
}


@dataclass(slots=True)
class GitToolResult:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    blocker: str = ""
    message: str = ""


class GitToolProvider:
    name = "git"

    def __init__(self, cwd: str | Path) -> None:
        self.cwd = Path(cwd)
        self.policy = ToolPolicy(
            allowed_actions=set(SAFE_GIT_ACTIONS),
            forbidden_actions=set(FORBIDDEN_GIT_ACTIONS),
        )

    def execute(self, action: str, **kwargs: Any) -> ToolExecution:
        if action not in SAFE_GIT_ACTIONS:
            return self._blocked(action, "GIT_ACTION_FORBIDDEN")
        handler = getattr(self, f"_action_{action}")
        result: GitToolResult = handler(**kwargs)
        return ToolExecution(
            provider=self.name,
            action=action,
            ok=result.ok,
            data=result.data,
            blocker=result.blocker,
            message=result.message,
        )

    def _action_detect_repo(self) -> GitToolResult:
        root = self._git(["rev-parse", "--show-toplevel"])
        if not root.ok:
            return GitToolResult(False, blocker="NON_GIT_WORKSPACE", message=root.message)
        return GitToolResult(True, {"repo_root": root.data["stdout"].strip()})

    def _action_status(self) -> GitToolResult:
        return self._git_lines(["status", "--porcelain=v1"])

    def _action_current_branch(self) -> GitToolResult:
        return self._git(["branch", "--show-current"])

    def _action_current_head(self) -> GitToolResult:
        return self._git(["rev-parse", "HEAD"])

    def _action_list_worktrees(self) -> GitToolResult:
        result = self._git(["worktree", "list", "--porcelain"])
        if not result.ok:
            return result
        worktrees: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for line in result.data["stdout"].splitlines():
            if not line:
                if current:
                    worktrees.append(current)
                    current = {}
                continue
            key, _, value = line.partition(" ")
            current[key] = value
        if current:
            worktrees.append(current)
        return GitToolResult(True, {"worktrees": worktrees})

    def _action_create_task_branch(self, branch: str, base: str = "HEAD") -> GitToolResult:
        if not _safe_ref_name(branch):
            return GitToolResult(False, blocker="UNSAFE_BRANCH_NAME")
        existing = self._git(["rev-parse", "--verify", "--quiet", branch])
        if existing.ok:
            return GitToolResult(False, blocker="BRANCH_COLLISION")
        return self._git(["branch", branch, base])

    def _action_create_worktree(self, branch: str, path: str | Path) -> GitToolResult:
        if not _safe_ref_name(branch):
            return GitToolResult(False, blocker="UNSAFE_BRANCH_NAME")
        worktree_path = Path(path)
        if worktree_path.exists() and any(worktree_path.iterdir()):
            return GitToolResult(False, blocker="WORKTREE_PATH_COLLISION")
        return self._git(["worktree", "add", str(worktree_path), branch])

    def _action_changed_files(self) -> GitToolResult:
        return self._git_lines(["diff", "--name-only"])

    def _action_diff_summary(self) -> GitToolResult:
        result = self._git(["diff", "--stat", "--summary"])
        if not result.ok:
            return result
        return GitToolResult(True, {"summary": result.data["stdout"]})

    def _action_cleanup_plan(self, worktree_path: str | Path, branch: str = "") -> GitToolResult:
        plan = {
            "worktree_path": str(Path(worktree_path)),
            "branch": branch,
            "commands": [
                "git worktree remove <worktree>",
                "git branch -D <branch>",
            ],
            "requires_approval": True,
            "destructive": True,
        }
        return GitToolResult(True, plan)

    def _blocked(self, action: str, blocker: str) -> ToolExecution:
        return ToolExecution(
            provider=self.name,
            action=action,
            ok=False,
            blocker=blocker,
            message=f"git action {action!r} is forbidden",
        )

    def _git_lines(self, args: list[str]) -> GitToolResult:
        result = self._git(args)
        if not result.ok:
            return result
        return GitToolResult(True, {"lines": result.data["stdout"].splitlines()})

    def _git(self, args: list[str]) -> GitToolResult:
        if any(_looks_forbidden_arg(arg) for arg in args):
            return GitToolResult(False, blocker="GIT_ARGUMENT_FORBIDDEN")
        completed = subprocess.run(
            ["git", *args],
            cwd=self.cwd,
            text=True,
            capture_output=True,
            check=False,
        )
        data = {
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        }
        if completed.returncode != 0:
            return GitToolResult(
                False,
                data=data,
                blocker="GIT_COMMAND_FAILED",
                message=(completed.stderr or completed.stdout).strip(),
            )
        return GitToolResult(True, data=data)


def task_branch_name(task_id: str, prefix: str = "codex") -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in task_id.lower())
    safe = "-".join(part for part in safe.split("-") if part)[:48] or "task"
    suffix = hashlib.sha1(task_id.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}/{safe}-{suffix}"


def _safe_ref_name(value: str) -> bool:
    if not value or value.startswith("-") or ".." in value or value.endswith(".lock"):
        return False
    return all(ch.isalnum() or ch in "/._-" for ch in value)


def _looks_forbidden_arg(value: str) -> bool:
    lowered = value.lower()
    return lowered in {"fetch", "pull", "push", "commit", "clean"} or lowered == "reset --hard"
