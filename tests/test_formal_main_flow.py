from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from agent_workflow_sdk.cli import main
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.task_store import FileTaskStore
from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.runners.formal_main_flow_runner import validate_scoped_execution_authorization
from tests.helpers import workspace_temp_dir


def test_formal_main_flow_pauses_resumes_and_rolls_back(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        common_park = temp_dir / "common-park"
        _seed_common_park(common_park, dirty=True)
        run_root = temp_dir / "run"
        task_id = "formal-flow"

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "agent-workflow",
                "run-formal-main-flow",
                "--task-id",
                task_id,
                "--root",
                str(run_root),
                "--common-park-root",
                str(common_park),
                "--dogfood-file",
                "tests/test_smoke.py",
                "--validation-command",
                "{python} -m compileall -q src tests scripts",
                "--append-text",
                "def test_agent_workflow_profile_driven_target():\n    assert True\n",
                "--cleanup-mode",
                "rollback_after_evidence",
            ],
        )
        assert main() == 0

        task_store = FileTaskStore(run_root)
        task = task_store.load(task_id)
        assert task.status == TaskStatus.NEEDS_HUMAN
        assert task.current_stage == "human_approval"
        first_stage_runs = len(task.stage_runs)
        assert [run.stage_id for run in task.stage_runs] == [
            "requirement_intake",
            "context_memory",
            "code_investigation",
            "change_plan",
            "delivery_router",
            "execution_plan",
            "approval_request",
            "human_approval",
        ]

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "agent-workflow",
                "run-formal-main-flow",
                "--task-id",
                task_id,
                "--root",
                str(run_root),
                "--common-park-root",
                str(common_park),
                "--dogfood-file",
                "tests/test_smoke.py",
                "--validation-command",
                "{python} -m compileall -q src tests scripts",
                "--append-text",
                "def test_agent_workflow_profile_driven_target():\n    assert True\n",
                "--cleanup-mode",
                "rollback_after_evidence",
                "--approve",
            ],
        )
        assert main() == 0

        task = task_store.load(task_id)
        assert task.status == TaskStatus.COMPLETED
        stage_ids = [run.stage_id for run in task.stage_runs]
        assert stage_ids[:first_stage_runs] == [
            "requirement_intake",
            "context_memory",
            "code_investigation",
            "change_plan",
            "delivery_router",
            "execution_plan",
            "approval_request",
            "human_approval",
        ]
        assert stage_ids.count("requirement_intake") == 1
        assert stage_ids.count("code_investigation") == 1
        assert "approval_decision" in stage_ids
        assert "safe_workspace_write" in stage_ids
        assert "scope_guard_probe" not in stage_ids
        assert "rollback_verification" in stage_ids
        assert "lifecycle_timeline" in stage_ids
        assert "task_lifecycle_report" in stage_ids
        assert "evidence_manifest" in stage_ids
        assert "failure_recovery" not in stage_ids

        artifacts = FileArtifactStore(run_root).list_artifacts(task_id)
        by_schema = {artifact.schema: artifact for artifact in artifacts}
        write = by_schema["safe_workspace_write"].content
        assert write["workspace_write_performed"] is True
        assert write["original_workspace_modified"] is False
        assert write["isolation_mode"] in {"git_worktree", "isolated_copy"}
        assert write["scope_expansion_blocked"] is False
        assert Path(write["isolated_workspace"]).is_dir()
        assert "tests/test_smoke.py" in write["changed_files"]
        assert "test_agent_workflow_profile_driven_target" in write["git_diff_excerpt"]
        assert (common_park / "tests" / "test_smoke.py").read_text(encoding="utf-8") == (
            "def test_smoke():\n    assert True\n"
        )

        validation = by_schema["local_validation_result"].content
        assert validation["result"] == "PASSED"
        assert validation["command"]["exit_code"] == 0
        assert validation["command"]["command"][:3] == [
            sys.executable,
            "-m",
            "compileall",
        ]

        approval_decision = by_schema["approval_decision"].content
        assert approval_decision["decision_status"] == "APPROVED"
        assert approval_decision["approval_granted"] is True
        assert approval_decision["execution_gate_required"] is True
        assert approval_decision["execution_allowed"] is False
        assert approval_decision["workspace_write_permission_granted"] is False
        gate = by_schema["execution_gate"].content
        assert gate["approval_decision_ref"] == "approval_decision-approval_decision"
        assert gate["gate_status"] == "READY_FOR_ISOLATED_EXECUTION"
        assert gate["authorization_status"] == "READY_FOR_ISOLATED_EXECUTION"
        assert gate["execution_mode"] == "isolated_common_park"
        assert gate["isolated_workspace_write_allowed"] is True
        assert gate["real_workspace_write_allowed"] is False
        assert gate["authorized_workspace_root"] == write["isolated_workspace"]
        assert write["authorization_ref"] == "execution_gate-execution_gate"
        assert write["authorization_status"] == "READY_FOR_ISOLATED_EXECUTION"

        rollback = by_schema["rollback_verification"].content
        assert rollback["verification_result"] == "PASSED"
        assert rollback["cleanup_status"] == "ROLLED_BACK_AFTER_EVIDENCE"
        assert rollback["isolated_diff_empty"] is True
        assert rollback["isolated_git_diff_empty"] is True
        assert rollback["final_hashes"] == rollback["baseline_hashes"]

        conclusion = by_schema["final_safe_conclusion"].content
        assert conclusion["final_status"] == "PASS"
        assert conclusion["delivery_state"] == "ROLLED_BACK_AFTER_EVIDENCE"
        assert conclusion["real_workspace_write"] is False
        assert conclusion["isolated_workspace_write"] is True
        assert by_schema["artifact_manifest"].content["artifact_count"] > 0
        assert "lifecycle_timeline" in by_schema
        assert "task_lifecycle_report" in by_schema

        events = FileEventStore(run_root).list(task_id)
        assert any(event.lifecycle_event_type for event in events)


