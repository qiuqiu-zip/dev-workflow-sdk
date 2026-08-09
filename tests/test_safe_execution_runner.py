import shutil
from pathlib import Path

from agent_workflow_sdk import Artifact
from agent_workflow_sdk.safe_execution_runner import (
    generate_final_conclusion,
    generate_fixture_execution_run,
    generate_reviewer_report,
    generate_safe_execution_run,
    generate_validation_report,
)


def _execution_gate(**overrides) -> Artifact:
    content = {
        "task_id": "gate",
        "approval_decision_ref": "approval_decision-approval_decision",
        "delivery_plan_ref": "delivery_router-delivery_plan",
        "execution_scope": {
            "target_files": [
                "src/main/java/UserService.java",
                "src/main/java/Validator.java",
            ],
            "allowed_write_scope": ["src/main/java/**"],
            "requested_operations": ["modify_files"],
        },
        "approved_scope": {
            "target_files": [
                "src/main/java/UserService.java",
                "src/main/java/Validator.java",
            ],
            "allowed_write_scope": ["src/main/java/**"],
            "requested_operations": ["modify_files"],
        },
        "validation_result": "passed",
        "gate_status": "READY_FOR_EXECUTION",
        "execution_allowed": False,
        "workspace_write_allowed": False,
        "blocked_reason": "",
        "created_at": "2026-07-11T00:00:00+00:00",
    }
    content.update(overrides)
    return Artifact(
        task_id="gate",
        artifact_id="execution_gate-execution_gate",
        stage_id="execution_gate",
        name="execution_gate",
        kind="execution_gate",
        schema="execution_gate",
        content=content,
    )


def test_safe_execution_run_simulates_without_workspace_write():
    result = generate_safe_execution_run(
        task_id="safe",
        stage_id="safe_execution_run",
        execution_gate=_execution_gate(),
    )

    assert result.artifact is not None
    content = result.artifact.content
    assert content["execution_status"] == "SIMULATED"
    assert content["simulation_only"] is True
    assert content["workspace_write_performed"] is False
    assert content["patch_plan"]["real_diff_generated"] is False
    assert content["simulated_changes"] == [
        {"action": "would_modify", "path": "src/main/java/UserService.java"},
        {"action": "would_add", "path": "src/main/java/Validator.java"},
    ]


def test_safe_execution_blocks_executable_gate():
    result = generate_safe_execution_run(
        task_id="safe",
        stage_id="safe_execution_run",
        execution_gate=_execution_gate(execution_allowed=True),
    )

    assert result.artifact is None
    assert "execution_allowed=false" in result.blocked_reason


def test_safe_execution_blocks_production_scope():
    result = generate_safe_execution_run(
        task_id="safe",
        stage_id="safe_execution_run",
        execution_gate=_execution_gate(
            approved_scope={"target_tables": ["production.ref_config"]},
            execution_scope={"target_tables": ["production.ref_config"]},
        ),
    )

    assert result.artifact is None
    assert "production SQL" in result.blocked_reason


def test_validation_reviewer_and_final_conclusion_chain():
    safe = generate_safe_execution_run(
        task_id="safe",
        stage_id="safe_execution_run",
        execution_gate=_execution_gate(),
    ).artifact
    validation = generate_validation_report(
        task_id="safe",
        stage_id="validation_report",
        safe_execution_run=safe,
    ).artifact
    reviewer = generate_reviewer_report(
        task_id="safe",
        stage_id="reviewer_report",
        safe_execution_run=safe,
        validation_report=validation,
    ).artifact
    final = generate_final_conclusion(
        task_id="safe",
        stage_id="final_conclusion",
        safe_execution_run=safe,
        validation_report=validation,
        reviewer_report=reviewer,
    ).artifact

    assert validation is not None
    assert validation.content["result"] == "PASSED"
    assert validation.content["workspace_write_performed"] is False
    assert reviewer is not None
    assert reviewer.content["verdict"] == "PASS"
    assert final is not None
    assert final.content["final_status"] == "SIMULATION_COMPLETE"
    assert final.content["workspace_write_performed"] is False


def test_fixture_execution_modifies_only_fixture_workspace(tmp_path: Path):
    fixture = tmp_path / "safe_execution_workspace"
    shutil.copytree(Path("tests/fixtures/safe_execution_workspace"), fixture)
    result = generate_fixture_execution_run(
        task_id="fixture",
        stage_id="safe_execution_run",
        execution_gate=_execution_gate(
            approved_scope={
                "target_files": ["src/UserService.java", "src/Validator.java"],
                "allowed_write_scope": ["src/"],
            },
            execution_scope={
                "target_files": ["src/UserService.java", "src/Validator.java"],
                "allowed_write_scope": ["src/"],
            },
        ),
        fixture_workspace=str(fixture),
    )

    assert result.artifact is not None
    content = result.artifact.content
    assert content["execution_status"] == "FIXTURE_EXECUTED"
    assert content["fixture_workspace_write"] is True
    assert content["workspace_write_performed"] is True
    assert content["safety_boundaries"]["real_files_modified"] is False
    assert "Hello, " in (fixture / "src/UserService.java").read_text(encoding="utf-8")
    assert (fixture / "src/Validator.java").exists()
    assert Path(content["diff_path"]).exists()
    assert Path(content["rollback_path"]).exists()


def test_fixture_execution_blocks_protected_target(tmp_path: Path):
    fixture = tmp_path / "safe_execution_workspace"
    shutil.copytree(Path("tests/fixtures/safe_execution_workspace"), fixture)
    result = generate_fixture_execution_run(
        task_id="fixture",
        stage_id="safe_execution_run",
        execution_gate=_execution_gate(
            approved_scope={"target_files": ["RTMS/src/Test.java"]},
            execution_scope={"target_files": ["RTMS/src/Test.java"]},
        ),
        fixture_workspace=str(fixture),
    )

    assert result.artifact is None
    assert "protected target path" in result.blocked_reason


def test_fixture_execution_blocks_real_project_path():
    result = generate_fixture_execution_run(
        task_id="fixture",
        stage_id="safe_execution_run",
        execution_gate=_execution_gate(),
        fixture_workspace="D:/IdeaProjects/rtms-order-service",
    )

    assert result.artifact is None
    assert "protected workspace" in result.blocked_reason


def test_sql_scope_stays_simulated_without_db_execution():
    result = generate_safe_execution_run(
        task_id="safe",
        stage_id="safe_execution_run",
        execution_gate=_execution_gate(
            approved_scope={"target_tables": ["ref_config"]},
            execution_scope={"target_tables": ["ref_config"]},
        ),
    )

    assert result.artifact is not None
    content = result.artifact.content
    assert content["simulation_only"] is True
    assert content["safety_boundaries"]["sql_executed"] is False
