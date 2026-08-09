from __future__ import annotations

import subprocess
from pathlib import Path

from agent_workflow_sdk import (
    Artifact,
    BaseRunner,
    FileArtifactStore,
    GitToolProvider,
    StageResult,
    StageResultStatus,
    TaskSession,
    ToolRegistry,
    ToolExecutor,
    WorkspaceWriteGuard,
    WorkflowEngine,
    WorktreeManager,
    WriteIsolationPolicy,
    build_requirement_link_intake,
    FileMemoryStore,
    FileSkillStore,
    MemoryRetriever,
    MemoryQuery,
    ExperienceToSkillCompiler,
)
from agent_workflow_sdk.tools.git import task_branch_name


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    return completed.stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init")
    return repo


class MetadataRunner(BaseRunner):
    def __init__(self, seen: list[dict]) -> None:
        self.seen = seen

    def run(self, context):
        self.seen.append(context.metadata)
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[
                Artifact(
                    task_id=context.task_id,
                    artifact_id=f"{context.stage_id}-implementation_result",
                    stage_id=context.stage_id,
                    name="implementation_result",
                    kind="json",
                    schema="implementation_result",
                    content={"status": "ok", "summary": "metadata captured"},
                )
            ],
        )


def test_read_only_stage_does_not_create_worktree(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    seen: list[dict] = []
    workflow = {
        "entry": "investigate",
        "write_isolation": {"enabled": True},
        "stages": {
            "investigate": {
                "runner": "meta",
                "role": "investigator",
                "sandbox": "read_only",
                "outputs": ["implementation_result"],
                "allowed_artifact_schemas": ["implementation_result"],
                "on": {"success": "done"},
            },
            "done": {"terminal": True},
        },
    }
    engine = WorkflowEngine(
        workflow,
        FileArtifactStore(tmp_path / "awf"),
        {"meta": MetadataRunner(seen)},
        workspace_root=str(repo),
    )
    task = engine.run(TaskSession(task_id="task-readonly", current_stage=""))
    assert task.status.value == "completed"
    assert "worktree_session" not in seen[0]
    assert not (repo / ".awf-worktrees").exists()


def test_workspace_write_creates_worktree_and_switches_runner_cwd(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    seen: list[dict] = []
    workflow = {
        "entry": "write",
        "write_isolation": {"enabled": True},
        "stages": {
            "write": {
                "runner": "meta",
                "role": "workspace_writer",
                "sandbox": "workspace_write",
                "outputs": ["implementation_result"],
                "allowed_artifact_schemas": ["implementation_result"],
                "on": {"success": "validate"},
            },
            "validate": {
                "runner": "meta",
                "role": "validator",
                "sandbox": "local_validation",
                "outputs": ["implementation_result"],
                "allowed_artifact_schemas": ["implementation_result"],
                "on": {"success": "done"},
            },
            "done": {"terminal": True},
        },
    }
    engine = WorkflowEngine(
        workflow,
        FileArtifactStore(tmp_path / "awf"),
        {"meta": MetadataRunner(seen)},
        workspace_root=str(repo),
    )
    engine.run(TaskSession(task_id="task-write", current_stage=""))
    first = seen[0]["worktree_session"]
    second = seen[1]["worktree_session"]
    assert Path(first["worktree_path"]).exists()
    assert seen[0]["execution_cwd"] == first["worktree_path"]
    assert seen[0]["original_workspace_forbidden_write_root"] == str(repo)
    assert second["worktree_path"] == first["worktree_path"]


def test_dirty_base_workspace_blocks_worktree_creation(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    status = WorktreeManager(repo).prepare("task-dirty")
    assert not status.ok
    assert status.blocker == "DIRTY_BASE_WORKTREE"
    assert "dirty.txt" in status.changed_files


def test_non_git_workspace_returns_blocker(tmp_path: Path) -> None:
    status = WorktreeManager(tmp_path / "not-git").prepare("task")
    assert not status.ok
    assert status.blocker == "NON_GIT_WORKSPACE"


def test_branch_and_worktree_collisions_are_explicit(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = WorktreeManager(repo)
    branch = task_branch_name("task-branch-collision")
    _git(repo, "branch", branch)
    status = manager.prepare("task-branch-collision")
    assert not status.ok
    assert status.blocker == "BRANCH_COLLISION"

    repo2 = _repo(tmp_path / "second")
    manager2 = WorktreeManager(repo2)
    collision = repo2 / ".awf-worktrees" / "task-worktree-collision"
    collision.mkdir(parents=True)
    (collision / "x").write_text("x", encoding="utf-8")
    status2 = manager2.prepare("task-worktree-collision")
    assert not status2.ok
    assert status2.blocker == "WORKTREE_COLLISION"


def test_original_workspace_write_forbidden_but_worktree_allowed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = WorktreeManager(repo)
    status = manager.prepare("task-guard")
    assert status.ok
    session = manager.session_from_status("task-guard", status)
    guard = WorkspaceWriteGuard(repo)
    assert not guard.allows(repo / "README.md", session)
    assert guard.allows(Path(session.worktree_path) / "README.md", session)


def test_git_tool_policy_rejects_commit_push_and_remote_actions(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    registry = ToolRegistry()
    registry.register(GitToolProvider(repo))
    executor = ToolExecutor(registry)
    assert executor.execute("git", "status").ok
    assert not executor.execute("git", "commit").ok
    assert not executor.execute("git", "push").ok
    assert not executor.execute("git", "read_credentials").ok


def test_requirement_memory_skill_imports_still_work(tmp_path: Path) -> None:
    intake = build_requirement_link_intake(
        "Requirement: https://example.com/spec",
        content=(
            "Title: Safe workflow execution\n"
            "Background: Local task execution needs isolated writes.\n"
            "Goal: Create worktree-backed workspace write behavior.\n"
            "Acceptance: read-only stages do not write, write stages use isolation, "
            "validation runs inside the worktree, and unsafe git actions are blocked."
        ),
    )
    assert intake.intake_status in {
        "captured",
        "link_only",
        "ready_for_readonly_handoff",
    }
    memory_store = FileMemoryStore(tmp_path / "memory")
    pack = MemoryRetriever(memory_store).build_pack(MemoryQuery(text="workflow"))
    assert pack.items == []
    compiler = ExperienceToSkillCompiler(FileSkillStore(tmp_path / "skills"))
    assert compiler.extract_experience({"summary": "safe workflow lesson"}).summary