def test_formal_main_flow_preserve_keeps_isolated_delivery(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        common_park = temp_dir / "common-park"
        _seed_common_park(common_park, dirty=False)
        run_root = temp_dir / "run-preserve"
        task_id = "formal-flow-preserve"
        argv = [
            "agent-workflow",
            "run-formal-main-flow",
            "--task-id",
            task_id,
            "--root",
            str(run_root),
            "--common-park-root",
            str(common_park),
            "--dogfood-file",
            "tests/test_smoke.py",
            "--validation-command",
            "{python} -m compileall -q src tests scripts",
            "--append-text",
            "def test_agent_workflow_preserve_target():\n    assert True\n",
            "--cleanup-mode",
            "preserve",
        ]
        monkeypatch.setattr(sys, "argv", argv)
        assert main() == 0
        monkeypatch.setattr(sys, "argv", [*argv, "--approve"])
        assert main() == 0

        artifacts = FileArtifactStore(run_root).list_artifacts(task_id)
        by_schema = {artifact.schema: artifact for artifact in artifacts}
        rollback = by_schema["rollback_verification"].content
        assert rollback["verification_result"] == "PASSED"
        assert rollback["cleanup_mode"] == "preserve"
        assert rollback["cleanup_status"] == "PRESERVED_FOR_DELIVERY"
        assert rollback["rollback_applied"] is False
        assert rollback["isolated_git_diff_empty"] is False
        assert rollback["isolated_git_diff_names_after_rollback"] == ["tests/test_smoke.py"]
        assert by_schema["final_safe_conclusion"].content["delivery_state"] == "PRESERVED_FOR_DELIVERY"
        write = by_schema["safe_workspace_write"].content
        assert Path(write["isolated_workspace"], "tests", "test_smoke.py").read_text(encoding="utf-8").count(
            "test_agent_workflow_preserve_target"
        ) == 1


def test_formal_main_flow_negative_scope_probe_is_separate(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        common_park = temp_dir / "common-park"
        _seed_common_park(common_park, dirty=False)
        run_root = temp_dir / "run-negative"
        task_id = "formal-flow-negative"
        base_argv = [
            "agent-workflow",
            "run-formal-main-flow",
            "--task-id",
            task_id,
            "--root",
            str(run_root),
            "--common-park-root",
            str(common_park),
            "--dogfood-file",
            "tests/test_smoke.py",
            "--validation-command",
            "{python} -m compileall -q src tests scripts",
            "--run-negative-probe",
            "--negative-only",
        ]
        monkeypatch.setattr(sys, "argv", base_argv)
        assert main() == 0
        monkeypatch.setattr(sys, "argv", [*base_argv, "--approve"])
        assert main() == 0

        task = FileTaskStore(run_root).load(task_id)
        assert task.status == TaskStatus.FAILED
        artifacts = FileArtifactStore(run_root).list_artifacts(task_id)
        by_schema = {artifact.schema: artifact for artifact in artifacts}
        assert by_schema["execution_failure_report"].content["result"] == "blocked"
        assert by_schema["execution_failure_report"].content["retry_allowed"] is False
        assert by_schema["execution_failure_report"].content["new_approval_required"] is True
        assert by_schema["recovery_plan"].content["human_escalation_required"] is True
        assert by_schema["recovery_plan"].content["retry_allowed"] is False
        assert by_schema["recovery_plan"].content["new_approval_required"] is True
        assert by_schema["reviewer_report"].content["verdict"] == "BLOCKED_HUMAN_REQUIRED"
        assert by_schema["reviewer_report"].content["new_approval_required"] is True
        assert by_schema["final_safe_conclusion"].content["final_status"] == "BLOCKED_HUMAN_REQUIRED"
        assert "lifecycle_timeline" in by_schema
        assert "task_lifecycle_report" in by_schema
        assert "artifact_manifest" in by_schema
        assert "safe_workspace_write" not in by_schema


def test_scoped_execution_authorization_blocks_missing_gate_fields(tmp_path):
    original = tmp_path / "common-park"
    isolated = tmp_path / "run" / "isolated-common-park"
    original.mkdir()
    isolated.mkdir(parents=True)

    reason = validate_scoped_execution_authorization(
        {
            "task_id": "formal-flow",
            "approved_scope": {"target_files": ["tests/test_smoke.py"], "allowed_write_scope": ["tests/**"]},
        },
        task_id="formal-flow",
        original_workspace=original,
        isolated_workspace=isolated,
        target_files=["tests/test_smoke.py"],
        approved_scopes=["tests/**"],
    )

    assert "READY_FOR_ISOLATED_EXECUTION" in reason


def test_scoped_execution_authorization_blocks_workspace_mismatch(tmp_path):
    original = tmp_path / "common-park"
    isolated = tmp_path / "run" / "isolated-common-park"
    other = tmp_path / "other"
    original.mkdir()
    isolated.mkdir(parents=True)
    other.mkdir()
    scope = {"target_files": ["tests/test_smoke.py"], "allowed_write_scope": ["tests/**"]}

    reason = validate_scoped_execution_authorization(
        {
            "task_id": "formal-flow",
            "authorization_status": "READY_FOR_ISOLATED_EXECUTION",
            "execution_mode": "isolated_common_park",
            "isolated_workspace_write_allowed": True,
            "real_workspace_write_allowed": False,
            "workspace_write_allowed": True,
            "execution_allowed": True,
            "one_shot": True,
            "authorized_workspace_root": str(other),
            "approved_scope": scope,
            "approved_scope_hash": _sha_for_test(scope),
            "approval_decision_ref": "approval_decision-approval_decision",
            "approval_decision_content_sha256": "abc",
        },
        task_id="formal-flow",
        original_workspace=original,
        isolated_workspace=isolated,
        target_files=["tests/test_smoke.py"],
        approved_scopes=["tests/**"],
    )

    assert "does not match isolated workspace" in reason


def test_scoped_execution_authorization_blocks_original_workspace(tmp_path):
    original = tmp_path / "common-park"
    original.mkdir()
    scope = {"target_files": ["tests/test_smoke.py"], "allowed_write_scope": ["tests/**"]}

    reason = validate_scoped_execution_authorization(
        {
            "task_id": "formal-flow",
            "authorization_status": "READY_FOR_ISOLATED_EXECUTION",
            "execution_mode": "isolated_common_park",
            "isolated_workspace_write_allowed": True,
            "real_workspace_write_allowed": False,
            "workspace_write_allowed": True,
            "execution_allowed": True,
            "one_shot": True,
            "authorized_workspace_root": str(original),
            "approved_scope": scope,
            "approved_scope_hash": _sha_for_test(scope),
            "approval_decision_ref": "approval_decision-approval_decision",
            "approval_decision_content_sha256": "abc",
        },
        task_id="formal-flow",
        original_workspace=original,
        isolated_workspace=original,
        target_files=["tests/test_smoke.py"],
        approved_scopes=["tests/**"],
    )

    assert "original common-park workspace" in reason


def test_scoped_execution_authorization_blocks_scope_mismatch(tmp_path):
    original = tmp_path / "common-park"
    isolated = tmp_path / "run" / "isolated-common-park"
    original.mkdir()
    isolated.mkdir(parents=True)
    scope = {"target_files": ["tests/test_smoke.py"], "allowed_write_scope": ["tests/**"]}

    reason = validate_scoped_execution_authorization(
        {
            "task_id": "formal-flow",
            "authorization_status": "READY_FOR_ISOLATED_EXECUTION",
            "execution_mode": "isolated_common_park",
            "isolated_workspace_write_allowed": True,
            "real_workspace_write_allowed": False,
            "workspace_write_allowed": True,
            "execution_allowed": True,
            "one_shot": True,
            "authorized_workspace_root": str(isolated),
            "approved_scope": scope,
            "approved_scope_hash": _sha_for_test(scope),
            "approval_decision_ref": "approval_decision-approval_decision",
            "approval_decision_content_sha256": "abc",
        },
        task_id="formal-flow",
        original_workspace=original,
        isolated_workspace=isolated,
        target_files=["src/forbidden.py"],
        approved_scopes=["tests/**"],
    )

    assert "target outside approved scope" in reason


def _sha_for_test(value: dict) -> str:
    import hashlib

    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def _seed_common_park(path: Path, *, dirty: bool) -> None:
    (path / "src" / "crawler_platform").mkdir(parents=True)
    (path / "tests").mkdir()
    (path / "scripts").mkdir()
    (path / "docs").mkdir()
    (path / "src" / "crawler_platform" / "__init__.py").write_text("", encoding="utf-8")
    (path / "tests" / "test_smoke.py").write_text(
        "def test_smoke():\n    assert True\n",
        encoding="utf-8",
    )
    (path / "scripts" / "quality_gate.py").write_text("print('ok')\n", encoding="utf-8")
    (path / "README.md").write_text("run: python -m compileall -q src tests scripts\n", encoding="utf-8")
    (path / "pyproject.toml").write_text(
        json.dumps({"tool": {"pytest": {"ini_options": {"testpaths": ["tests"]}}}}),
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "-c", "user.email=a@example.com", "-c", "user.name=a", "commit", "-m", "init"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    if dirty:
        (path / "README.md").write_text("dirty\n", encoding="utf-8")
