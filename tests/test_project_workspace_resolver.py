from __future__ import annotations

import json
import subprocess
from pathlib import Path

from agent_workflow_sdk.execution_policy import SafeProjectPolicy, default_policy_for_profile
from agent_workflow_sdk.project_resolver import (
    FileProjectRegistry,
    FileWorktreeSessionStore,
    ProjectProfile,
    ProjectWorkspaceResolver,
    RequirementLink,
    TaskIdentity,
    WorkspaceProfile,
)
from agent_workflow_sdk.workspace import WorktreeCleanupPlan, WorktreeSession


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, text=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    (path / ".gitignore").write_text(".awf-worktrees/\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md", ".gitignore"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=a@example.com", "-c", "user.name=A", "commit", "-m", "init"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    return path


def _project(root: Path, *, project_id: str = "sdk") -> ProjectProfile:
    return ProjectProfile(
        project_id=project_id,
        name="SDK",
        requirement_hosts=["linear.example.test"],
        workspaces=[
            WorkspaceProfile(
                workspace_id=f"{project_id}-main",
                root=str(root),
                project_id=project_id,
                requirement_hosts=["linear.example.test"],
                requirement_path_prefixes=["/issue/"],
            )
        ],
    )


def _safe_project(root: Path) -> ProjectProfile:
    return ProjectProfile(
        project_id="common-park",
        name="Common Park",
        requirement_hosts=["linear.example.test"],
        safe_project_policy=SafeProjectPolicy(
            project_id="common-park",
            project_name="Common Park",
            workspace_root=str(root),
            execution_mode="fake",
            safe_execution_enabled=True,
            allowed_write_paths=["src/"],
            forbidden_paths=["rtms-order-service/"],
            approval_policy="human_approval_required",
        ),
        workspaces=[
            WorkspaceProfile(
                workspace_id="common-park-main",
                root=str(root),
                project_id="common-park",
                requirement_hosts=["linear.example.test"],
                requirement_path_prefixes=["/issue/"],
            )
        ],
    )


def test_unknown_requirement_workspace_blocks_without_guessing(tmp_path: Path) -> None:
    resolver = ProjectWorkspaceResolver([])

    decision = resolver.resolve("需求链接：https://linear.example.test/issue/ABC-1", sandbox="read_only")

    assert not decision.ok
    assert decision.blocker == "WORKSPACE_UNRESOLVED"
    assert decision.resume_point == "bind_requirement_link_to_project_workspace"


def test_requirement_content_insufficient_blocks(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    resolver = ProjectWorkspaceResolver([_project(repo)])

    decision = resolver.resolve(
        "需求链接：https://linear.example.test/issue/ABC-1",
        requirement_content="title only",
    )

    assert not decision.ok
    assert decision.blocker == "REQUIREMENT_CONTENT_INSUFFICIENT"
    assert decision.resume_point == "provide_goal_scope_and_acceptance_summary"


def test_first_binding_persists_then_resolves(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    registry = FileProjectRegistry(tmp_path / "registry.json")
    unresolved = ProjectWorkspaceResolver(registry.load()).resolve(
        "需求链接：https://linear.example.test/issue/ABC-1"
    )
    assert unresolved.blocker == "WORKSPACE_UNRESOLVED"

    registry.bind(_project(repo))
    resolved = ProjectWorkspaceResolver(registry.load()).resolve(
        "需求链接：https://linear.example.test/issue/ABC-1"
    )

    assert resolved.ok
    assert resolved.workspace is not None
    assert resolved.workspace.workspace_id == "sdk-main"


def test_ambiguous_workspace_blocks(tmp_path: Path) -> None:
    repo1 = _git_repo(tmp_path / "repo1")
    repo2 = _git_repo(tmp_path / "repo2")
    resolver = ProjectWorkspaceResolver([_project(repo1, project_id="one"), _project(repo2, project_id="two")])

    decision = resolver.resolve("做这个：https://linear.example.test/issue/ABC-1")

    assert not decision.ok
    assert decision.blocker == "WORKSPACE_AMBIGUOUS"


def test_readonly_resolution_does_not_create_worktree(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    resolver = ProjectWorkspaceResolver([_project(repo)])

    decision = resolver.resolve("需求链接：https://linear.example.test/issue/ABC-1", sandbox="read_only")

    assert decision.ok
    assert decision.workspace is not None
    assert decision.worktree_action == "none"
    assert not (repo / ".awf-worktrees").exists()


def test_write_resolution_creates_worktree(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    resolver = ProjectWorkspaceResolver([_safe_project(repo)])

    decision = resolver.resolve("需求链接：https://linear.example.test/issue/ABC-1", sandbox="workspace_write")

    assert decision.ok
    assert decision.worktree_action == "create_new_worktree"
    assert decision.worktree_session is not None
    assert Path(decision.worktree_session.worktree_path).is_dir()
    assert decision.safe_project_policy is not None
    assert decision.policy_decision["allowed"] is True


def test_write_resolution_blocks_unknown_project_policy(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    resolver = ProjectWorkspaceResolver([_project(repo)])

    decision = resolver.resolve("需求链接：https://linear.example.test/issue/ABC-1", sandbox="workspace_write")

    assert not decision.ok
    assert decision.blocker == "SAFE_PROJECT_PROFILE_REQUIRED"
    assert decision.resume_point == "bind_safe_project_profile_before_workspace_write"


def test_rtms_like_readonly_profile_exposes_conservative_policy(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "rtms-order-service")
    resolver = ProjectWorkspaceResolver([_project(repo, project_id="rtms-order-service")])

    decision = resolver.resolve(
        "https://linear.example.test/issue/ABC-1",
        sandbox="read_only",
    )

    assert decision.ok
    assert decision.safe_project_policy is not None
    policy = decision.safe_project_policy
    assert policy.project_id == "rtms-order-service"
    assert policy.project_kind == "rtms"
    assert policy.execution_mode == "blocked"
    assert policy.safe_execution_enabled is False
    assert "src/main/java/" in policy.default_forbidden_write_paths
    assert policy.validation_policy_draft["mode"] == "readonly_only"
    assert policy.workspace_root_validation["exists"] is True


def test_invalid_readonly_profile_root_returns_validation_failure(tmp_path: Path) -> None:
    missing = tmp_path / "missing-rtms"
    resolver = ProjectWorkspaceResolver([_project(missing, project_id="rtms-order-service")])

    decision = resolver.resolve("https://linear.example.test/issue/ABC-1")

    assert not decision.ok
    assert decision.blocker == "PROFILE_VALIDATION_FAILED"
    assert decision.safe_project_policy is not None
    assert decision.safe_project_policy.workspace_root_validation["exists"] is False


def test_default_readonly_forbidden_templates_cover_web_and_tms() -> None:
    tms = default_policy_for_profile("tms-order-service", workspace_root="")
    web = default_policy_for_profile("cstar-rtms-web", workspace_root="")

    assert tms.project_kind == "tms"
    assert "migrations/" in tms.default_forbidden_write_paths
    assert "src/main/java/" in tms.default_forbidden_write_paths
    assert web.project_kind == "cstar-rtms-web"
    assert "src/" in web.default_forbidden_write_paths
    assert "public/config/" in web.default_forbidden_write_paths


def test_existing_task_reuses_worktree_session(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    resolver = ProjectWorkspaceResolver([_safe_project(repo)])
    first = resolver.resolve("需求链接：https://linear.example.test/issue/ABC-1", sandbox="workspace_write")
    assert first.ok and first.task and first.worktree_session

    second = resolver.resolve(
        "需求链接：https://linear.example.test/issue/ABC-1",
        sandbox="workspace_write",
        existing_tasks=[first.task],
        existing_sessions={first.task.task_id: first.worktree_session},
    )

    assert second.ok
    assert second.task is not None
    assert second.task.mode == "resume_existing_task"
    assert second.worktree_action == "reuse_existing_worktree"
    assert second.worktree_session == first.worktree_session


def test_new_attempt_gets_new_task_and_worktree(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    resolver = ProjectWorkspaceResolver([_safe_project(repo)])
    first = resolver.resolve("需求链接：https://linear.example.test/issue/ABC-1", sandbox="workspace_write")
    assert first.ok and first.task

    second = resolver.resolve(
        "需求链接：https://linear.example.test/issue/ABC-1",
        sandbox="workspace_write",
        existing_tasks=[first.task],
        new_attempt=True,
    )

    assert second.ok
    assert second.task is not None
    assert second.task.mode == "new_attempt"
    assert second.task.attempt == 2
    assert second.worktree_action == "create_new_attempt"


def test_session_workspace_mismatch_blocks(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    fingerprint = RequirementLink.from_input(
        "需求链接：https://linear.example.test/issue/ABC-1"
    ).fingerprint
    task = TaskIdentity("req-existing", fingerprint, mode="resume_existing_task")
    session = WorktreeSession(
        task_id=task.task_id,
        branch="codex/req-existing",
        worktree_path=str(tmp_path / "other-worktree"),
        base_workspace=str(tmp_path / "other-repo"),
        base_head="abc",
        cleanup_plan=WorktreeCleanupPlan(str(tmp_path / "other-worktree"), "codex/req-existing"),
    )
    resolver = ProjectWorkspaceResolver([_safe_project(repo)])

    decision = resolver.resolve(
        "需求链接：https://linear.example.test/issue/ABC-1",
        sandbox="workspace_write",
        existing_tasks=[task],
        existing_sessions={task.task_id: session},
    )

    assert not decision.ok
    assert decision.blocker == "WORKTREE_SESSION_INCONSISTENT"


def test_session_store_roundtrip_and_reuse(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    store = FileWorktreeSessionStore(tmp_path / "sessions")
    resolver = ProjectWorkspaceResolver([_safe_project(repo)], worktree_session_store=store)
    first = resolver.resolve("需求链接：https://linear.example.test/issue/ABC-1", sandbox="workspace_write")
    assert first.ok and first.task and first.worktree_session

    second = resolver.resolve(
        "需求链接：https://linear.example.test/issue/ABC-1",
        sandbox="workspace_write",
        existing_tasks=[first.task],
    )

    assert second.ok
    assert second.worktree_action == "reuse_existing_worktree"
    assert second.worktree_session is not None
    assert second.worktree_session.task_id == first.task.task_id


def test_missing_worktree_blocks_reuse(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    fingerprint = RequirementLink.from_input(
        "需求链接：https://linear.example.test/issue/ABC-1"
    ).fingerprint
    task = TaskIdentity("req-existing", fingerprint)
    session = WorktreeSession(
        task_id=task.task_id,
        branch="codex/req-existing",
        worktree_path=str(tmp_path / "missing-worktree"),
        base_workspace=str(repo),
        base_head="abc",
        cleanup_plan=WorktreeCleanupPlan(str(tmp_path / "missing-worktree"), "codex/req-existing"),
    )
    resolver = ProjectWorkspaceResolver([_safe_project(repo)])

    decision = resolver.resolve(
        "需求链接：https://linear.example.test/issue/ABC-1",
        sandbox="workspace_write",
        existing_tasks=[task],
        existing_sessions={task.task_id: session},
    )

    assert not decision.ok
    assert decision.blocker == "WORKTREE_NOT_FOUND"


def test_unknown_branch_ownership_blocks_reuse(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    worktree = tmp_path / "existing-worktree"
    worktree.mkdir()
    fingerprint = RequirementLink.from_input(
        "需求链接：https://linear.example.test/issue/ABC-1"
    ).fingerprint
    task = TaskIdentity("req-existing", fingerprint)
    session = WorktreeSession(
        task_id=task.task_id,
        branch="feature/manual",
        worktree_path=str(worktree),
        base_workspace=str(repo),
        base_head="abc",
        cleanup_plan=WorktreeCleanupPlan(str(worktree), "feature/manual"),
    )
    resolver = ProjectWorkspaceResolver([_safe_project(repo)])

    decision = resolver.resolve(
        "需求链接：https://linear.example.test/issue/ABC-1",
        sandbox="workspace_write",
        existing_tasks=[task],
        existing_sessions={task.task_id: session},
    )

    assert not decision.ok
    assert decision.blocker == "BRANCH_OWNERSHIP_UNKNOWN"


def test_file_project_registry_roundtrip(tmp_path: Path) -> None:
    registry = FileProjectRegistry(tmp_path / "registry.json")
    project = _project(tmp_path / "repo")

    registry.bind(project)

    data = json.loads((tmp_path / "registry.json").read_text(encoding="utf-8"))
    assert data["projects"][0]["project_id"] == "sdk"
    assert registry.load()[0].workspaces[0].workspace_id == "sdk-main"
