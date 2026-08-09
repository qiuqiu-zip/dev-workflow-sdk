import shutil
import sys
from pathlib import Path

from agent_workflow_sdk import Artifact
from agent_workflow_sdk.fixture_validation_runner import (
    run_fixture_validation,
    verify_fixture_rollback,
)
from agent_workflow_sdk.safe_execution_runner import generate_fixture_execution_run


def _gate() -> Artifact:
    return Artifact(
        task_id="fixture",
        artifact_id="execution_gate-execution_gate",
        stage_id="execution_gate",
        name="execution_gate",
        kind="execution_gate",
        schema="execution_gate",
        content={
            "task_id": "fixture",
            "approval_decision_ref": "approval_decision-approval_decision",
            "delivery_plan_ref": "delivery_router-delivery_plan",
            "execution_scope": {
                "target_files": ["src/UserService.java", "src/Validator.java"],
                "allowed_write_scope": ["src/"],
            },
            "approved_scope": {
                "target_files": ["src/UserService.java", "src/Validator.java"],
                "allowed_write_scope": ["src/"],
            },
            "validation_result": "passed",
            "gate_status": "READY_FOR_EXECUTION",
            "execution_allowed": False,
            "workspace_write_allowed": False,
            "blocked_reason": "",
            "created_at": "2026-07-11T00:00:00+00:00",
        },
    )


def _fixture(tmp_path: Path) -> Path:
    workspace = tmp_path / "safe_execution_workspace"
    shutil.copytree(Path("tests/fixtures/safe_execution_workspace"), workspace)
    return workspace


def test_fixture_validation_runner_records_real_command_result(tmp_path: Path):
    workspace = _fixture(tmp_path)
    run = generate_fixture_execution_run(
        task_id="fixture",
        stage_id="safe_execution_run",
        execution_gate=_gate(),
        fixture_workspace=str(workspace),
    ).artifact

    result = run_fixture_validation(
        task_id="fixture",
        stage_id="validation_report",
        safe_execution_run=run,
        fixture_workspace=str(workspace),
    )

    assert result.artifact is not None
    content = result.artifact.content
    assert content["validation_mode"] == "fixture_execution"
    assert content["exit_code"] == 0
    assert "fixture validation passed" in content["stdout"]
    assert content["result"] == "PASSED"


def test_fixture_validation_runner_records_failure(tmp_path: Path):
    workspace = _fixture(tmp_path)
    run = generate_fixture_execution_run(
        task_id="fixture",
        stage_id="safe_execution_run",
        execution_gate=_gate(),
        fixture_workspace=str(workspace),
    ).artifact

    result = run_fixture_validation(
        task_id="fixture",
        stage_id="validation_report",
        safe_execution_run=run,
        fixture_workspace=str(workspace),
        commands=[f"\"{sys.executable}\" -c \"import sys; print('fixture fail'); sys.exit(7)\""],
    )

    assert result.artifact is not None
    assert result.artifact.content["exit_code"] == 7
    assert result.artifact.content["result"] == "FAILED"


def test_fixture_rollback_verification_restores_files(tmp_path: Path):
    workspace = _fixture(tmp_path)
    run = generate_fixture_execution_run(
        task_id="fixture",
        stage_id="safe_execution_run",
        execution_gate=_gate(),
        fixture_workspace=str(workspace),
    ).artifact

    result = verify_fixture_rollback(
        task_id="fixture",
        stage_id="rollback_verification",
        safe_execution_run=run,
        fixture_workspace=str(workspace),
    )

    assert result.artifact is not None
    content = result.artifact.content
    assert content["rollback_applied"] is True
    assert content["verification_result"] == "PASSED"
    assert content["diff_after_rollback"] == ""
    assert not (workspace / "src/Validator.java").exists()


def test_fixture_rollback_mismatch_blocks(tmp_path: Path):
    workspace = _fixture(tmp_path)
    run = generate_fixture_execution_run(
        task_id="fixture",
        stage_id="safe_execution_run",
        execution_gate=_gate(),
        fixture_workspace=str(workspace),
    ).artifact
    rollback_path = Path(run.content["rollback_path"])
    rollback_path.write_text('{"src/UserService.java": "wrong"}', encoding="utf-8")

    result = verify_fixture_rollback(
        task_id="fixture",
        stage_id="rollback_verification",
        safe_execution_run=run,
        fixture_workspace=str(workspace),
        apply_rollback=False,
    )

    assert result.artifact is None
    assert "remaining diff" in result.blocked_reason


def test_fixture_validation_blocks_real_project_path():
    result = run_fixture_validation(
        task_id="fixture",
        stage_id="validation_report",
        safe_execution_run=None,
        fixture_workspace="D:/IdeaProjects/rtms-order-service",
    )

    assert result.artifact is None
    assert "protected workspace" in result.blocked_reason
