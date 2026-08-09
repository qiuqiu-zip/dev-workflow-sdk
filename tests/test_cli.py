import json
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_workflow_sdk import Artifact
import agent_workflow_sdk.cli as cli_module
from agent_workflow_sdk.cli import main
from agent_workflow_sdk.core.models import RunEvent, TaskSession, TaskStatus
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.lock_store import FileTaskLockStore
from agent_workflow_sdk.memory.task_store import FileTaskStore
from tests.helpers import workspace_temp_dir


def test_cli_validate_workflow_accepts_example(capsys):
    code = main(["validate-workflow", "examples/mock_workflow.json"])

    assert code == 0
    assert "workflow valid" in capsys.readouterr().out


def test_cli_validate_delivery_gate_skeleton_workflow(capsys):
    code = main(["validate-workflow", "examples/delivery_gate_skeleton_workflow.json"])

    assert code == 0
    assert "workflow valid" in capsys.readouterr().out


def test_cli_invalid_workflow_returns_clear_nonzero_error(capsys):
    with workspace_temp_dir() as temp_dir:
        workflow = temp_dir / "invalid_workflow.json"
        workflow.write_text(
            '{"entry": "missing", "stages": {"plan": {}}}',
            encoding="utf-8",
        )

        code = main(["validate-workflow", str(workflow)])
        captured = capsys.readouterr()

        assert code == 1
        assert "error:" in captured.err
        assert "entry stage" in captured.err


def test_cli_dry_run_does_not_write_artifacts_or_task_state(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "dry-run",
                "examples/mock_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
            ]
        )

    assert code == 0
    assert "plan -> execute -> done" in capsys.readouterr().out
    assert not Path(".agent-workflow-dry-run").exists()


def test_cli_backend_strategy_outputs_matrix(capsys):
    code = main(["backend-strategy"])

    output = capsys.readouterr().out
    assert code == 0
    assert "Capability Matrix" in output
    assert "openai_responses_api" in output
    assert "Default Stage Mapping" in output
    assert "scaffold-only" in output


def test_cli_loads_local_env_without_overriding(monkeypatch):
    with workspace_temp_dir() as temp_dir:
        env_file = temp_dir / ".env"
        env_file.write_text(
            "LINEAR_API_KEY=from_file\n"
            "EXISTING_VALUE=from_file\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(temp_dir)
        monkeypatch.delenv("LINEAR_API_KEY", raising=False)
        monkeypatch.setenv("EXISTING_VALUE", "from_process")

        cli_module._load_local_env_file()

        assert os.environ["LINEAR_API_KEY"] == "from_file"
        assert os.environ["EXISTING_VALUE"] == "from_process"


def test_cli_intake_requirement_link_writes_handoff_artifacts(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "intake-requirement-link",
                "--task-id",
                "task-link",
                "--root",
                str(temp_dir),
                "--text",
                "\u9700\u6c42\u94fe\u63a5\uff1ahttps://example.test/feature",
                "--content-text",
                (
                    "Title: Link intake\n"
                    "Goal: Build a safe requirement link entry.\n"
                    "Acceptance: Intake artifact exists\n"
                ),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Status: ready_for_readonly_handoff" in output
        artifact_store = FileArtifactStore(temp_dir)
        artifacts = {
            artifact.schema: artifact
            for artifact in artifact_store.list_artifacts("task-link")
        }
        assert {"requirement_intake", "requirement_snapshot", "acceptance_contract_seed"} <= set(
            artifacts
        )
        assert artifacts["requirement_intake"].content["blocker"] == ""
        assert (
            artifacts["requirement_snapshot"].content["summary"]
            == "Build a safe requirement link entry."
        )
        assert artifacts["acceptance_contract_seed"].content["frozen_ready"] is True
        task = FileTaskStore(temp_dir).load("task-link")
        assert task.current_stage == "read_only_investigation"
        assert task.metadata["requirement_intake"]["status"] == "ready_for_readonly_handoff"


def test_cli_intake_requirement_link_records_blocker(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "intake-requirement-link",
                "--task-id",
                "task-blocked",
                "--root",
                str(temp_dir),
                "--url",
                "https://example.test/locked",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Status: blocked" in output
        assert "Blocker: link_content_unavailable" in output
        intake = next(
            artifact
            for artifact in FileArtifactStore(temp_dir).list_artifacts("task-blocked")
            if artifact.schema == "requirement_intake"
        )
        assert intake.content["resume_point"] == "provide_safe_requirement_summary_or_fetch_with_auth"
        task = FileTaskStore(temp_dir).load("task-blocked")
        assert task.current_stage == "blocked"
        assert task.status.value == "needs_human"


def test_cli_intake_requirement_link_fetches_linear_content(monkeypatch, capsys):
    def fake_fetch(url, *, api_key_env="LINEAR_API_KEY"):
        assert url == "https://linear.app/cstarnext/issue/AI-200/demo"
        assert api_key_env == "LINEAR_API_KEY"
        return (
            "Title: RTMS COSCO package plural mapping\n"
            "Goal: Map cartons, pieces, packages, and pallets to canonical package descriptions.\n"
            "Acceptance: COSCO import stores canonical package descriptions.\n"
        )

    monkeypatch.setattr(cli_module, "_fetch_linear_issue_content", fake_fetch)
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "intake-requirement-link",
                "--task-id",
                "AI-200",
                "--root",
                str(temp_dir),
                "--url",
                "https://linear.app/cstarnext/issue/AI-200/demo",
                "--fetch-linear",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Status: ready_for_readonly_handoff" in output
        snapshot = next(
            artifact
            for artifact in FileArtifactStore(temp_dir).list_artifacts("AI-200")
            if artifact.schema == "requirement_snapshot"
        )
        assert (
            snapshot.content["summary"]
            == "Map cartons, pieces, packages, and pallets to canonical package descriptions."
        )


def test_cli_intake_requirement_link_fetch_linear_missing_key_blocks(monkeypatch, capsys):
    def fake_fetch(url, *, api_key_env="LINEAR_API_KEY"):
        raise ValueError("LINEAR_API_KEY is required to fetch Linear issue content")

    monkeypatch.setattr(cli_module, "_fetch_linear_issue_content", fake_fetch)
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "intake-requirement-link",
                "--task-id",
                "AI-200-blocked",
                "--root",
                str(temp_dir),
                "--url",
                "https://linear.app/cstarnext/issue/AI-200/demo",
                "--fetch-linear",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Status: blocked" in output
        intake = next(
            artifact
            for artifact in FileArtifactStore(temp_dir).list_artifacts("AI-200-blocked")
            if artifact.schema == "requirement_intake"
        )
        assert intake.content["blocker"] == "link_requires_login"
        assert intake.content["resume_point"] == "provide_safe_requirement_summary_or_authorized_reader"


def test_cli_start_prompt_ready_pauses_before_workspace_write(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "start",
                "--prompt",
                (
                    "Title: COSCO package mapping\n"
                    "Problem: COSCO export has negative package unit edge cases.\n"
                    "Expected effect: produce a safe read-only plan.\n"
                    "Acceptance: change_plan explains mapping and validation.\n"
                ),
                "--mode",
                "readonly",
                "--project-profile",
                "common-park",
                "--task-id",
                "start-prompt",
                "--run-root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Intake status: READY_FOR_READONLY_INVESTIGATION" in output
        assert "Workspace write performed: false" in output
        artifacts = {
            artifact.schema: artifact
            for artifact in FileArtifactStore(temp_dir).list_artifacts("start-prompt")
        }
        assert {
            "requirement_source",
            "requirement_intake_result",
            "normalized_requirement",
            "requirement_snapshot",
            "code_investigation",
            "change_plan",
        } <= set(artifacts)
        task = FileTaskStore(temp_dir).load("start-prompt")
        assert task.current_stage == "human_approval"
        assert task.metadata["run_requirement"]["workspace_write_performed"] is False
        checkpoint = FileCheckpointStore(temp_dir).load("start-prompt")
        assert checkpoint.current_stage == "human_approval"
        assert checkpoint.status.value == "needs_human"


def test_cli_start_chinese_readonly_audit_generates_plan_and_pauses(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "start",
                "--prompt",
                (
                    "\u8bf7\u53ea\u8bfb\u5ba1\u67e5\u5f53\u524d agent-workflow-sdk "
                    "\u7684 PM intake lifecycle \u6587\u6863\uff0c"
                    "release packaging \u6587\u6863\u548c handoff \u6587\u6863"
                    "\u662f\u5426\u4e0e\u5b9e\u9645 CLI help \u4fdd\u6301\u4e00\u81f4\uff0c"
                    "\u91cd\u70b9\u68c0\u67e5 start/status/artifacts/approve/resume, "
                    "python -m agent_workflow_sdk, common-park/fake "
                    "\u5b89\u5168\u8fb9\u754c\u3002"
                    "\u53ea\u8f93\u51fa\u53d1\u73b0\u548c\u6539\u9020\u8ba1\u5212\uff0c"
                    "\u4e0d\u4fee\u6539\u4ee3\u7801\u3002"
                ),
                "--mode",
                "readonly",
                "--project-profile",
                "common-park",
                "--task-id",
                "start-audit",
                "--run-root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Intake status: READY_FOR_READONLY_INVESTIGATION" in output
        assert "Current stage: human_approval" in output
        artifacts = {
            artifact.schema: artifact
            for artifact in FileArtifactStore(temp_dir).list_artifacts("start-audit")
        }
        assert {
            "requirement_source",
            "requirement_intake_result",
            "normalized_requirement",
            "requirement_snapshot",
            "code_investigation",
            "change_plan",
        } <= set(artifacts)
        assert "workspace_write_result" not in artifacts
        assert artifacts["change_plan"].content["requires_workspace_write"] is False
        normalized = artifacts["normalized_requirement"].content
        assert normalized["suggested_task_type"] == "investigation"
        assert "docs/pm-intake-lifecycle.md" in normalized["target_hints"]
        task = FileTaskStore(temp_dir).load("start-audit")
        assert task.current_stage == "human_approval"
        assert task.metadata["run_requirement"]["workspace_write_performed"] is False


def test_cli_write_oriented_prompt_still_pauses_for_human_approval(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "start",
                "--prompt",
                (
                    "Title: Modify docs\n"
                    "Problem: Docs need a wording update.\n"
                    "Expected effect: change the documentation safely.\n"
                    "Acceptance: change_plan lists the write boundary.\n"
                ),
                "--mode",
                "readonly",
                "--project-profile",
                "common-park",
                "--task-id",
                "start-write",
                "--run-root",
                str(temp_dir),
            ]
        )

        assert code == 0
        capsys.readouterr()
        task = FileTaskStore(temp_dir).load("start-write")
        assert task.current_stage == "human_approval"
        schemas = {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("start-write")
        }
        assert "change_plan" in schemas
        assert "workspace_write_result" not in schemas


def test_cli_start_vague_prompt_needs_clarification_without_change_plan(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "start",
                "--prompt",
                "\u5e2e\u6211\u4f18\u5316\u4e00\u4e0b",
                "--task-id",
                "start-vague",
                "--run-root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Intake status: NEEDS_CLARIFICATION" in output
        artifacts = {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("start-vague")
        }
        assert "clarification_questions" in artifacts
        assert "change_plan" not in artifacts


def test_cli_start_file_markdown_parses_requirement(capsys):
    with workspace_temp_dir() as temp_dir:
        requirement = temp_dir / "requirement.md"
        requirement.write_text(
            "# Markdown requirement\n"
            "## Problem\n"
            "Users need markdown intake.\n"
            "## Expected effect\n"
            "Normalize requirement from file.\n"
            "## Acceptance\n"
            "- normalized_requirement is generated\n",
            encoding="utf-8",
        )

        code = main(
            [
                "start",
                "--file",
                str(requirement),
                "--project-profile",
                "common-park",
                "--task-id",
                "start-file",
                "--run-root",
                str(temp_dir),
            ]
        )

        assert code == 0
        capsys.readouterr()
        normalized = FileArtifactStore(temp_dir).read_artifact(
            "start-file",
            "normalized_requirement",
        )
        assert normalized.content["title"] == "Markdown requirement"
        assert normalized.content["acceptance_criteria"] == [
            "normalized_requirement is generated"
        ]


def test_cli_start_empty_stdin_blocks(monkeypatch, capsys):
    class EmptyStdin:
        def read(self):
            return ""

    monkeypatch.setattr(cli_module.sys, "stdin", EmptyStdin())
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "start",
                "--stdin",
                "--task-id",
                "start-stdin-empty",
                "--run-root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Intake status: BLOCKED" in output
        blockers = FileArtifactStore(temp_dir).read_artifact(
            "start-stdin-empty",
            "blockers",
        )
        assert blockers.content["blockers"] == ["empty_requirement_input"]


def test_cli_start_unsupported_url_blocks(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "start",
                "--url",
                "https://example.test/unsupported",
                "--task-id",
                "start-url",
                "--run-root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Intake status: BLOCKED" in output
        blockers = FileArtifactStore(temp_dir).read_artifact("start-url", "blockers")
        assert blockers.content["blockers"] == ["unsupported_url_source"]


def test_cli_start_linear_url_reuses_requirement_link_adapter(monkeypatch, capsys):
    def fake_fetch(url, *, api_key_env="LINEAR_API_KEY"):
        return (
            "Title: Linear intake\n"
            "Goal: Reuse Linear adapter.\n"
            "Acceptance: normalized requirement is generated.\n"
        )

    monkeypatch.setattr(cli_module, "_fetch_linear_issue_content", fake_fetch)
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "start",
                "--url",
                "https://linear.app/cstarnext/issue/AI-200/demo",
                "--fetch-linear",
                "--project-profile",
                "common-park",
                "--task-id",
                "start-linear",
                "--run-root",
                str(temp_dir),
            ]
        )

        assert code == 0
        capsys.readouterr()
        intake = FileArtifactStore(temp_dir).read_artifact(
            "start-linear",
            "requirement_intake_result",
        )
        assert intake.content["status"] == "READY_FOR_READONLY_INVESTIGATION"
        assert intake.content["metadata"]["adapter"] == "linear_requirement_link"


def test_cli_start_missing_workspace_blocks_with_resume_guidance(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "start",
                "--prompt",
                (
                    "Title: Missing workspace\n"
                    "Problem: A clear request still needs a target workspace.\n"
                    "Expected effect: stop before investigation.\n"
                    "Acceptance: blocker explains missing workspace.\n"
                ),
                "--task-id",
                "start-no-workspace",
                "--run-root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Intake status: BLOCKED" in output
        blockers = FileArtifactStore(temp_dir).read_artifact(
            "start-no-workspace",
            "blockers",
        )
        assert blockers.content["blockers"] == ["WORKSPACE_UNRESOLVED"]
        assert blockers.content["resume_point"] == "provide_project_profile_or_workspace"
        artifacts = {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("start-no-workspace")
        }
        assert "change_plan" not in artifacts


def _start_ready_run(temp_dir, task_id="managed-run"):
    return main(
        [
            "start",
            "--prompt",
            (
                "Title: Managed run\n"
                "Problem: Need lifecycle commands.\n"
                "Expected effect: pause for approval.\n"
                "Acceptance: status artifacts approve resume all work.\n"
            ),
            "--project-profile",
            "common-park",
            "--task-id",
            task_id,
            "--run-root",
            str(temp_dir),
        ]
    )


def test_cli_status_on_paused_start_run(capsys):
    with workspace_temp_dir() as temp_dir:
        assert _start_ready_run(temp_dir) == 0
        capsys.readouterr()

        code = main(["status", "--run-root", str(temp_dir)])

        assert code == 0
        output = capsys.readouterr().out
        assert "Current stage: human_approval" in output
        assert "Status: needs_human" in output
        assert "Workspace write performed: false" in output
        assert "Safe project policy: none" in output
        assert "Requirement intake status: READY_FOR_READONLY_INVESTIGATION" in output


def test_cli_chat_help_is_available(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["chat", "--help"])

    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert "chat" in output
    assert "--project-profile" in output
    assert "--session-id" in output
    assert "--resume-last" in output
    assert "HumanApproval" in output
    assert "safe_project_policy" in output


def test_cli_chat_basic_shell_inputs_do_not_enter_pm_intake(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("\n浣犲ソ\n??\nnihao\nhelp\nclear\ncls\n/clear\nexit\n"),
        )

        assert (
            main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"])
            == 0
        )

        output = capsys.readouterr().out
        assert "Please describe a readonly requirement" in output
        assert "Hello. I can help turn a readonly requirement" in output
        assert "Chat commands:" in output
        assert "Screen cleared. Session state is still preserved." in output
        assert "change_plan" not in output
        assert FileTaskStore(temp_dir).list() == []


def test_cli_chat_shell_response_is_not_printed_before_success_gate(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        def fail_success_gate(*args, **kwargs):
            raise RuntimeError("injected success gate failure")

        monkeypatch.setattr(cli_module, "_chat_success_response_gate", fail_success_gate)
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("help\n"))

        assert main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"]) == 1

        output = capsys.readouterr().out
        assert "Chat commands:" not in output


def test_cli_chat_request_transaction_and_attempt_identity(tmp_path):
    args = SimpleNamespace(
        root=str(tmp_path),
        session_root="",
        session_id="identity-thread",
        project_profile="common-park",
        user_id="local-default-user",
    )
    session = cli_module._chat_default_session(args)

    cli_module._chat_append_transcript(args, session, role="user", message="first message")
    first_request_key = session["current_request_idempotency_key"]
    first_transaction_id = session["current_transaction_id"]
    first_attempt_id = session["current_commit_attempt_id"]

    cli_module._chat_append_transcript(args, session, role="user", message="second message")
    assert session["current_request_idempotency_key"] != first_request_key
    assert session["current_transaction_id"] != first_transaction_id

    session["current_request_idempotency_key"] = first_request_key
    session["current_transaction_id"] = first_transaction_id
    session["current_commit_attempt_id"] = first_attempt_id
    session["current_task_id"] = "identity-thread-1"
    cli_module._chat_write_commit_receipt(
        args,
        session,
        commit_status="repair_required",
        failure_reason="injected repair",
        pending_commit_stage="conversation_registry",
    )

    cli_module._chat_append_transcript(args, session, role="user", message="first message")
    assert session["current_request_idempotency_key"] == first_request_key
    assert session["current_transaction_id"] == first_transaction_id
    assert session["current_commit_attempt_id"] != first_attempt_id
    assert session["current_retry_of_attempt_id"] == first_attempt_id


def test_cli_chat_general_answer_is_not_printed_before_success_gate(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        def fail_success_gate(*args, **kwargs):
            raise RuntimeError("injected general answer gate failure")

        monkeypatch.setattr(cli_module, "_chat_success_response_gate", fail_success_gate)
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("\u4f60\u8bd5\u8bd5\n"))

        assert main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"]) == 1

        output = capsys.readouterr().out
        assert "Answer backend (fake test-only):" not in output


def test_cli_chat_approval_success_is_not_printed_before_success_gate(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        args = SimpleNamespace(root=str(temp_dir), session_id="approval-thread", project_profile="common-park")
        session = cli_module._chat_default_session(args)
        session["current_task_id"] = "approval-thread-1"
        session["approval_confirmation"] = {"task_id": "approval-thread-1", "can_confirm": True}
        session["pending_user_action"] = "approval_safety_review"

        monkeypatch.setattr(cli_module, "_chat_load_session", lambda args: (session, ""))
        monkeypatch.setattr(cli_module, "_write_approval", lambda *args, **kwargs: None)
        monkeypatch.setattr(cli_module, "_resume_approved_run", lambda *args, **kwargs: None)
        monkeypatch.setattr(cli_module, "_chat_refresh_session_from_run", lambda *args, **kwargs: None)

        def fail_success_gate(*args, **kwargs):
            raise RuntimeError("injected approval gate failure")

        monkeypatch.setattr(cli_module, "_chat_success_response_gate", fail_success_gate)
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("confirm safe execution\n"))

        assert main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"]) == 1

        output = capsys.readouterr().out
        assert "Safe fixture flow approved and resumed." not in output


def test_cli_chat_reject_success_is_not_printed_before_success_gate(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        args = SimpleNamespace(root=str(temp_dir), session_id="reject-thread", project_profile="common-park")
        session = cli_module._chat_default_session(args)
        session["current_task_id"] = "reject-thread-1"

        monkeypatch.setattr(cli_module, "_chat_load_session", lambda args: (session, ""))
        monkeypatch.setattr(cli_module, "_write_approval", lambda *args, **kwargs: None)
        monkeypatch.setattr(cli_module, "_chat_refresh_session_from_run", lambda *args, **kwargs: None)

        def fail_success_gate(*args, **kwargs):
            raise RuntimeError("injected reject gate failure")

        monkeypatch.setattr(cli_module, "_chat_success_response_gate", fail_success_gate)
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("reject\n"))

        assert main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"]) == 1

        output = capsys.readouterr().out
        assert "rejected: decision recorded; workspace_write will not run." not in output


@pytest.mark.parametrize(
    ("stdin_text", "blocked_text"),
    [
        ("exit\n", "Chat session ended safely."),
        ("\x03\n", "Chat session ended safely."),
        ("status\n", "No current run. Submit a readonly requirement first."),
        ("artifacts\n", "No current artifacts. Submit a readonly requirement first."),
    ],
)
def test_cli_chat_basic_visible_responses_are_not_printed_before_success_gate(
    monkeypatch, capsys, stdin_text, blocked_text
):
    with workspace_temp_dir() as temp_dir:
        def fail_success_gate(*args, **kwargs):
            raise RuntimeError("injected visible response gate failure")

        monkeypatch.setattr(cli_module, "_chat_success_response_gate", fail_success_gate)
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO(stdin_text))

        assert main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"]) == 1

        output = capsys.readouterr().out
        assert blocked_text not in output


def test_cli_chat_control_exit_is_persisted_in_transcript(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("\x03\n"))

        assert main(["chat", "--run-root", str(temp_dir), "--session-id", "control-exit"]) == 0

        output = capsys.readouterr().out
        assert "Chat session ended safely." in output
        transcript_path = (
            temp_dir
            / "chat_sessions"
            / "conversations"
            / "control-exit"
            / "transcript.jsonl"
        )
        entries = [
            json.loads(line)
            for line in transcript_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [entry["role"] for entry in entries] == ["user", "assistant"]
        assert entries[-1]["event_type"] == "chat_control_exit"
        assert entries[-1]["message"] == "Chat session ended safely."


def test_cli_chat_approval_summary_is_not_printed_before_success_gate(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        args = SimpleNamespace(root=str(temp_dir), session_id="approval-summary-thread", project_profile="common-park")
        session = cli_module._chat_default_session(args)
        session["current_task_id"] = "approval-summary-thread-1"

        monkeypatch.setattr(cli_module, "_chat_load_session", lambda args: (session, ""))
        monkeypatch.setattr(cli_module, "_chat_status_summary", lambda *args, **kwargs: "status summary")
        monkeypatch.setattr(cli_module, "_chat_policy_blocker_summary", lambda *args, **kwargs: "policy summary")
        monkeypatch.setattr(cli_module, "_chat_approval_safety_summary", lambda *args, **kwargs: ("safety summary", True))

        def fail_success_gate(*args, **kwargs):
            raise RuntimeError("injected approval summary gate failure")

        monkeypatch.setattr(cli_module, "_chat_success_response_gate", fail_success_gate)
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("approve\n"))

        assert main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"]) == 1

        output = capsys.readouterr().out
        assert "Approval safety summary:" not in output
        assert "status summary" not in output
        assert "safety summary" not in output


def test_cli_chat_commit_receipt_gate_rejects_corruption_and_mismatch(tmp_path):
    args = SimpleNamespace(
        root=str(tmp_path),
        session_root="",
        session_id="gate-thread",
        project_profile="common-park",
        user_id="local-default-user",
    )
    session = cli_module._chat_default_session(args)
    requirement_ref = tmp_path / "requirement_snapshot.json"
    requirement_ref.write_text('{"requirement":"ok"}', encoding="utf-8")
    open_question_ref = tmp_path / "open_question.json"
    open_question_ref.write_text('{"question":"ok"}', encoding="utf-8")
    session["requirement_snapshot_refs"] = [str(requirement_ref)]
    session["open_question_refs"] = [str(open_question_ref)]
    cli_module._chat_append_transcript(args, session, role="user", message="help")
    cli_module._chat_append_transcript(
        args,
        session,
        role="assistant",
        message="Chat commands:",
        event_type="shell_response",
    )
    cli_module._chat_save_session(args, session)
    receipt_path = (
        Path(args.root)
        / "chat_sessions"
        / "conversations"
        / "gate-thread"
        / "conversation_commit_receipt.json"
    )

    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is True, reason

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    repair_receipt = {**receipt, "commit_status": "repair_required"}
    receipt_path.write_text(json.dumps(repair_receipt), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_not_committed"

    mismatched_receipt = {**receipt, "request_idempotency_key": "wrong", "idempotency_key": "wrong"}
    receipt_path.write_text(json.dumps(mismatched_receipt), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_request_idempotency_key_mismatch"

    idempotency_mismatch = {**receipt, "idempotency_key": "wrong"}
    receipt_path.write_text(json.dumps(idempotency_mismatch), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_idempotency_key_mismatch"

    pending_stage = {**receipt, "pending_commit_stage": "conversation_registry"}
    receipt_path.write_text(json.dumps(pending_stage), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_pending_commit_stage_not_empty"

    repair_flag = {**receipt, "repair_required": True}
    receipt_path.write_text(json.dumps(repair_flag), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_repair_required_not_false"

    bad_sha = json.loads(json.dumps(receipt))
    bad_sha["sha256"]["session"] = ""
    receipt_path.write_text(json.dumps(bad_sha), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_missing_sha:session"

    tampered_session = json.loads(json.dumps(receipt))
    receipt_path.write_text(json.dumps(tampered_session), encoding="utf-8")
    session_ref = Path(receipt["refs"]["session_ref"])
    original_session_text = session_ref.read_text(encoding="utf-8")
    session_ref.write_text(original_session_text + "\n", encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_sha_mismatch:session"
    session_ref.write_text(original_session_text, encoding="utf-8")

    bad_boundary = json.loads(json.dumps(receipt))
    bad_boundary["event_log_commit_boundary"]["commit_attempt_id"] = "wrong"
    receipt_path.write_text(json.dumps(bad_boundary), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_event_log_boundary_scope_mismatch:commit_attempt_id"

    missing_requirement_sha = json.loads(json.dumps(receipt))
    missing_requirement_sha["sha256"]["requirement_snapshots"] = {}
    receipt_path.write_text(json.dumps(missing_requirement_sha), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_ref_sha_set_mismatch:requirement_snapshot"

    tampered_requirement = json.loads(json.dumps(receipt))
    receipt_path.write_text(json.dumps(tampered_requirement), encoding="utf-8")
    original_requirement_text = requirement_ref.read_text(encoding="utf-8")
    requirement_ref.write_text('{"requirement":"tampered"}', encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason.startswith("receipt_sha_mismatch:requirement_snapshot:")
    requirement_ref.write_text(original_requirement_text, encoding="utf-8")

    missing_open_question = json.loads(json.dumps(receipt))
    receipt_path.write_text(json.dumps(missing_open_question), encoding="utf-8")
    open_question_ref.unlink()
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason.startswith("receipt_ref_missing_file:open_question:")
    open_question_ref.write_text('{"question":"ok"}', encoding="utf-8")

    event_log_ref = Path(receipt["refs"]["persistence_event_log_ref"])
    original_event_log_text = event_log_ref.read_text(encoding="utf-8")
    original_events = [
        json.loads(line)
        for line in original_event_log_text.splitlines()
        if line.strip()
    ]
    boundary_sequence = receipt["event_log_commit_boundary"]["sequence"]
    boundary_index = next(
        index
        for index, event in enumerate(original_events)
        if event["sequence"] == boundary_sequence
    )

    tampered_events = json.loads(json.dumps(original_events))
    tampered_events[boundary_index]["event_type"] = "commit_receipt_rewritten"
    event_log_ref.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False, sort_keys=True) for event in tampered_events) + "\n",
        encoding="utf-8",
    )
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_event_log_boundary_canonical_hash_mismatch"

    tampered_events = json.loads(json.dumps(original_events))
    tampered_events[boundary_index]["extra"]["commit_status"] = "tampered"
    event_log_ref.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False, sort_keys=True) for event in tampered_events) + "\n",
        encoding="utf-8",
    )
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_event_log_boundary_canonical_hash_mismatch"

    tampered_events = json.loads(json.dumps(original_events))
    tampered_events[boundary_index]["extra"]["commit_status"] = "tampered"
    tampered_events[boundary_index]["event_hash"] = cli_module._chat_persistence_event_hash(
        tampered_events[boundary_index]
    )
    event_log_ref.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False, sort_keys=True) for event in tampered_events) + "\n",
        encoding="utf-8",
    )
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_event_log_boundary_hash_mismatch"

    tampered_events = json.loads(json.dumps(original_events))
    tampered_events[boundary_index]["previous_event_hash"] = "wrong"
    tampered_events[boundary_index]["event_hash"] = cli_module._chat_persistence_event_hash(
        tampered_events[boundary_index]
    )
    previous_hash_receipt = json.loads(json.dumps(receipt))
    previous_hash_receipt["event_log_commit_boundary"]["event_hash"] = tampered_events[boundary_index]["event_hash"]
    previous_hash_receipt["event_log_commit_boundary"]["previous_event_hash"] = "wrong"
    receipt_path.write_text(json.dumps(previous_hash_receipt), encoding="utf-8")
    event_log_ref.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False, sort_keys=True) for event in tampered_events) + "\n",
        encoding="utf-8",
    )
    ready, reason = cli_module._chat_commit_receipt_success_ready(receipt_path, session=session, args=args)
    assert ready is False
    assert reason == "receipt_event_log_boundary_previous_hash_mismatch"

    event_log_ref.write_text(original_event_log_text, encoding="utf-8")
    task_session = {**session, "current_task_id": "gate-thread-1", "last_stage": "human_approval"}
    task_missing_requirement = json.loads(json.dumps(receipt))
    task_missing_requirement["task_id"] = "gate-thread-1"
    task_missing_requirement["refs"]["requirement_snapshot_refs"] = []
    task_missing_requirement["sha256"]["requirement_snapshots"] = {}
    receipt_path.write_text(json.dumps(task_missing_requirement), encoding="utf-8")
    ready, reason = cli_module._chat_commit_receipt_success_ready(
        receipt_path,
        session=task_session,
        args=args,
    )
    assert ready is False
    assert reason == "receipt_missing_required_requirement_snapshot_refs"

    task_missing_questions = json.loads(json.dumps(receipt))
    task_missing_questions["task_id"] = "gate-thread-1"
    task_missing_questions["refs"]["open_question_refs"] = []
    task_missing_questions["sha256"]["open_questions"] = {}
    receipt_path.write_text(json.dumps(task_missing_questions), encoding="utf-8")
    clarification_session = {
        **task_session,
        "last_stage": "needs_clarification",
        "pending_user_action": "answer_clarification",
    }
    ready, reason = cli_module._chat_commit_receipt_success_ready(
        receipt_path,
        session=clarification_session,
        args=args,
    )
    assert ready is False
    assert reason == "receipt_missing_required_open_question_refs"

    no_task_receipt = json.loads(json.dumps(receipt))
    no_task_receipt["task_id"] = ""
    no_task_receipt["refs"]["requirement_snapshot_refs"] = []
    no_task_receipt["sha256"]["requirement_snapshots"] = {}
    no_task_receipt["refs"]["open_question_refs"] = []
    no_task_receipt["sha256"]["open_questions"] = {}
    receipt_path.write_text(json.dumps(no_task_receipt), encoding="utf-8")
    no_task_session = {**session, "current_task_id": "", "task_id": "", "last_stage": "", "pending_user_action": ""}
    ready, reason = cli_module._chat_commit_receipt_success_ready(
        receipt_path,
        session=no_task_session,
        args=args,
    )
    assert ready is True, reason


def test_cli_chat_general_conversation_uses_fake_answer_backend(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "\u4f60\u8bd5\u8bd5\n"
                "\u8bf4\u82f1\u6587\n"
                "\u8bf4\u4e2d\u6587\n"
                "\u4f60\u80fd\u505a\u4ec0\u4e48\n"
                "???\n"
                "?????\n"
                "exit\n"
            ),
        )

        assert (
            main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"])
            == 0
        )

        output = capsys.readouterr().out
        assert output.count("Answer backend (fake test-only):") == 6
        assert "Clarification needed:" not in output
        assert FileTaskStore(temp_dir).list() == []
        session_path = temp_dir / "chat_sessions" / "chat.json"
        session = json.loads(session_path.read_text(encoding="utf-8"))
        assert session["last_answer_backend"] == "fake"
        assert "Answer backend (fake test-only):" in session["last_answer_summary"]
        assert session["last_answer_metadata"] == {
            "backend_selected": "fake",
            "backend_used": "fake",
            "sdk_call_attempted": False,
            "sdk_call_succeeded": False,
            "fallback_used": False,
            "fake_backend_used": True,
            "input_received": "?????",
            "input_received_exact": True,
        }


def test_cli_chat_short_nontask_messages_use_answer_backend(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("\u670d\u4e86\n66\n\u6211\u7684\u9879\u76ee\nexit\n"),
        )

        assert (
            main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"])
            == 0
        )

        output = capsys.readouterr().out
        assert output.count("Answer backend (fake test-only):") == 3
        assert "Clarification needed:" not in output
        assert FileTaskStore(temp_dir).list() == []


def test_cli_chat_input_file_preserves_utf8_general_conversation(capsys):
    with workspace_temp_dir() as temp_dir:
        input_file = temp_dir / "chat-input.txt"
        input_file.write_text("\u4f60\u8bd5\u8bd5\nexit\n", encoding="utf-8")

        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--chat-backend",
                    "fake",
                    "--chat-input-file",
                    str(input_file),
                ]
            )
            == 0
        )

        output = capsys.readouterr().out
        assert "Answer backend (fake test-only):" in output
        assert FileTaskStore(temp_dir).list() == []
        session = json.loads(
            (temp_dir / "chat_sessions" / "chat.json").read_text(encoding="utf-8")
        )
        assert session["last_answer_metadata"]["input_received"] == "\u4f60\u8bd5\u8bd5"
        assert session["last_answer_metadata"]["input_received_exact"] is True


def test_cli_chat_codex_answer_backend_unavailable_does_not_fallback(
    monkeypatch, capsys
):
    def fake_load_sdk():
        raise RuntimeError("missing sdk")

    monkeypatch.setattr(
        cli_module.CodexPythonSdkExecutor,
        "_load_sdk",
        staticmethod(fake_load_sdk),
    )
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("浣犺兘鍋氫粈涔圽nexit\n"))

        assert (
            main(["chat", "--run-root", str(temp_dir), "--chat-backend", "codex"])
            == 0
        )

        output = capsys.readouterr().out
        assert "Codex SDK conversation backend unavailable" in output
        assert "Clarification needed:" not in output
        assert FileTaskStore(temp_dir).list() == []
        session = json.loads(
            (temp_dir / "chat_sessions" / "chat.json").read_text(encoding="utf-8")
        )
        assert session["last_answer_metadata"] == {
            "backend_selected": "codex",
            "backend_used": "codex",
            "model": "gpt-5.3-codex-spark",
            "reasoning_effort": "low",
            "sdk_call_attempted": True,
            "sdk_call_succeeded": False,
            "fallback_used": False,
            "fake_backend_used": False,
            "input_received": "浣犺兘鍋氫粈涔圽nexit",
            "input_received_exact": True,
        }


def test_cli_chat_readonly_prompt_creates_run_and_shows_status(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "\u8bf7\u53ea\u8bfb\u5ba1\u67e5\u6587\u6863\u548c CLI help "
                "\u662f\u5426\u4e00\u81f4\uff0c\u4e0d\u4fee\u6539\u4ee3\u7801\n"
                "\u5f00\u59cb\n"
                "\u67e5\u770b\u72b6\u6001\n"
                "\u770b\u8ba1\u5212\n"
                "exit\n"
            ),
        )

        code = main(
            [
                "chat",
                "--run-root",
                str(temp_dir),
                "--project-profile",
                "common-park",
                "--session-id",
                "chat-readonly",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "workspace_write_performed=false" in output
        assert "Task card:" in output
        assert "task_id/session_id: chat-readonly-1 / chat-readonly" in output
        assert "change_plan:" in output
        assert "next_actions:" in output
        task = FileTaskStore(temp_dir).load("chat-readonly-1")
        assert task.current_stage == "human_approval"


def test_cli_chat_requirement_followup_uses_artifacts_not_answer_backend(capsys):
    with workspace_temp_dir() as temp_dir:
        input_file = temp_dir / "chat-input.txt"
        input_file.write_text(
            "需求: AI-200 COSCO 舱单导入包装说明复数映射; "
            "目标: 找出代码差异并给出最小改造方案\n"
            "这个需求需要如何开发，怎么改呢？\n"
            "exit\n",
            encoding="utf-8",
        )

        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--chat-backend",
                    "fake",
                    "--chat-input-file",
                    str(input_file),
                    "--project-profile",
                    "common-park",
                ]
            )
            == 0
        )

        output = capsys.readouterr().out
        assert "Requirement context captured." in output
        assert "AI-200 requirement answer card" in output
        assert "issue_id: AI-200" in output
        assert "Current behavior:" in output
        assert "Expected behavior:" in output
        assert "Gaps / differences:" in output
        assert "Minimal change plan:" in output
        assert "workspace_write_performed=false" in output
        assert "followup_router_used=true" not in output
        assert "Answer backend (fake test-only):" not in output
        session = json.loads(
            (temp_dir / "chat_sessions" / "chat.json").read_text(encoding="utf-8")
        )
        assert session["last_answer_backend"] == "requirement_followup"
        assert session["last_answer_metadata"]["followup_router_used"] is True
        assert session["last_answer_metadata"]["general_answer_backend_used"] is False
        assert session["last_answer_metadata"]["memory_pack_used"] is True
        assert (
            session["last_answer_metadata"]["memory_pack_reason"]
            == "memory_pack_generated_from_requirement_context"
        )
        assert session["last_answer_metadata"]["memory_summary_count"] >= 1
        assert session["last_answer_metadata"]["issue_id"] == "AI-200"
        assert session["last_answer_metadata"]["current_run_root"] == str(temp_dir)
        assert session["last_answer_metadata"]["inspected_files_summary_present"] is True
        assert session["last_answer_metadata"]["product_answer_card_present"] is True
        assert session["last_answer_metadata"]["debug_field_dump_hidden"] is True
        assert session["last_answer_metadata"]["minimal_change_plan_present"] is True
        artifacts = {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("chat-1")
        }
        assert "memory_pack" in artifacts
        assert FileTaskStore(temp_dir).list()


def test_cli_chat_linear_url_fetches_requirement_before_context(monkeypatch, capsys):
    def fake_fetch(url, *, api_key_env="LINEAR_API_KEY"):
        assert url == "https://linear.app/cstarnext/issue/AI-200/demo"
        assert api_key_env == "LINEAR_API_KEY"
        return (
            "Title: RTMS COSCO package plural mapping\n"
            "Goal: Map COSCO package plurals to canonical package descriptions.\n"
            "Background:\n"
            "COSCO manifest import needs plural package descriptions mapped.\n"
            "Scope:\n"
            "- Linear issue: AI-200\n"
            "- Status: In Progress\n"
            "- Assignee: Ada\n"
            "- Labels: rtms, cosco\n"
            "Acceptance:\n"
            "- cartons maps to Carton\n"
        )

    monkeypatch.setattr(cli_module, "_fetch_linear_issue_content", fake_fetch)
    with workspace_temp_dir() as temp_dir:
        input_file = temp_dir / "chat-input.txt"
        input_file.write_text(
            "https://linear.app/cstarnext/issue/AI-200/demo\nexit\n",
            encoding="utf-8",
        )

        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--chat-backend",
                    "fake",
                    "--chat-input-file",
                    str(input_file),
                ]
            )
            == 0
        )

        output = capsys.readouterr().out
        assert "我已读取 AI-200" in output
        assert "fetch_status=success" in output
        assert "是否开始只读排查" in output
        snapshot = FileArtifactStore(temp_dir).read_artifact("chat-1", "requirement_snapshot")
        assert snapshot.content["source_type"] == "linear"
        assert snapshot.content["fetch_attempted"] is True
        assert snapshot.content["fetch_status"] == "success"
        assert snapshot.content["issue_id"] == "AI-200"
        assert snapshot.content["status"] == "In Progress"
        assert snapshot.content["assignee"] == "Ada"
        assert snapshot.content["labels"] == ["rtms", "cosco"]
        assert "cartons maps to Carton" in snapshot.content["acceptance_criteria"]


def test_cli_chat_linear_url_fetch_failure_blocks_without_plan(monkeypatch, capsys):
    def fake_fetch(url, *, api_key_env="LINEAR_API_KEY"):
        raise ValueError("LINEAR_API_KEY is required to fetch Linear issue content")

    monkeypatch.setattr(cli_module, "_fetch_linear_issue_content", fake_fetch)
    with workspace_temp_dir() as temp_dir:
        input_file = temp_dir / "chat-input.txt"
        input_file.write_text(
            "https://linear.app/cstarnext/issue/AI-200/demo\nexit\n",
            encoding="utf-8",
        )

        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--chat-backend",
                    "fake",
                    "--chat-input-file",
                    str(input_file),
                ]
            )
            == 0
        )

        output = capsys.readouterr().out
        assert "Linear requirement fetch blocked." in output
        assert "fetch_attempted=true" in output
        assert "fetch_status: unavailable" in output
        assert "current_will_not_generate_code_plan=true" in output
        artifacts = FileArtifactStore(temp_dir).list_artifacts("chat-1")
        schemas = {artifact.schema for artifact in artifacts}
        assert "change_plan" not in schemas
        snapshot = FileArtifactStore(temp_dir).read_artifact("chat-1", "requirement_snapshot")
        assert snapshot.content["source_type"] == "linear"
        assert snapshot.content["fetch_attempted"] is True
        assert snapshot.content["fetch_status"] == "unavailable"
        assert snapshot.content["issue_id"] == "AI-200"
        assert snapshot.content["blocked_no_fake_plan"] is True


def test_cli_chat_vague_prompt_uses_clarification(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("\u5e2e\u6211\u4f18\u5316\u4e00\u4e0b\nexit\n"),
        )

        assert (
            main(["chat", "--run-root", str(temp_dir), "--chat-backend", "fake"])
            == 0
        )
        output = capsys.readouterr().out
        assert "Clarification needed:" in output
        assert "No fake change_plan; no workspace_write." in output
        assert "Answer backend (fake test-only):" not in output
        assert FileTaskStore(temp_dir).list() == []


def test_cli_requirement_workflow_preflight_positive_fixture_ready(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(["requirement-workflow-preflight", "--root", str(temp_dir)])

        output = capsys.readouterr().out
        assert code == 0
        assert "readiness_status: READY_FOR_REAL_READONLY_DOGFOOD" in output
        assert "memory_pack_used: true" in output
        assert "workspace_write_performed: false" in output
        assert "missing_artifacts: none" in output
        assert "blockers: none" in output


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("no-memory", "missing_memory_pack"),
        ("irrelevant-file", "irrelevant_or_missing_inspected_files"),
        ("generic-plan", "generic_plan_or_template_detected"),
        ("missing-change-plan", "missing_change_plan"),
        ("ordinary-chat-fallback", "ordinary_chat_fallback_detected"),
    ],
)
def test_cli_requirement_workflow_preflight_negative_fixtures_block(
    case,
    expected,
    capsys,
):
    code = main(["requirement-workflow-preflight", "--negative-case", case])

    output = capsys.readouterr().out
    assert code == 0
    assert "readiness_status: NOT_READY" in output
    assert expected in output


def test_cli_chat_real_readonly_profile_blocks_approval(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        registry = temp_dir / "project-registry.json"
        workspace = temp_dir / "rtms-order-service"
        workspace.mkdir()
        (workspace / "pom.xml").write_text("<project />\n", encoding="utf-8")
        (workspace / "src" / "main" / "java").mkdir(parents=True)
        assert (
            main(
                [
                    "project-registry-bind",
                    "--registry",
                    str(registry),
                    "--project-id",
                    "rtms-order-service",
                    "--workspace-id",
                    "rtms-local-readonly",
                    "--workspace-root",
                    str(workspace),
                    "--readonly-profile",
                    "--project-kind",
                    "rtms",
                ]
            )
            == 0
        )
        capsys.readouterr()
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "Title: RTMS readonly package mapping; Problem: RTMS package mapping needs readonly analysis; Expected effect: produce a safe read-only plan; Acceptance: no workspace_write\n"
                "\u5f00\u59cb\n"
                "\u6279\u51c6\u6267\u884c\n"
                "exit\n"
            ),
        )

        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--project-profile",
                    "rtms-order-service",
                    "--project-registry",
                    str(registry),
                    "--session-id",
                    "chat-rtms",
                ]
            )
            == 0
        )
        output = capsys.readouterr().out
        assert "safe_execution_enabled=false" in output
        assert "workspace_write" in output
        assert "HumanApproval" in output
        schemas = {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("chat-rtms-1")
        }
        assert "workspace_write_result" not in schemas


def test_cli_chat_approval_requires_confirmation_then_resumes_fixture(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "Title: Approval UX readonly inspect; Problem: approval UX needs review; "
                "Expected effect: produce safe plan; Acceptance: safe PM guidance exists\n"
                "start\n"
                "approve\n"
                "confirm safe execution\n"
                "exit\n"
            ),
        )

        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--project-profile",
                    "common-park",
                    "--session-id",
                    "approval-safe",
                ]
            )
            == 0
        )
        output = capsys.readouterr().out
        assert "Approval safety summary:" in output
        assert "Task card:" in output
        assert "current_run_root" in output
        assert "current_task_id" in output
        assert "current_stage/checkpoint" in output
        assert "workspace_write_performed=false" in output
        assert "project_profile/project_kind: common-park / fixture" in output
        assert "execution_mode: fake" in output
        assert "safe_execution_enabled=true" in output
        assert "allowed_write_paths:" in output
        assert "forbidden_paths:" in output
        assert "fixture_common_park_fake=true" in output
        assert "real_project_readonly_blocked=false" in output
        assert "Safe fixture flow approved and resumed." in output
        task = FileTaskStore(temp_dir).load("approval-safe-1")
        assert task.current_stage == "done"
        artifacts = FileArtifactStore(temp_dir).list_artifacts("approval-safe-1")
        schemas = {artifact.schema for artifact in artifacts}
        assert "human_approval_record" in schemas
        assert "workspace_write_result" in schemas
        workspace_write = next(
            artifact
            for artifact in artifacts
            if artifact.schema == "workspace_write_result"
        )
        assert workspace_write.content["workspace_write_performed"] is False


def test_cli_chat_approval_reject_cancels_without_resume(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "Title: Approval UX readonly inspect; Problem: approval UX needs review; "
                "Expected effect: produce safe plan; Acceptance: safe PM guidance exists\n"
                "start\n"
                "approve\n"
                "reject\n"
                "exit\n"
            ),
        )

        assert main(["chat", "--run-root", str(temp_dir), "--session-id", "approval-reject"]) == 0
        output = capsys.readouterr().out
        assert "Approval safety summary:" in output
        assert "Task card:" in output
        assert "workspace_write" in output
        task = FileTaskStore(temp_dir).load("approval-reject-1")
        assert task.current_stage == "human_approval"
        artifacts = FileArtifactStore(temp_dir).list_artifacts("approval-reject-1")
        approval = next(
            artifact
            for artifact in artifacts
            if artifact.schema == "human_approval_record"
        )
        assert approval.content["approved"] is False
        assert "workspace_write_result" not in {artifact.schema for artifact in artifacts}


def test_cli_chat_real_readonly_confirmation_still_no_write(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        registry = temp_dir / "project-registry.json"
        workspace = temp_dir / "rtms-order-service"
        workspace.mkdir()
        (workspace / "pom.xml").write_text("<project />\n", encoding="utf-8")
        (workspace / "src" / "main" / "java").mkdir(parents=True)
        assert (
            main(
                [
                    "project-registry-bind",
                    "--registry",
                    str(registry),
                    "--project-id",
                    "rtms-order-service",
                    "--workspace-id",
                    "rtms-local-readonly",
                    "--workspace-root",
                    str(workspace),
                    "--readonly-profile",
                    "--project-kind",
                    "rtms",
                ]
            )
            == 0
        )
        capsys.readouterr()
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "Title: RTMS readonly inspect; Problem: package mapping needs review; "
                "Expected effect: produce safe plan; Acceptance: no workspace write\n"
                "start\n"
                "approve\n"
                "confirm safe execution\n"
                "exit\n"
            ),
        )
        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--project-profile",
                    "rtms-order-service",
                    "--project-registry",
                    str(registry),
                    "--session-id",
                    "approval-rtms",
                ]
            )
            == 0
        )
        output = capsys.readouterr().out
        assert "Approval safety summary:" in output
        assert "Task card:" in output
        assert "safe_execution_enabled=false" in output
        assert "real_project_readonly_blocked=true" in output
        assert "Approval is not ready" in output
        schemas = {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("approval-rtms-1")
        }
        assert "workspace_write_result" not in schemas


def test_cli_chat_session_restore_keeps_pending_approval_guard(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "Title: Approval UX readonly inspect; Problem: approval UX needs review; "
                "Expected effect: produce safe plan; Acceptance: safe PM guidance exists\n"
                "start\n"
                "approve\n"
                "exit\n"
            ),
        )
        assert main(["chat", "--run-root", str(temp_dir), "--session-id", "approval-session"]) == 0
        capsys.readouterr()
        session_path = temp_dir / "chat_sessions" / "approval-session.json"
        session = json.loads(session_path.read_text(encoding="utf-8"))
        assert session["pending_user_action"] == "approval_safety_review"
        assert session["approval_confirmation"]["can_confirm"] is True

        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("confirm safe execution\nexit\n"),
        )
        assert main(["chat", "--run-root", str(temp_dir), "--session-id", "approval-session"]) == 0
        output = capsys.readouterr().out
        assert "approval-session" in output
        assert "Safe fixture flow approved and resumed." in output
        session = json.loads(session_path.read_text(encoding="utf-8"))
        assert "Task card:" in session["last_task_card_summary"]
        task = FileTaskStore(temp_dir).load("approval-session-1")
        assert task.current_stage == "done"


def test_cli_chat_task_card_for_clarification(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("readonly inspect\nstart\nexit\n"),
        )

        assert main(["chat", "--run-root", str(temp_dir), "--session-id", "clarify-card"]) == 0
        output = capsys.readouterr().out
        assert "Task card:" in output
        assert "current_stage/checkpoint: needs_clarification" in output
        assert "clarification:" in output
        assert "no change_plan is fabricated" in output


def test_cli_chat_persists_and_restores_session(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "\u8bf7\u53ea\u8bfb\u5ba1\u67e5\u6587\u6863\u548c CLI help "
                "\u662f\u5426\u4e00\u81f4\uff0c\u4e0d\u4fee\u6539\u4ee3\u7801\n"
                "\u5f00\u59cb\n"
                "exit\n"
            ),
        )
        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--session-id",
                    "persisted",
                ]
            )
            == 0
        )
        capsys.readouterr()
        session_path = temp_dir / "chat_sessions" / "persisted.json"
        session = json.loads(session_path.read_text(encoding="utf-8"))
        assert session["session_id"] == "persisted"
        assert session["current_task_id"] == "persisted-1"
        assert session["last_stage"] == "human_approval"
        assert session["workspace_write_performed"] is False
        assert "last_status_summary" in session
        assert "raw" not in json.dumps(session).lower()

        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("\u67e5\u770b\u72b6\u6001\n\u770b\u8ba1\u5212\nexit\n"),
        )
        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--session-id",
                    "persisted",
                ]
            )
            == 0
        )
        output = capsys.readouterr().out
        assert "persisted" in output
        assert "change_plan:" in output


def test_cli_chat_conversation_registry_open_and_transcript(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "Please readonly inspect docs and CLI help consistency without modifying code\n"
                "start\n"
                "exit\n"
            ),
        )
        assert main(["chat", "--run-root", str(temp_dir), "--session-id", "conv-a"]) == 0
        capsys.readouterr()

        session_path = temp_dir / "chat_sessions" / "conv-a.json"
        session = json.loads(session_path.read_text(encoding="utf-8"))
        assert session["conversation_id"] == "conv-a"
        assert session["current_task_id"] == "conv-a-1"
        assert session["project_id"] == "common-park"
        assert len(session["transcript"]) >= 3
        assert session["transcript"][0]["role"] == "user"
        assert session["transcript"][0]["message"].startswith("Please readonly inspect")
        assert any(item["role"] == "assistant" for item in session["transcript"])
        assert session["checkpoint_status"] in {"present", "absent"}

        assert main(["chat-list", "--run-root", str(temp_dir)]) == 0
        list_output = capsys.readouterr().out
        assert "conv-a" in list_output
        assert "waiting_user_input" in list_output

        assert main(["chat-open", "--run-root", str(temp_dir), "--conversation-id", "conv-a"]) == 0
        open_output = capsys.readouterr().out
        assert "conversation_id: conv-a" in open_output
        assert "task_id: conv-a-1" in open_output
        assert "transcript_turns:" in open_output


def test_cli_chat_conversation_id_continue_uses_append_only_transcript(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("help\nexit\n"),
        )
        assert main(["chat", "--run-root", str(temp_dir), "--conversation-id", "thread-a"]) == 0
        capsys.readouterr()
        transcript_path = temp_dir / "chat_sessions" / "conversations" / "thread-a" / "transcript.jsonl"
        first_lines = transcript_path.read_text(encoding="utf-8").splitlines()
        first_entries = [json.loads(line) for line in first_lines]
        assert [entry["sequence"] for entry in first_entries] == [1, 2, 3, 4]
        assert first_entries[0]["previous_entry_hash"] == ""
        for previous, current in zip(first_entries, first_entries[1:]):
            assert current["previous_entry_hash"] == previous["entry_hash"]

        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("status\nexit\n"),
        )
        assert main(["chat", "--run-root", str(temp_dir), "--conversation-id", "thread-a"]) == 0
        capsys.readouterr()
        second_entries = [
            json.loads(line)
            for line in transcript_path.read_text(encoding="utf-8").splitlines()
        ]
        assert len(second_entries) > len(first_entries)
        assert second_entries[: len(first_entries)] == first_entries
        assert [entry["sequence"] for entry in second_entries] == list(range(1, len(second_entries) + 1))

        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("status\nexit\n"),
        )
        assert main(["chat-open", "--run-root", str(temp_dir), "--conversation-id", "thread-a", "--continue"]) == 0
        capsys.readouterr()
        third_entries = [
            json.loads(line)
            for line in transcript_path.read_text(encoding="utf-8").splitlines()
        ]
        assert third_entries[: len(second_entries)] == second_entries


def test_cli_chat_user_project_isolation(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("help\nexit\n"))
        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--conversation-id",
                    "private-thread",
                    "--user-id",
                    "user-a",
                    "--project-profile",
                    "common-park",
                ]
            )
            == 0
        )
        capsys.readouterr()

        assert main(["chat-list", "--run-root", str(temp_dir), "--user-id", "user-a"]) == 0
        assert "private-thread" in capsys.readouterr().out
        assert main(["chat-list", "--run-root", str(temp_dir), "--user-id", "user-b"]) == 0
        assert "private-thread" not in capsys.readouterr().out

        assert (
            main(
                [
                    "chat-open",
                    "--run-root",
                    str(temp_dir),
                    "--conversation-id",
                    "private-thread",
                    "--user-id",
                    "user-b",
                ]
            )
            == 1
        )
        assert "different user_id" in capsys.readouterr().err


def test_cli_chat_registry_preserves_needs_human_status_buckets():
    with workspace_temp_dir() as temp_dir:
        cases = [
            ("clarify-thread", "clarification_in_progress", "await_user_answer", "waiting_user_input"),
            (
                "confirm-thread",
                "requirement_ready_for_confirmation",
                "await_requirement_confirmation",
                "waiting_requirement_confirmation",
            ),
            ("plan-thread", "implementation_plan_confirmation", "await_plan_confirmation", "waiting_plan_confirmation"),
            ("approval-thread", "waiting_approval", "await_start_approval", "waiting_approval"),
        ]
        for conversation_id, stage, pending, expected_bucket in cases:
            args = cli_module.argparse.Namespace(
                root=str(temp_dir),
                run_root=str(temp_dir),
                session_root=None,
                session_id=conversation_id,
                conversation_id=conversation_id,
                user_id="local-default-user",
                project_profile="common-park",
            )
            task_id = f"{conversation_id}-1"
            FileTaskStore(temp_dir).save(
                TaskSession(task_id=task_id, current_stage=stage, status=TaskStatus.NEEDS_HUMAN)
            )
            session = cli_module._chat_default_session(args)
            session["current_task_id"] = task_id
            session["last_stage"] = stage
            session["pending_user_action"] = pending
            cli_module._chat_save_session(args, session)

        registry = json.loads(
            (temp_dir / "chat_sessions" / "conversation_registry.json").read_text(encoding="utf-8")
        )
        buckets = {item["conversation_id"]: item["status_bucket"] for item in registry["conversations"]}
        for conversation_id, _stage, _pending, expected_bucket in cases:
            assert buckets[conversation_id] == expected_bucket


def test_cli_chat_resume_last_and_missing_session(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("exit\n"))
        assert main(["chat", "--run-root", str(temp_dir), "--resume-last"]) == 0
        assert "chat session" in capsys.readouterr().out

        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO(
                "璇峰彧璇诲鏌ユ枃妗ｅ拰 CLI help 鏄惁涓€鑷达紝涓嶄慨鏀逛唬鐮乗n"
                "寮€濮媆n"
                "exit\n"
            ),
        )
        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--session-id",
                    "latest-one",
                ]
            )
            == 0
        )
        capsys.readouterr()
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("\u67e5\u770b\u72b6\u6001\nexit\n"),
        )
        assert main(["chat", "--run-root", str(temp_dir), "--resume-last"]) == 0
        output = capsys.readouterr().out
        assert "latest-one" in output


def test_cli_chat_corrupt_session_and_missing_run_are_clear(monkeypatch, capsys):
    with workspace_temp_dir() as temp_dir:
        session_dir = temp_dir / "chat_sessions"
        session_dir.mkdir()
        (session_dir / "broken.json").write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(cli_module.sys, "stdin", io.StringIO("exit\n"))
        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--session-id",
                    "broken",
                ]
            )
            == 0
        )
        assert "chat session" in capsys.readouterr().out

        (session_dir / "missing-run.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "session_id": "missing-run",
                    "current_run_root": str(temp_dir),
                    "current_task_id": "does-not-exist",
                    "last_intake_status": "",
                    "last_stage": "",
                    "pending_user_action": "",
                    "safety_state": "readonly_no_workspace_write",
                    "workspace_write_performed": False,
                    "conversation_summary": "",
                    "last_status_summary": "",
                    "last_artifact_summary": "",
                    "pending_prompt": "",
                    "counter": 1,
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            io.StringIO("\u67e5\u770b\u72b6\u6001\nexit\n"),
        )
        assert (
            main(
                [
                    "chat",
                    "--run-root",
                    str(temp_dir),
                    "--session-id",
                    "missing-run",
                ]
            )
            == 0
        )
        output = capsys.readouterr().out
        assert "does-not-exist" in output
        assert "run-root" in output


def test_cli_artifacts_lists_sanitized_summaries(capsys):
    with workspace_temp_dir() as temp_dir:
        assert _start_ready_run(temp_dir) == 0
        capsys.readouterr()

        assert main(["artifacts", "--run-root", str(temp_dir)]) == 0
        output = capsys.readouterr().out
        assert "requirement_source" in output
        assert "requirement_intake_result" in output
        assert "normalized_requirement" in output
        assert "change_plan" in output
        assert "content=" not in output

        assert main(["artifacts", "--run-root", str(temp_dir), "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["artifact_count"] >= 6
        assert all("content_keys" in artifact for artifact in payload["artifacts"])

        assert (
            main(
                [
                    "artifacts",
                    "--run-root",
                    str(temp_dir),
                    "--name",
                    "requirement_intake_result",
                    "--json",
                ]
            )
            == 0
        )
        filtered = json.loads(capsys.readouterr().out)
        assert [a["schema"] for a in filtered["artifacts"]] == [
            "requirement_intake_result"
        ]


def test_cli_approve_records_decision_without_resume(capsys):
    with workspace_temp_dir() as temp_dir:
        assert _start_ready_run(temp_dir) == 0
        capsys.readouterr()

        assert main(["approve", "--run-root", str(temp_dir), "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["decision"] == "approve"
        assert payload["status"]["approval_state"] == "approved"
        assert payload["status"]["workspace_write_performed"] is False
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "managed-run",
            "human_approval_record",
        )
        assert artifact.content["approved"] is True
        task = FileTaskStore(temp_dir).load("managed-run")
        assert task.current_stage == "human_approval"


def test_cli_resume_without_approval_is_rejected(capsys):
    with workspace_temp_dir() as temp_dir:
        assert _start_ready_run(temp_dir) == 0
        capsys.readouterr()

        code = main(["resume", "--run-root", str(temp_dir)])

        assert code == 1
        assert "resume requires an approval decision" in capsys.readouterr().err
        assert "workspace_write_result" not in {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("managed-run")
        }


def test_cli_resume_after_approval_runs_safe_fixture_closure(capsys):
    with workspace_temp_dir() as temp_dir:
        assert _start_ready_run(temp_dir) == 0
        capsys.readouterr()
        assert main(["approve", "--run-root", str(temp_dir)]) == 0
        capsys.readouterr()

        assert main(["resume", "--run-root", str(temp_dir), "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"]["status"] == "completed"
        assert payload["status"]["current_stage"] == "done"
        schemas = {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("managed-run")
        }
        assert "safe_project_policy" in schemas
        assert "workspace_write_result" in schemas
        assert "local_validation_result" in schemas
        assert "final_safe_conclusion" in schemas

        assert main(["status", "--run-root", str(temp_dir)]) == 0
        status_output = capsys.readouterr().out
        assert "Safe project policy: common-park / fake / kind=fixture / enabled=true" in status_output


def test_cli_reject_blocks_resume(capsys):
    with workspace_temp_dir() as temp_dir:
        assert _start_ready_run(temp_dir) == 0
        capsys.readouterr()
        assert (
            main(
                [
                    "approve",
                    "--run-root",
                    str(temp_dir),
                    "--decision",
                    "reject",
                    "--reason",
                    "scope too broad",
                ]
            )
            == 0
        )
        capsys.readouterr()

        code = main(["resume", "--run-root", str(temp_dir)])

        assert code == 1
        assert "rejected" in capsys.readouterr().err
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "managed-run",
            "human_approval_record",
        )
        assert artifact.content["approved"] is False
        assert artifact.content["reason"] == "scope too broad"


def test_cli_status_bad_run_root_returns_clear_error(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(["status", "--run-root", str(temp_dir)])

        assert code == 1
        assert "no tasks were found" in capsys.readouterr().err


def test_python_module_help_lists_run_management_commands():
    completed = subprocess.run(
        [sys.executable, "-m", "agent_workflow_sdk", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    for command in ("start", "chat", "status", "artifacts", "approve", "resume"):
        assert command in completed.stdout


def test_cli_start_keeps_backward_compatible_help(capsys):
    for command in (
        "start",
        "chat",
        "status",
        "artifacts",
        "approve",
        "resume",
        "run-requirement",
        "run-change-plan",
        "run-mock",
    ):
        with pytest.raises(SystemExit) as exc:
            main([command, "--help"])
        assert exc.value.code == 0
        assert command in capsys.readouterr().out


def test_cli_run_change_plan_fetches_linear_requirement(monkeypatch, capsys):
    def fake_fetch(url, *, api_key_env="LINEAR_API_KEY"):
        assert url == "https://linear.app/cstarnext/issue/AI-200/demo"
        return (
            "Title: RTMS COSCO package plural mapping\n"
            "Goal: Map COSCO package plurals to canonical package descriptions.\n"
            "Acceptance:\n"
            "- cartons maps to Carton\n"
            "- pieces maps to Piece\n"
        )

    monkeypatch.setattr(cli_module, "_fetch_linear_issue_content", fake_fetch)
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-change-plan",
                "examples/change_plan_rtms_pilot_workflow.json",
                "--task-id",
                "AI-200",
                "--root",
                str(temp_dir),
                "--requirement-url",
                "https://linear.app/cstarnext/issue/AI-200/demo",
                "--fetch-linear",
                "--target-file",
                "D:/IdeaProjects/rtms-order-service",
                "--feature-keyword",
                "cosco_package_unit_export",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Requirement fetch: yes" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "AI-200",
            "plan_changes-change_plan",
        )
        assert (
            artifact.content["summary"]
            == "Map COSCO package plurals to canonical package descriptions."
        )
        assert artifact.content["requirement_link"] == "https://linear.app/cstarnext/issue/AI-200/demo"
        assert "cartons maps to Carton" in artifact.content["acceptance_criteria"]
        capability_names = [
            item["name"] for item in artifact.content["capability_coverage"]
        ]
        assert "cosco_package_unit_export" in capability_names


def test_cli_run_change_plan_blocks_when_linear_fetch_fails(monkeypatch, capsys):
    def fake_fetch(url, *, api_key_env="LINEAR_API_KEY"):
        raise ValueError("LINEAR_API_KEY is required to fetch Linear issue content")

    monkeypatch.setattr(cli_module, "_fetch_linear_issue_content", fake_fetch)
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-change-plan",
                "examples/change_plan_rtms_pilot_workflow.json",
                "--task-id",
                "AI-200",
                "--root",
                str(temp_dir),
                "--requirement-url",
                "https://linear.app/cstarnext/issue/AI-200/demo",
                "--fetch-linear",
            ]
        )

        assert code == 1
        captured = capsys.readouterr()
        assert "Linear requirement fetch failed" in captured.err
        assert "change plan was not generated" in captured.err


def test_cli_project_registry_bind_and_resolve_readonly(capsys):
    with workspace_temp_dir() as temp_dir:
        registry = temp_dir / "project-registry.json"
        workspace = temp_dir / "workspace"
        workspace.mkdir()

        assert (
            main(
                [
                    "project-registry-bind",
                    "--registry",
                    str(registry),
                    "--project-id",
                    "sdk",
                    "--workspace-id",
                    "sdk-main",
                    "--workspace-root",
                    str(workspace),
                    "--requirement-host",
                    "linear.example.test",
                    "--requirement-path-prefix",
                    "/issue/",
                ]
            )
            == 0
        )
        capsys.readouterr()

        assert (
            main(
                [
                    "resolve-requirement-workspace",
                    "--registry",
                    str(registry),
                    "--requirement",
                    "\u9700\u6c42\u94fe\u63a5\uff1ahttps://linear.example.test/issue/ABC-1",
                    "--sandbox",
                    "read_only",
                ]
            )
            == 0
        )
        output = json.loads(capsys.readouterr().out)
        assert output["ok"] is True
        assert output["worktree_action"] == "none"
        assert output["workspace"]["workspace_id"] == "sdk-main"


def test_cli_project_registry_bind_readonly_profile_blocks_workspace_write(capsys):
    with workspace_temp_dir() as temp_dir:
        registry = temp_dir / "project-registry.json"
        workspace = temp_dir / "rtms-order-service"
        workspace.mkdir()
        (workspace / "pom.xml").write_text("<project />\n", encoding="utf-8")
        (workspace / "src" / "main" / "java").mkdir(parents=True)

        assert (
            main(
                [
                    "project-registry-bind",
                    "--registry",
                    str(registry),
                    "--project-id",
                    "rtms-order-service",
                    "--workspace-id",
                    "rtms-local-readonly",
                    "--workspace-root",
                    str(workspace),
                    "--requirement-host",
                    "linear.example.test",
                    "--requirement-path-prefix",
                    "/issue/",
                    "--readonly-profile",
                    "--project-kind",
                    "rtms",
                ]
            )
            == 0
        )
        bind_output = json.loads(capsys.readouterr().out)
        policy = bind_output["project"]["safe_project_policy"]
        assert policy["project_kind"] == "rtms"
        assert policy["safe_execution_enabled"] is False
        assert policy["profile_source"] == "registry_bind_readonly"

        code = main(
            [
                "run-requirement",
                "--task-id",
                "REQ-rtms-readonly-registry",
                "--root",
                str(temp_dir),
                "--requirement-url",
                "https://linear.example.test/issue/AI-4/demo",
                "--project-registry",
                str(registry),
                "--approve",
            ]
        )

        assert code == 2
        assert "SAFE_PROJECT_PROFILE_REQUIRED" in capsys.readouterr().out
        assert main(
            [
                "status",
                "--run-root",
                str(temp_dir),
                "--task-id",
                "REQ-rtms-readonly-registry",
            ]
        ) == 0
        status_output = capsys.readouterr().out
        assert "rtms-order-service / blocked / kind=rtms / enabled=false" in status_output
        assert "Workspace root validation: basic_project_features_confirmed / exists=true" in status_output
        assert "Write policy: blocked" in status_output
        artifacts = {
            artifact.schema: artifact
            for artifact in FileArtifactStore(temp_dir).list_artifacts(
                "REQ-rtms-readonly-registry"
            )
        }
        policy_artifact = artifacts["safe_project_policy"].content
        assert policy_artifact["default_forbidden_write_paths"]
        assert "src/main/java/" in policy_artifact["default_forbidden_write_paths"]
        assert policy_artifact["policy_decision"]["blocker"] == "SAFE_PROJECT_PROFILE_REQUIRED"


def test_cli_project_registry_list_show_validate_readonly_profile(capsys):
    with workspace_temp_dir() as temp_dir:
        registry = temp_dir / "project-registry.json"
        workspace = temp_dir / "rtms-order-service"
        workspace.mkdir()
        (workspace / "pom.xml").write_text("<project />\n", encoding="utf-8")
        (workspace / "src" / "main" / "java").mkdir(parents=True)
        assert main(
            [
                "project-registry-bind",
                "--registry",
                str(registry),
                "--project-id",
                "rtms-order-service",
                "--workspace-id",
                "rtms-local-readonly",
                "--workspace-root",
                str(workspace),
                "--requirement-host",
                "linear.example.test",
                "--readonly-profile",
                "--project-kind",
                "rtms",
            ]
        ) == 0
        capsys.readouterr()

        assert main(["project-registry-list", "--registry", str(registry), "--json"]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert listed["profile_count"] == 1
        assert listed["profiles"][0]["project_kind"] == "rtms"
        assert listed["profiles"][0]["safe_execution_enabled"] is False
        assert listed["profiles"][0]["blocked_write_policy"] is True

        assert main(
            [
                "project-registry-show",
                "--registry",
                str(registry),
                "--project-id",
                "rtms-order-service",
                "--json",
            ]
        ) == 0
        shown = json.loads(capsys.readouterr().out)
        policy = shown["safe_project_policy"]
        assert policy["execution_mode"] == "blocked"
        assert policy["workspace_root_validation"]["exists"] is True
        assert "src/main/java/" in policy["default_forbidden_write_paths"]
        assert policy["next_action"] == "bind_explicit_future_safe_profile_before_workspace_write"

        assert main(
            [
                "project-registry-validate",
                "--registry",
                str(registry),
                "--project-id",
                "rtms-order-service",
                "--json",
            ]
        ) == 0
        validated = json.loads(capsys.readouterr().out)
        assert validated["status"] == "ok"
        assert validated["workspace_write_performed"] is False


def test_cli_project_registry_validate_invalid_root_blocks_cleanly(capsys):
    with workspace_temp_dir() as temp_dir:
        registry = temp_dir / "project-registry.json"
        missing = temp_dir / "missing-rtms"
        assert main(
            [
                "project-registry-bind",
                "--registry",
                str(registry),
                "--project-id",
                "rtms-order-service",
                "--workspace-id",
                "rtms-local-readonly",
                "--workspace-root",
                str(missing),
                "--readonly-profile",
                "--project-kind",
                "rtms",
            ]
        ) == 0
        capsys.readouterr()

        code = main(
            [
                "project-registry-validate",
                "--registry",
                str(registry),
                "--project-id",
                "rtms-order-service",
                "--json",
            ]
        )
        assert code == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "PROFILE_VALIDATION_FAILED"
        assert payload["workspace_root_validation"]["exists"] is False


def test_cli_project_registry_show_common_park_safe_profile(capsys):
    with workspace_temp_dir() as temp_dir:
        registry = temp_dir / "project-registry.json"
        workspace = temp_dir / "common-park"
        workspace.mkdir()
        assert main(
            [
                "project-registry-bind",
                "--registry",
                str(registry),
                "--project-id",
                "common-park",
                "--workspace-id",
                "common-park-main",
                "--workspace-root",
                str(workspace),
                "--requirement-host",
                "linear.example.test",
            ]
        ) == 0
        capsys.readouterr()

        assert main(
            [
                "project-registry-show",
                "--registry",
                str(registry),
                "--project-id",
                "common-park",
                "--json",
            ]
        ) == 0
        payload = json.loads(capsys.readouterr().out)
        policy = payload["safe_project_policy"]
        assert policy["project_kind"] == "fixture"
        assert policy["execution_mode"] == "fake"
        assert policy["safe_execution_enabled"] is True


def test_cli_real_like_readonly_dogfood_start_path(capsys):
    with workspace_temp_dir() as temp_dir:
        registry = temp_dir / "project-registry.json"
        kinds = {
            "rtms-order-service": "rtms",
            "tms-order-service": "tms",
            "cstar-rtms-web": "cstar-rtms-web",
        }
        for project_id, kind in kinds.items():
            workspace = temp_dir / project_id
            workspace.mkdir()
            if kind in {"rtms", "tms"}:
                (workspace / "pom.xml").write_text("<project />\n", encoding="utf-8")
                (workspace / "src" / "main" / "java").mkdir(parents=True)
            else:
                (workspace / "package.json").write_text('{"name":"fixture"}\n', encoding="utf-8")
                (workspace / "src").mkdir()
                (workspace / "public" / "config").mkdir(parents=True)
            assert main(
                [
                    "project-registry-bind",
                    "--registry",
                    str(registry),
                    "--project-id",
                    project_id,
                    "--workspace-id",
                    f"{project_id}-readonly",
                    "--workspace-root",
                    str(workspace),
                    "--requirement-host",
                    "linear.example.test",
                    "--readonly-profile",
                    "--project-kind",
                    kind,
                ]
            ) == 0
            capsys.readouterr()

        assert main(["project-registry-list", "--registry", str(registry), "--json"]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert listed["profile_count"] == 3
        assert {item["project_kind"] for item in listed["profiles"]} == {
            "rtms",
            "tms",
            "cstar-rtms-web",
        }

        assert main(
            [
                "project-registry-show",
                "--registry",
                str(registry),
                "--project-id",
                "cstar-rtms-web",
                "--json",
            ]
        ) == 0
        shown = json.loads(capsys.readouterr().out)
        assert "public/config/" in shown["safe_project_policy"]["default_forbidden_write_paths"]

        assert main(
            [
                "project-registry-validate",
                "--registry",
                str(registry),
                "--project-id",
                "rtms-order-service",
                "--json",
            ]
        ) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "ok"

        code = main(
            [
                "start",
                "--prompt",
                (
                    "Title: COSCO package mapping readonly dogfood\n"
                    "Problem: RTMS-like import needs a readonly plan for package mapping.\n"
                    "Expected effect: produce a safe read-only change plan and policy evidence.\n"
                    "Acceptance: change_plan is generated and the run pauses for HumanApproval.\n"
                ),
                "--mode",
                "readonly",
                "--project-profile",
                "rtms-order-service",
                "--project-registry",
                str(registry),
                "--task-id",
                "REQ-real-like-readonly-dogfood",
                "--run-root",
                str(temp_dir),
                "--target-file",
                "src/main/java/demo/ImportService.java",
                "--feature-keyword",
                "cosco_package_unit_export",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Workspace write performed: false" in output
        artifacts = {
            artifact.schema: artifact
            for artifact in FileArtifactStore(temp_dir).list_artifacts(
                "REQ-real-like-readonly-dogfood"
            )
        }
        assert {
            "normalized_requirement",
            "requirement_snapshot",
            "code_investigation",
            "change_plan",
            "safe_project_policy",
        } <= set(artifacts)
        assert "workspace_write_result" not in artifacts
        policy = artifacts["safe_project_policy"].content
        assert policy["project_kind"] == "rtms"
        assert policy["safe_execution_enabled"] is False
        assert main(
            [
                "status",
                "--run-root",
                str(temp_dir),
                "--task-id",
                "REQ-real-like-readonly-dogfood",
            ]
        ) == 0
        status_output = capsys.readouterr().out
        assert "Workspace write performed: false" in status_output
        assert "rtms-order-service / blocked / kind=rtms / enabled=false" in status_output


def test_cli_project_registry_validate_marker_evidence_failures_and_remote(capsys):
    with workspace_temp_dir() as temp_dir:
        registry = temp_dir / "project-registry.json"
        workspace = temp_dir / "rtms-order-service"
        workspace.mkdir()
        (workspace / ".git").mkdir()
        (workspace / ".git" / "config").write_text(
            "[remote \"origin\"]\n"
            "  url = https://token@example.test/org/rtms-order-service.git\n",
            encoding="utf-8",
        )
        assert main(
            [
                "project-registry-bind",
                "--registry",
                str(registry),
                "--project-id",
                "rtms-order-service",
                "--workspace-id",
                "rtms-local-readonly",
                "--workspace-root",
                str(workspace),
                "--readonly-profile",
                "--project-kind",
                "rtms",
            ]
        ) == 0
        capsys.readouterr()

        code = main(
            [
                "project-registry-validate",
                "--registry",
                str(registry),
                "--project-id",
                "rtms-order-service",
                "--json",
            ]
        )
        assert code == 2
        payload = json.loads(capsys.readouterr().out)
        validation = payload["workspace_root_validation"]
        assert validation["status"] == "PROFILE_EVIDENCE_INSUFFICIENT"
        assert "pom.xml" in validation["missing_markers"]
        assert validation["git_remote"] == "https://example.test/org/rtms-order-service.git"
        assert "token" not in validation["git_remote"]

        (workspace / "pom.xml").write_text("<project />\n", encoding="utf-8")
        (workspace / "src" / "main" / "java").mkdir(parents=True)
        assert main(
            [
                "project-registry-validate",
                "--registry",
                str(registry),
                "--project-id",
                "rtms-order-service",
                "--workspace-root",
                str(temp_dir / "different-name"),
                "--json",
            ]
        ) == 2
        mismatch = json.loads(capsys.readouterr().out)
        assert mismatch["workspace_root_validation"]["status"] == "PROFILE_VALIDATION_FAILED"


def test_readonly_profile_templates_are_sanitized_and_schema_compatible():
    template_dir = Path("examples/project_profiles")
    templates = {
        "rtms_like_readonly_profile.json": ("rtms", "pom.xml", "src/main/java/"),
        "tms_like_readonly_profile.json": ("tms", "pom.xml", "src/main/java/"),
        "cstar_rtms_web_like_readonly_profile.json": (
            "cstar-rtms-web",
            "package.json",
            "public/config/",
        ),
    }

    for filename, (project_kind, marker, forbidden_path) in templates.items():
        data = json.loads((template_dir / filename).read_text(encoding="utf-8"))
        assert data["schema_version"] == "1.0"
        assert data["project_kind"] == project_kind
        assert data["safe_execution_enabled"] is False
        assert data["execution_mode"] in {"blocked", "readonly"}
        assert data["allowed_read_paths"] == ["./"]
        assert data["allowed_write_paths"] == []
        assert marker in data["marker_requirements"]
        assert forbidden_path in data["default_forbidden_write_paths"]
        assert data["validation_policy_draft"]["mode"] == "readonly_only"
        assert data["validation_policy_draft"]["real_business_write"] is False
        serialized = json.dumps(data)
        assert "token" not in serialized.lower()
        assert "password" not in serialized.lower()
        assert "D:\\IdeaProjects" not in serialized
        assert "<LOCAL_" in data["workspace_root"]


def test_readonly_profile_template_smoke_script_runs_safely():
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            "scripts/smoke-readonly-profile-templates.ps1",
        ],
        check=False,
        cwd=Path.cwd(),
        text=True,
        capture_output=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Readonly profile template smoke completed safely." in result.stdout


def test_real_project_readonly_onboarding_checklist_is_discoverable():
    checklist = Path("docs/real-project-readonly-onboarding.md")
    readme = Path("README.md").read_text(encoding="utf-8")
    text = checklist.read_text(encoding="utf-8")

    assert checklist.exists()
    assert "docs/real-project-readonly-onboarding.md" in readme
    for phrase in [
        "project-registry-bind",
        "project-registry-list",
        "project-registry-show",
        "project-registry-validate",
        "start",
        "status",
        "artifacts",
        "workspace_root",
        "project_kind",
        "matched_markers",
        "missing_markers",
        "default_forbidden_write_paths",
        "allowed_read_paths",
        "validation_policy_draft",
        "safe_execution_enabled=false",
        "execution_mode=blocked",
        "workspace_write is not authorized",
        "RTMS-like",
        "TMS-like",
        "cstar-rtms-web-like",
        "Do not run `approve` or `resume`",
        "Do not directly upgrade",
    ]:
        assert phrase in text
    assert "D:\\IdeaProjects" not in text
    assert "<LOCAL_WORKSPACE_ROOT>" in text


def test_conversation_pm_product_baseline_is_discoverable_and_safe():
    baseline = Path("docs/conversation-pm-product-baseline.md")
    readme = Path("README.md").read_text(encoding="utf-8")
    lifecycle = Path("docs/pm-intake-lifecycle.md").read_text(encoding="utf-8")
    text = baseline.read_text(encoding="utf-8")

    assert baseline.exists()
    assert "docs/conversation-pm-product-baseline.md" in readme
    assert "conversation-pm-product-baseline.md" in lifecycle
    for phrase in [
        "agent-workflow.exe chat",
        "conversation-first PM chat",
        "PM-style requirement intake",
        "--session-id",
        "--resume-last",
        "Task cards",
        "Approval safety summaries",
        "confirm safe execution",
        "Real readonly profiles stay blocked/no-write",
        "scripts\\smoke-conversation-pm-readonly-demo.ps1",
        "tests\\fixtures\\conversation_pm_readonly_demo_golden.txt",
        "scripts\\check-local.ps1",
        "workspace_write_performed",
        "safety state",
        "approval state",
        "blockers / risks",
        "Chat does not bypass HumanApproval",
        "Task cards are summaries, not write authorization",
        "RTMS",
        "TMS",
        "cstar-rtms-web",
        "Real business writes are not enabled",
    ]:
        assert phrase in text
    assert "D:\\IdeaProjects" not in text
    assert "token=" not in text.lower()
    assert "cookie=" not in text.lower()


def test_cli_memory_add_query_extract_and_review(capsys):
    with workspace_temp_dir() as temp_dir:
        assert (
            main(
                [
                    "memory-add",
                    "--root",
                    str(temp_dir),
                    "--memory-id",
                    "mem-cli",
                    "--text",
                    "Requirement link intake should prepare memory handoff.",
                    "--memory-type",
                    "semantic",
                    "--scope",
                    "sdk",
                    "--keyword",
                    "intake",
                ]
            )
            == 0
        )
        assert "Memory Added" in capsys.readouterr().out

        assert (
            main(
                [
                    "memory-pack",
                    "--root",
                    str(temp_dir),
                    "--text",
                    "intake memory",
                    "--scope",
                    "sdk",
                ]
            )
            == 0
        )
        query_output = capsys.readouterr().out
        assert "Memory Pack" in query_output
        assert "mem-cli" in query_output

        assert (
            main(
                [
                    "memory-extract-candidates",
                    "--root",
                    str(temp_dir),
                    "--text",
                    "Use read-only memory retrieval before write stages.",
                    "--memory-type",
                    "procedural",
                ]
            )
            == 0
        )
        extract_output = capsys.readouterr().out
        candidate_id = next(
            line.split(":", 1)[0].strip("- ")
            for line in extract_output.splitlines()
            if line.startswith("- mc-")
        )

        assert (
            main(
                [
                    "memory-review-candidate",
                    "--root",
                    str(temp_dir),
                    "--candidate-id",
                    candidate_id,
                    "--decision",
                    "promote",
                ]
            )
            == 0
        )
        assert "Promoted memory" in capsys.readouterr().out

        assert (
            main(
                [
                    "memory-decay",
                    "--root",
                    str(temp_dir),
                    "--memory-id",
                    f"mem-{candidate_id}",
                    "--factor",
                    "0.5",
                    "--reason",
                    "stale",
                ]
            )
            == 0
        )
        assert "Memory Decay" in capsys.readouterr().out


def test_cli_run_mock_runs_example_workflow(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-mock",
                "examples/mock_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
            ]
        )

        output = capsys.readouterr().out
        assert code == 0
        assert "Status: completed" in output
        assert (temp_dir / "task-a" / "task.json").exists()
        assert (temp_dir / "task-a" / "checkpoint.json").exists()
        assert (temp_dir / "task-a" / "events" / "events.jsonl").exists()


def test_cli_multi_agent_mock_example_validates_dry_runs_and_executes(capsys):
    workflow = "examples/multi_agent_mock_workflow.json"

    assert main(["validate-workflow", workflow]) == 0
    assert "workflow valid" in capsys.readouterr().out

    assert main(["dry-run", workflow, "--task-id", "task-a"]) == 0
    assert (
        "plan -> investigate -> execute -> review -> browser_test -> "
        "final_report -> done"
    ) in capsys.readouterr().out

    with workspace_temp_dir() as temp_dir:
        assert main(
            [
                "run-mock",
                workflow,
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
            ]
        ) == 0
        output = capsys.readouterr().out

        assert "Status: completed" in output
        assert "Stage runs: 6" in output
        assert (temp_dir / "task-a" / "artifacts" / "final_report-final_report.json").exists()


def test_cli_codex_readonly_check_fake_runs_workflow(capsys):
    workflow = "examples/codex_readonly_check_workflow.json"

    assert main(["validate-workflow", workflow]) == 0
    assert "workflow valid" in capsys.readouterr().out

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "codex-readonly-check",
                workflow,
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--fake",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert "Status: completed" in output
        assert "Codex Read-Only Check" in output
        assert "Mode: fake" in output
        assert "code_investigation generated: yes" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "task-a",
            "investigate-code_investigation",
        )
        assert artifact.schema == "code_investigation"
        assert artifact.content["files"]
        assert artifact.content["findings"]


def test_cli_run_readonly_mvp_fake_runs_workflow(capsys):
    workflow = "examples/read_only_mvp_cma_workflow.json"

    assert main(["validate-workflow", workflow]) == 0
    assert "workflow valid" in capsys.readouterr().out

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                workflow,
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert "Status: completed" in output
        assert "Read-Only MVP" in output
        assert "Mode: fake" in output
        assert "code_investigation generated: yes" in output
        assert "blocked_report generated: no" in output
        plan = FileArtifactStore(temp_dir).read_artifact(
            "task-a",
            "plan-investigation_plan",
        )
        investigation = FileArtifactStore(temp_dir).read_artifact(
            "task-a",
            "investigate-code_investigation",
        )
        requirement = FileArtifactStore(temp_dir).read_artifact(
            "task-a",
            "requirement_snapshot",
        )
        assert plan.schema == "investigation_plan"
        assert plan.content["steps"]
        assert requirement.content["goal"] == "Perform a read-only investigation for the workflow task."
        assert requirement.content["constraints"] == [
            "Do not modify files.",
            "Do not perform write operations.",
        ]
        assert "actual inspected workspace files" in requirement.content[
            "expected_artifact_quality"
        ]
        assert investigation.schema == "code_investigation"
        assert investigation.content["findings"]
        assert investigation.content["input_artifact_ids"] == [
            "requirement_snapshot",
            "plan-investigation_plan",
        ]


def test_cli_run_readonly_mvp_persists_targeted_requirement(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--requirement-summary",
                "common-park release flow closure",
                "--target-file",
                "src/crawler_platform/flow_closure.py",
                "--feature-keyword",
                "plan_lock",
                "--must-inspect-path",
                "examples/local_html_list.json",
            ]
        )
        capsys.readouterr()

        assert code == 0
        requirement = FileArtifactStore(temp_dir).read_artifact(
            "task-a",
            "requirement_snapshot",
        )
        assert requirement.content["summary"] == "common-park release flow closure"
        assert requirement.content["target_files"] == [
            "src/crawler_platform/flow_closure.py"
        ]
        assert requirement.content["feature_keywords"] == ["plan_lock"]
        assert requirement.content["must_inspect_paths"] == [
            "examples/local_html_list.json"
        ]


def test_cli_run_change_plan_generates_common_park_pilot_plan(capsys):
    workflow = "examples/change_plan_common_park_pilot_workflow.json"

    assert main(["validate-workflow", workflow]) == 0
    assert "workflow valid" in capsys.readouterr().out

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-change-plan",
                workflow,
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--requirement-summary",
                "common-park release flow closure",
                "--target-file",
                "src/crawler_platform/flow_closure.py",
                "--target-file",
                "src/crawler_platform/scheduler.py",
                "--must-inspect-path",
                "examples/local_html_list.json",
                "--feature-keyword",
                "plan_lock",
                "--feature-keyword",
                "rollback",
                "--feature-keyword",
                "publish_flow",
                "--feature-keyword",
                "scheduler/worker split",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert "Status: completed" in output
        assert "Change Plan" in output
        assert "change_plan generated: yes" in output
        assert "Workspace write performed: false" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "task-a",
            "plan_changes-change_plan",
        )
        assert artifact.schema == "change_plan"
        assert artifact.content["approval_required"] is True
        assert artifact.content["scope"]["workspace_write_performed"] is False
        assert artifact.content["next_stage"] == "HumanApproval before any workspace_write stage"
        assert artifact.content["target_files"] == [
            "src/crawler_platform/flow_closure.py",
            "src/crawler_platform/scheduler.py",
            "examples/local_html_list.json",
        ]
        capability_names = [
            item["name"] for item in artifact.content["capability_coverage"]
        ]
        assert "plan_lock" in capability_names
        assert "rollback" in capability_names
        assert "publish_flow" in capability_names
        assert "scheduler/worker split" in capability_names
        assert artifact.content["context_memory"]["metadata"]["artifact_count"] >= 2


def test_cli_run_requirement_pauses_before_workspace_write(monkeypatch, capsys):
    def fake_fetch(url, *, api_key_env="LINEAR_API_KEY"):
        assert url == "https://linear.app/cstarnext/issue/AI-200/demo"
        return (
            "# RTMS COSCO package plural mapping\n"
            "## Goal\n"
            "- Map COSCO package plurals to canonical package descriptions.\n"
            "## Expected effect\n"
            "- cartons maps to Carton\n"
            "- pieces maps to Piece\n"
        )

    monkeypatch.setattr(cli_module, "_fetch_linear_issue_content", fake_fetch)
    with workspace_temp_dir() as temp_dir:
        target = temp_dir / "common-park"
        target.mkdir()
        (target / "module.py").write_text("# fixture\n", encoding="utf-8")

        code = main(
            [
                "run-requirement",
                "--task-id",
                "AI-200-full",
                "--root",
                str(temp_dir),
                "--requirement-url",
                "https://linear.app/cstarnext/issue/AI-200/demo",
                "--fetch-linear",
                "--workspace-profile",
                "common-park",
                "--target-file",
                str(target),
                "--feature-keyword",
                "cosco_package_unit_export",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Requirement Full Run" in output
        assert "Mode: paused-before-write" in output
        assert "Blocker: PAUSED_AWAITING_HUMAN_APPROVAL" in output
        assert "Workspace write performed: false" in output
        task = FileTaskStore(temp_dir).load("AI-200-full")
        assert task.status.value == "needs_human"
        assert task.current_stage == "human_approval"
        plan = FileArtifactStore(temp_dir).read_artifact(
            "AI-200-full",
            "change_plan-change_plan",
        )
        assert "cartons maps to Carton" in plan.content["acceptance_criteria"]
        investigation = FileArtifactStore(temp_dir).read_artifact(
            "AI-200-full",
            "investigate-code_investigation",
        )
        assert investigation.content["inspected_paths"][0]["kind"] == "directory"
        schemas = {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("AI-200-full")
        }
        assert "workspace_write_result" not in schemas


def test_cli_run_requirement_approve_completes_fixture_closure(monkeypatch, capsys):
    def fake_fetch(url, *, api_key_env="LINEAR_API_KEY"):
        return (
            "Title: common-park release closure\n"
            "Goal: Exercise the full safe closure workflow.\n"
            "Acceptance:\n"
            "- approval gate is recorded\n"
            "- final safe conclusion is generated\n"
        )

    monkeypatch.setattr(cli_module, "_fetch_linear_issue_content", fake_fetch)
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-requirement",
                "--task-id",
                "REQ-full-approved",
                "--root",
                str(temp_dir),
                "--requirement-url",
                "https://linear.app/cstarnext/issue/AI-201/demo",
                "--fetch-linear",
                "--workspace-profile",
                "common-park",
                "--approve",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Mode: execute-approved" in output
        assert "final_safe_conclusion: yes" in output
        assert "Business repository modified: false" in output
        artifacts = FileArtifactStore(temp_dir).list_artifacts("REQ-full-approved")
        schemas = {artifact.schema for artifact in artifacts}
        assert {
            "change_plan",
            "human_approval_record",
            "safe_project_policy",
            "workspace_write_result",
            "local_validation_result",
            "flow_validation_result",
            "review_findings",
            "final_safe_conclusion",
        } <= schemas


def test_cli_run_requirement_execute_requires_approval(capsys):
    code = main(
        [
            "run-requirement",
            "--task-id",
            "REQ-no-approval",
            "--root",
            "unused",
            "--requirement-url",
            "https://linear.example.test/issue/AI-1/demo",
            "--mode",
            "execute",
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "--mode execute requires --approve" in captured.err


def _write_project_registry(path: Path, repo: Path, *, project_id: str) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "projects": [
                    {
                        "project_id": project_id,
                        "name": project_id,
                        "requirement_hosts": ["linear.example.test"],
                        "workspaces": [
                            {
                                "workspace_id": f"{project_id}-main",
                                "root": str(repo),
                                "project_id": project_id,
                                "requirement_hosts": ["linear.example.test"],
                                "requirement_path_prefixes": ["/issue/"],
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return path


def test_cli_run_requirement_unknown_profile_block_status_and_artifacts(capsys):
    with workspace_temp_dir() as temp_dir:
        registry = _write_project_registry(
            temp_dir / "registry.json",
            temp_dir / "unknown-repo",
            project_id="unknown-project",
        )

        code = main(
            [
                "run-requirement",
                "--task-id",
                "REQ-unknown-policy",
                "--root",
                str(temp_dir),
                "--requirement-url",
                "https://linear.example.test/issue/AI-1/demo",
                "--project-registry",
                str(registry),
                "--approve",
            ]
        )

        assert code == 2
        output = capsys.readouterr().out
        assert "SAFE_PROJECT_PROFILE_REQUIRED" in output
        assert main(["status", "--run-root", str(temp_dir), "--task-id", "REQ-unknown-policy"]) == 0
        status_output = capsys.readouterr().out
        assert "Blocker state: SAFE_PROJECT_PROFILE_REQUIRED" in status_output
        assert "Safe project policy: unknown-project / readonly / kind=generic-real-project / enabled=false" in status_output
        assert "Write policy: blocked" in status_output
        artifacts = {
            artifact.schema: artifact
            for artifact in FileArtifactStore(temp_dir).list_artifacts("REQ-unknown-policy")
        }
        assert artifacts["safe_project_policy"].content["policy_decision"]["blocker"] == "SAFE_PROJECT_PROFILE_REQUIRED"
        assert artifacts["blockers"].content["resume_point"] == "bind_safe_project_profile_before_workspace_write"


def test_cli_run_requirement_protected_rtms_like_profile_blocks_by_default(capsys):
    with workspace_temp_dir() as temp_dir:
        registry = _write_project_registry(
            temp_dir / "registry.json",
            temp_dir / "rtms-order-service",
            project_id="rtms-order-service",
        )

        code = main(
            [
                "run-requirement",
                "--task-id",
                "REQ-rtms-policy",
                "--root",
                str(temp_dir),
                "--requirement-url",
                "https://linear.example.test/issue/AI-2/demo",
                "--project-registry",
                str(registry),
                "--approve",
            ]
        )

        assert code == 2
        capsys.readouterr()
        assert main(["status", "--run-root", str(temp_dir), "--task-id", "REQ-rtms-policy"]) == 0
        status_output = capsys.readouterr().out
        assert "SAFE_PROJECT_PROFILE_REQUIRED" in status_output
        assert "rtms-order-service / blocked / kind=rtms / enabled=false" in status_output


def test_cli_run_requirement_forbidden_path_policy_blocker(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-requirement",
                "--task-id",
                "REQ-forbidden-path",
                "--root",
                str(temp_dir),
                "--requirement-url",
                "https://linear.example.test/issue/AI-3/demo",
                "--workspace-profile",
                "common-park",
                "--target-file",
                "rtms-order-service/service.py",
                "--approve",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "workspace_write_result: no" in output
        artifacts = {
            artifact.schema: artifact
            for artifact in FileArtifactStore(temp_dir).list_artifacts("REQ-forbidden-path")
        }
        assert "workspace_write_result" not in artifacts
        assert artifacts["safe_project_policy"].content["policy_decision"]["blocker"] == "FORBIDDEN_WRITE_PATH"
        assert artifacts["blocked_report"].content["next_action"] == "revise_change_plan_target_paths"
        assert main(["status", "--run-root", str(temp_dir), "--task-id", "REQ-forbidden-path"]) == 0
        status_output = capsys.readouterr().out
        assert "Blocker state: none" not in status_output
        assert "Safe project policy: common-park / fake / kind=fixture / enabled=true" in status_output


def test_cli_run_full_closure_generates_common_park_release_artifacts(capsys):
    workflow = "examples/common_park_release_full_closure_workflow.json"

    assert main(["validate-workflow", workflow]) == 0
    assert "workflow valid" in capsys.readouterr().out

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-full-closure-fake",
                workflow,
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--requirement-summary",
                "common-park release full closure",
                "--target-file",
                "src/crawler_platform/flow_closure.py",
                "--target-file",
                "src/crawler_platform/scheduler.py",
                "--must-inspect-path",
                "examples/local_html_list.json",
                "--feature-keyword",
                "plan_lock",
                "--feature-keyword",
                "rollback",
                "--feature-keyword",
                "publish_flow",
                "--feature-keyword",
                "scheduler/worker split",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert "Status: completed" in output
        assert "Full Closure Fake Run" in output
        assert "final_safe_conclusion: yes" in output
        schemas = {
            artifact.schema
            for artifact in FileArtifactStore(temp_dir).list_artifacts("task-a")
        }
        assert {
            "change_plan",
            "human_approval_record",
            "safe_project_policy",
            "workspace_write_result",
            "local_validation_result",
            "flow_validation_result",
            "review_findings",
            "final_safe_conclusion",
            "rollback_plan",
        }.issubset(schemas)


@pytest.mark.parametrize(
    ("extra_args", "message"),
    [
        (["--use-python-sdk"], "--use-python-sdk requires --allow-external-api"),
        (["--allow-external-api"], "--allow-external-api requires --use-python-sdk"),
        (["--model", "54.min"], "--model requires --use-python-sdk"),
        (
            ["--codex-config", "windows.sandbox=unelevated"],
            "Codex runtime config flags require --use-python-sdk",
        ),
        (
            ["--codex-env", "AGENT_WORKFLOW_DRY_RUN_MARKER=1"],
            "Codex runtime config flags require --use-python-sdk",
        ),
        (
            ["--codex-process-cwd", "."],
            "Codex runtime config flags require --use-python-sdk",
        ),
        (
            ["--use-python-sdk", "--model", "54.min"],
            "--model requires --use-python-sdk",
        ),
        (
            ["--confirm-real-codex-call"],
            "--confirm-real-codex-call requires --use-python-sdk",
        ),
    ],
)
def test_cli_run_readonly_mvp_rejects_invalid_real_flag_combinations(
    capsys,
    extra_args,
    message,
):
    code = main(
        [
            "run-readonly-mvp",
            "examples/read_only_mvp_cma_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            *extra_args,
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert message in captured.err


def test_cli_run_readonly_mvp_real_flags_require_confirm(capsys, monkeypatch):
    created_models = []

    class FakeExecutor:
        def __init__(self, *, model=None):
            created_models.append(model)

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_real_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--use-python-sdk",
                "--allow-external-api",
            ]
        )
        captured = capsys.readouterr()

        assert code == 1
        assert "requires --confirm-real-codex-call" in captured.err
        assert "may consume usage and send workspace content" in captured.err
        assert created_models == []
        assert not (temp_dir / "task-a").exists()


def test_cli_run_readonly_mvp_real_workflow_validates(capsys):
    code = main(["validate-workflow", "examples/read_only_mvp_cma_real_workflow.json"])

    assert code == 0
    assert "workflow valid" in capsys.readouterr().out


def test_cli_run_readonly_mvp_prepare_real_run_requires_real_flags(capsys):
    code = main(
        [
            "run-readonly-mvp",
            "examples/read_only_mvp_cma_real_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--prepare-real-run",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "--prepare-real-run requires --use-python-sdk" in captured.err


def test_cli_run_readonly_mvp_prepare_real_run_outputs_confirmation_without_sdk(
    capsys,
    monkeypatch,
):
    created_models = []

    class FakeExecutor:
        def __init__(self, *, model=None):
            created_models.append(model)

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_real_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--prepare-real-run",
                "--use-python-sdk",
                "--allow-external-api",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert created_models == []
        assert "# Real Run Confirmation" in output
        assert "dry guard" in output
        assert "Mode: python_sdk" in output
        assert "Model: default" in output
        assert "Codex usage warning: true" in output
        assert "Sandbox: read_only" in output
        assert "External API: true" in output
        assert "Workspace write: forbidden" in output
        assert "Browser: forbidden" in output
        assert "code_investigation" in output
        assert "blocked_report" in output
        assert "incomplete_report" in output
        assert "Next command:" in output
        assert "--use-python-sdk --allow-external-api" in output
        assert "--confirm-real-codex-call" in output
        assert not (temp_dir / "task-a").exists()


def test_cli_run_readonly_mvp_prepare_real_run_preserves_targeted_args(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_real_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--prepare-real-run",
                "--use-python-sdk",
                "--allow-external-api",
                "--requirement-summary",
                "common-park release flow closure",
                "--target-file",
                "src/crawler_platform/flow_closure.py",
                "--feature-keyword",
                "plan_lock",
                "--must-inspect-path",
                "examples/local_html_list.json",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert '--requirement-summary "common-park release flow closure"' in output
        assert "--target-file src/crawler_platform/flow_closure.py" in output
        assert "--feature-keyword plan_lock" in output
        assert "--must-inspect-path examples/local_html_list.json" in output


def test_cli_run_readonly_mvp_prepare_real_run_model_stays_dry(capsys, monkeypatch):
    created_models = []

    class FakeExecutor:
        def __init__(self, *, model=None):
            created_models.append(model)

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_real_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--prepare-real-run",
                "--use-python-sdk",
                "--allow-external-api",
                "--model",
                "test-model-for-dry-guard",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert created_models == []
        assert "Model: test-model-for-dry-guard" in output
        assert "--model test-model-for-dry-guard" in output
        assert "--confirm-real-codex-call" in output
        assert not (temp_dir / "task-a").exists()


def test_cli_run_readonly_mvp_prepare_real_run_shows_runtime_config_plan(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_real_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--prepare-real-run",
                "--use-python-sdk",
                "--allow-external-api",
                "--model",
                "gpt-5.3-codex-spark",
                "--reasoning-effort",
                "low",
                "--disable-web-search",
                "--codex-config",
                "windows.sandbox=unelevated",
                "--codex-env",
                "AGENT_WORKFLOW_DRY_RUN_MARKER=super-secret-value",
                "--codex-process-cwd",
                r"C:\repo",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert "Runtime Config Plan:" in output
        assert "windows.sandbox=unelevated" in output
        assert "AGENT_WORKFLOW_DRY_RUN_MARKER" in output
        assert "super-secret-value" not in output
        assert "Env values: redacted" in output
        assert r"Process cwd: C:\repo" in output


def test_cli_run_readonly_mvp_prepare_real_run_shows_network_api_env_summary(
    capsys,
    monkeypatch,
):
    monkeypatch.setenv("OPENAI_API_KEY", "super-secret-value")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_real_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--prepare-real-run",
                "--use-python-sdk",
                "--allow-external-api",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert "Network/API Environment Summary:" in output
        assert "- OPENAI_API_KEY: present" in output
        assert "- OPENAI_BASE_URL: present" in output
        assert "- HTTPS_PROXY: absent" in output
        assert "super-secret-value" not in output
        assert "https://example.invalid/v1" not in output


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--codex-config", "api_key=value"],
        ["--codex-env", "AUTH_TOKEN=value"],
    ],
)
def test_cli_run_readonly_mvp_rejects_sensitive_runtime_config_keys(
    capsys,
    extra_args,
):
    code = main(
        [
            "run-readonly-mvp",
            "examples/read_only_mvp_cma_real_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--prepare-real-run",
            "--use-python-sdk",
            "--allow-external-api",
            *extra_args,
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "rejects sensitive key" in captured.err


def test_cli_run_readonly_mvp_rejects_invalid_runtime_config_format(capsys):
    code = main(
        [
            "run-readonly-mvp",
            "examples/read_only_mvp_cma_real_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--prepare-real-run",
            "--use-python-sdk",
            "--allow-external-api",
            "--codex-config",
            "not-a-pair",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "--codex-config expects KEY=VALUE" in captured.err


def test_cli_run_readonly_mvp_python_sdk_requires_real_workflow(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--use-python-sdk",
                "--allow-external-api",
                "--confirm-real-codex-call",
            ]
        )
    captured = capsys.readouterr()

    assert code == 1
    assert "requires_external_api=true" in captured.err


def test_cli_run_readonly_mvp_python_sdk_passes_model_to_executor(
    capsys,
    monkeypatch,
):
    created_models = []

    class FakeExecutor:
        def __init__(self, *, model=None):
            created_models.append(model)

        def __call__(self, prompt, context):
            return '{"files": ["x"], "findings": ["mvp model ok"]}'

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_real_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--use-python-sdk",
                "--allow-external-api",
                "--confirm-real-codex-call",
                "--model",
                "gpt-5.3-codex-spark",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert created_models == ["gpt-5.3-codex-spark"]
        assert "Mode: python_sdk" in output
        assert "Model override: gpt-5.3-codex-spark" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "task-a",
            "investigate-code_investigation",
        )
        assert artifact.schema == "code_investigation"
        assert artifact.content["findings"] == ["mvp model ok"]


def test_cli_run_readonly_mvp_passes_runtime_config_to_executor(
    capsys,
    monkeypatch,
):
    created = []

    class FakeExecutor:
        def __init__(self, *, model=None, **kwargs):
            created.append({"model": model, **kwargs})

        def __call__(self, prompt, context):
            return '{"files": ["x"], "findings": ["mvp runtime config ok"]}'

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_real_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--use-python-sdk",
                "--allow-external-api",
                "--confirm-real-codex-call",
                "--model",
                "gpt-5.3-codex-spark",
                "--reasoning-effort",
                "low",
                "--disable-web-search",
                "--codex-config",
                "windows.sandbox=unelevated",
                "--codex-env",
                "AGENT_WORKFLOW_DRY_RUN_MARKER=1",
                "--codex-process-cwd",
                r"C:\repo",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert created == [
            {
                "model": "gpt-5.3-codex-spark",
                "codex_config_overrides": {
                    "windows.sandbox": "unelevated",
                    "web_search": "disabled",
                    "tools.web_search": False,
                    "tools.web_search.enabled": False,
                },
                "reasoning_effort": "low",
                "thread_config": {
                    "web_search": "disabled",
                    "tools.web_search": False,
                    "tools.web_search.enabled": False,
                },
                "codex_env": {"AGENT_WORKFLOW_DRY_RUN_MARKER": "1"},
                "codex_process_cwd": r"C:\repo",
            }
        ]
        assert "Mode: python_sdk" in output
        assert "code_investigation generated: yes" in output


def test_cli_run_readonly_mvp_real_workflow_default_rejected_without_python_sdk(
    capsys,
    monkeypatch,
):
    created_models = []

    class FakeExecutor:
        def __init__(self, *, model=None):
            created_models.append(model)

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-readonly-mvp",
                "examples/read_only_mvp_cma_real_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
            ]
        )
        captured = capsys.readouterr()

        assert code == 1
        assert "fake/local mode cannot run real Codex stage" in captured.err
        assert created_models == []
        assert not (temp_dir / "task-a").exists()


def test_cli_codex_readonly_check_requires_fake_or_explicit_real_flags(capsys):
    code = main(
        [
            "codex-readonly-check",
            "examples/codex_readonly_check_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "requires --fake" in captured.err


def test_cli_codex_readonly_check_rejects_python_sdk_without_external_api(capsys):
    code = main(
        [
            "codex-readonly-check",
            "examples/codex_readonly_check_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--use-python-sdk",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "--use-python-sdk requires --allow-external-api" in captured.err


def test_cli_codex_readonly_check_rejects_external_api_without_python_sdk(capsys):
    code = main(
        [
            "codex-readonly-check",
            "examples/codex_readonly_check_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--allow-external-api",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "--allow-external-api requires --use-python-sdk" in captured.err


def test_cli_codex_readonly_check_rejects_confirm_without_real_flags(capsys):
    code = main(
        [
            "codex-readonly-check",
            "examples/codex_readonly_check_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--confirm-real-codex-call",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "--confirm-real-codex-call requires --use-python-sdk" in captured.err


def test_cli_codex_readonly_check_fake_rejects_model(capsys):
    code = main(
        [
            "codex-readonly-check",
            "examples/codex_readonly_check_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--fake",
            "--model",
            "54.min",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "--model cannot be used with --fake" in captured.err


def test_cli_codex_readonly_check_fake_rejects_runtime_config(capsys):
    code = main(
        [
            "codex-readonly-check",
            "examples/codex_readonly_check_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--fake",
            "--codex-config",
            "windows.sandbox=unelevated",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "runtime config flags cannot be used with --fake" in captured.err


def test_cli_codex_readonly_check_fake_rejects_confirm(capsys):
    code = main(
        [
            "codex-readonly-check",
            "examples/codex_readonly_check_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--fake",
            "--confirm-real-codex-call",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "--confirm-real-codex-call cannot be used with --fake" in captured.err


def test_cli_codex_readonly_check_real_flags_require_confirm(capsys, monkeypatch):
    created_models = []

    class FakeExecutor:
        def __init__(self, *, model=None):
            created_models.append(model)

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "codex-readonly-check",
                "examples/codex_python_sdk_future_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--use-python-sdk",
                "--allow-external-api",
            ]
        )
        captured = capsys.readouterr()

        assert code == 1
        assert "requires --confirm-real-codex-call" in captured.err
        assert "may consume usage and send workspace content" in captured.err
        assert created_models == []
        assert not (temp_dir / "task-a").exists()


def test_cli_codex_readonly_check_passes_model_to_python_sdk_executor(
    capsys,
    monkeypatch,
):
    created_models = []

    class FakeExecutor:
        def __init__(self, *, model=None):
            created_models.append(model)

        def __call__(self, prompt, context):
            return '{"files": ["x"], "findings": ["model ok"]}'

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "codex-readonly-check",
                "examples/codex_python_sdk_future_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--use-python-sdk",
                "--allow-external-api",
                "--confirm-real-codex-call",
                "--model",
                "54.min",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert created_models == ["54.min", "54.min"]
        assert "Mode: python_sdk" in output
        assert "Model override: 54.min" in output
        assert "code_investigation generated: yes" in output


def test_cli_codex_readonly_check_passes_runtime_config_to_executor(
    capsys,
    monkeypatch,
):
    created = []

    class FakeExecutor:
        def __init__(self, *, model=None, **kwargs):
            created.append({"model": model, **kwargs})

        def __call__(self, prompt, context):
            return '{"files": ["x"], "findings": ["runtime config ok"]}'

    monkeypatch.setattr(
        "agent_workflow_sdk.runners.codex_readonly_runner.CodexPythonSdkExecutor",
        FakeExecutor,
    )

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "codex-readonly-check",
                "examples/codex_python_sdk_future_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--use-python-sdk",
                "--allow-external-api",
                "--confirm-real-codex-call",
                "--model",
                "gpt-5.3-codex-spark",
                "--reasoning-effort",
                "low",
                "--disable-web-search",
                "--codex-config",
                "windows.sandbox=unelevated",
                "--codex-env",
                "AGENT_WORKFLOW_DRY_RUN_MARKER=1",
                "--codex-process-cwd",
                r"C:\repo",
            ]
        )

    assert code == 0
    assert created == [
        {
            "model": "gpt-5.3-codex-spark",
            "reasoning_effort": "low",
            "thread_config": {
                "web_search": "disabled",
                "tools.web_search": False,
                "tools.web_search.enabled": False,
            },
            "codex_config_overrides": {
                "windows.sandbox": "unelevated",
                "web_search": "disabled",
                "tools.web_search": False,
                "tools.web_search.enabled": False,
            },
            "codex_env": {"AGENT_WORKFLOW_DRY_RUN_MARKER": "1"},
            "codex_process_cwd": r"C:\repo",
        },
        {
            "model": "gpt-5.3-codex-spark",
            "reasoning_effort": "low",
            "thread_config": {
                "web_search": "disabled",
                "tools.web_search": False,
                "tools.web_search.enabled": False,
            },
            "codex_config_overrides": {
                "windows.sandbox": "unelevated",
                "web_search": "disabled",
                "tools.web_search": False,
                "tools.web_search.enabled": False,
            },
            "codex_env": {"AGENT_WORKFLOW_DRY_RUN_MARKER": "1"},
            "codex_process_cwd": r"C:\repo",
        },
    ]
    assert "code_investigation generated: yes" in capsys.readouterr().out


def test_cli_codex_browser_check_fake_runs_workflow(capsys):
    workflow = "examples/codex_browser_check_workflow.json"

    assert main(["validate-workflow", workflow]) == 0
    assert "workflow valid" in capsys.readouterr().out

    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "codex-browser-check",
                workflow,
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--fake",
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert "Status: completed" in output
        assert "Codex Browser Check" in output
        assert "Mode: fake" in output
        assert "browser_test_result generated: yes" in output
        assert "Browser test status: passed" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "task-a",
            "browser_check-browser_test_result",
        )
        assert artifact.schema == "browser_test_result"
        assert artifact.content["status"] == "passed"
        assert artifact.content["tested_url"] == "about:blank"
        assert artifact.content["actual_results"]
        assert artifact.content["console_errors"] == []
        assert artifact.content["network_errors"] == []


@pytest.mark.parametrize(
    ("extra_args", "message"),
    [
        ([], "requires --fake"),
        (["--use-codex-browser"], "--use-codex-browser requires --allow-browser"),
        (["--allow-browser"], "--allow-browser requires --use-codex-browser"),
        (
            ["--allow-external-api"],
            "--allow-external-api requires --use-codex-browser and --allow-browser",
        ),
        (["--fake", "--use-codex-browser"], "--fake cannot be combined"),
    ],
)
def test_cli_codex_browser_check_rejects_invalid_flag_combinations(
    capsys,
    extra_args,
    message,
):
    code = main(
        [
            "codex-browser-check",
            "examples/codex_browser_check_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            *extra_args,
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert message in captured.err


def test_cli_codex_browser_check_full_real_flags_are_reserved(capsys):
    code = main(
        [
            "codex-browser-check",
            "examples/codex_browser_check_workflow.json",
            "--task-id",
            "task-a",
            "--root",
            "unused",
            "--use-codex-browser",
            "--allow-browser",
            "--allow-external-api",
        ]
    )
    captured = capsys.readouterr()

    assert code == 1
    assert "reserved" in captured.err


def test_cli_run_mock_resume_uses_checkpoint(capsys):
    with workspace_temp_dir() as temp_dir:
        first = main(
            [
                "run-mock",
                "examples/mock_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
            ]
        )
        capsys.readouterr()

        second = main(
            [
                "run-mock",
                "examples/mock_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--resume",
            ]
        )
        output = capsys.readouterr().out

        assert first == 0
        assert second == 0
        assert "resuming from stage done" in output


def test_cli_run_mock_use_lock_normal_path(capsys):
    with workspace_temp_dir() as temp_dir:
        code = main(
            [
                "run-mock",
                "examples/mock_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--use-lock",
            ]
        )

        assert code == 0
        assert not (temp_dir / "task-a" / "task.lock").exists()


def test_cli_generate_sql_delivery_from_existing_snapshot(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="AI-253-source",
                artifact_id="requirement_snapshot",
                stage_id="input",
                name="requirement_snapshot",
                kind="requirement_snapshot",
                schema="requirement_snapshot",
                content={
                    "source": "linear",
                    "summary": "RTMS维护MANZANILLO代码为MXZLO",
                    "requirement_details": (
                        "给出可执行 SQL 脚本。SMP 预配舱单目的港、交货地 MANZANILLO "
                        "代码维护为 MXZLO，涉及 SMP-SHAGS9485500#1/#2。"
                    ),
                    "acceptance_criteria": ["不执行 SQL", "workspace_write=false"],
                    "feature_keywords": ["shipping_bill_port", "MXZLO", "MANZANILLO"],
                },
            )
        )

        code = main(
            [
                "generate-sql-delivery",
                "--task-id",
                "AI-253-sql",
                "--source-task-id",
                "AI-253-source",
                "--root",
                str(temp_dir),
            ]
        )
        output = capsys.readouterr().out

        assert code == 0
        assert "SQL executed: false" in output
        assert "Workspace write performed: false" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "AI-253-sql",
            "sql_delivery-sql_delivery_plan",
        )
        assert artifact.schema == "sql_delivery_plan"
        assert "MXZLO" in artifact.content["change_sql"]
        assert artifact.content["workspace_write_performed"] is False


def test_cli_generate_execution_plan_from_existing_change_plan(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="source-task",
                artifact_id="plan_changes-change_plan",
                stage_id="plan_changes",
                name="change_plan",
                kind="change_plan",
                schema="change_plan",
                content={
                    "summary": "Modify user validation logic.",
                    "scope": "User validation only.",
                    "target_files": [
                        "src/main/java/UserService.java",
                        "src/main/java/Validator.java",
                    ],
                    "changes": [],
                    "validation_plan": ["Run UserServiceTest"],
                    "rollback_plan": ["revert patch"],
                    "risks": ["Validation behavior may change."],
                    "approval_required": True,
                    "next_stage": "HumanApproval",
                },
            )
        )

        code = main(
            [
                "generate-execution-plan",
                "--task-id",
                "execution-task",
                "--source-task-id",
                "source-task",
                "--root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Workspace write allowed: false" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "execution-task",
            "execution_plan-execution_plan",
        )
        assert artifact.schema == "execution_plan"
        assert artifact.content["target_files"] == [
            "src/main/java/UserService.java",
            "src/main/java/Validator.java",
        ]
        assert artifact.content["workspace_write_allowed"] is False
        assert artifact.content["approval_required"] is True


def test_cli_generate_delivery_plan_routes_code_change(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="delivery-source",
                artifact_id="requirement_snapshot",
                stage_id="input",
                name="requirement_snapshot",
                kind="requirement_snapshot",
                schema="requirement_snapshot",
                content={
                    "source": "fixture",
                    "summary": "Add interface and modify code for user validation.",
                    "requirement_details": "modify code in UserService",
                    "acceptance_criteria": ["Run UserServiceTest"],
                    "feature_keywords": ["modify code", "add interface"],
                },
            )
        )
        store.write_artifact(
            Artifact(
                task_id="delivery-source",
                artifact_id="plan_changes-change_plan",
                stage_id="plan_changes",
                name="change_plan",
                kind="change_plan",
                schema="change_plan",
                content={
                    "summary": "Modify user validation logic.",
                    "scope": "User validation only.",
                    "target_files": ["src/main/java/UserService.java"],
                    "changes": [],
                    "validation_plan": ["Run UserServiceTest"],
                    "rollback_plan": ["revert patch"],
                    "risks": ["Validation behavior may change."],
                    "approval_required": True,
                    "next_stage": "HumanApproval",
                },
            )
        )

        code = main(
            [
                "generate-delivery-plan",
                "--task-id",
                "delivery-code",
                "--source-task-id",
                "delivery-source",
                "--root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Delivery type: execution_plan" in output
        assert "Workspace write performed: false" in output
        router = FileArtifactStore(temp_dir).read_artifact(
            "delivery-code",
            "delivery_router-delivery_plan_router",
        )
        delivery = FileArtifactStore(temp_dir).read_artifact(
            "delivery-code",
            "delivery_router-delivery_plan",
        )
        target = FileArtifactStore(temp_dir).read_artifact(
            "delivery-code",
            "delivery_router-execution_plan",
        )
        assert router.content["task_type"] == "CODE_CHANGE"
        assert delivery.content["delivery_type"] == "execution_plan"
        assert delivery.content["workspace_write_allowed"] is False
        assert target.schema == "execution_plan"


def test_cli_generate_approval_request_from_delivery_plan(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="approval-source",
                artifact_id="delivery_router-delivery_plan",
                stage_id="delivery_router",
                name="delivery_plan",
                kind="delivery_plan",
                schema="delivery_plan",
                content={
                    "task_id": "approval-source",
                    "task_type": "CODE_CHANGE",
                    "delivery_type": "execution_plan",
                    "artifact_ref": "delivery_router-execution_plan",
                    "router_ref": "delivery_router-delivery_plan_router",
                    "approval_required": True,
                    "workspace_write_allowed": False,
                    "workspace_write_performed": False,
                    "next_stage": "HumanApproval",
                },
            )
        )
        store.write_artifact(
            Artifact(
                task_id="approval-source",
                artifact_id="delivery_router-execution_plan",
                stage_id="delivery_router",
                name="execution_plan",
                kind="execution_plan",
                schema="execution_plan",
                content={
                    "task_id": "approval-source",
                    "change_plan_ref": "plan_changes-change_plan",
                    "target_files": ["src/main/java/UserService.java"],
                    "write_scope": ["src/main/java/**"],
                    "forbidden_paths": ["../**"],
                    "test_plan": ["Run UserServiceTest"],
                    "rollback_plan": ["revert patch"],
                    "risk_notes": ["Validation behavior may change."],
                    "approval_required": True,
                    "workspace_write_allowed": False,
                },
            )
        )

        code = main(
            [
                "generate-approval-request",
                "--task-id",
                "approval-result",
                "--source-task-id",
                "approval-source",
                "--root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Status: waiting_approval" in output
        assert "Approved: false" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "approval-result",
            "approval_request-approval_request",
        )
        assert artifact.schema == "approval_request"
        assert artifact.content["approval_status"] == "WAITING_APPROVAL"
        assert artifact.content["approved"] is False
        assert artifact.content["workspace_write_allowed"] is False


def test_cli_generate_approval_decision_approved_without_execution(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="approval-source",
                artifact_id="approval_request-approval_request",
                stage_id="approval_request",
                name="approval_request",
                kind="approval_request",
                schema="approval_request",
                content={
                    "task_id": "approval-source",
                    "delivery_plan_ref": "delivery_router-delivery_plan",
                    "source_delivery_artifact_ref": "delivery_router-execution_plan",
                    "task_type": "CODE_CHANGE",
                    "delivery_type": "execution_plan",
                    "target_files": ["src/main/java/UserService.java"],
                    "target_tables": [],
                    "requested_operations": ["modify_files"],
                    "allowed_write_scope": ["src/main/java/**"],
                    "forbidden_paths": ["../**"],
                    "test_plan": ["Run UserServiceTest"],
                    "rollback_plan": ["revert patch"],
                    "risk_notes": ["Validation behavior may change."],
                    "approval_required": True,
                    "approved": False,
                    "approval_status": "WAITING_APPROVAL",
                    "workspace_write_allowed": False,
                },
            )
        )

        code = main(
            [
                "generate-approval-decision",
                "--task-id",
                "decision-approved",
                "--source-task-id",
                "approval-source",
                "--root",
                str(temp_dir),
                "--decision",
                "APPROVED",
                "--approved-target-file",
                "src/main/java/UserService.java",
                "--approved-write-scope",
                "src/main/java/**",
                "--approved-operation",
                "modify_files",
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Status: approved" in output
        assert "Execution allowed: false" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "decision-approved",
            "approval_decision-approval_decision",
        )
        assert artifact.schema == "approval_decision"
        assert artifact.content["decision_status"] == "APPROVED"
        assert artifact.content["workspace_write_permission_granted"] is False
        assert artifact.content["execution_allowed"] is False


def test_cli_generate_execution_gate_ready_without_execution(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="gate-source",
                artifact_id="approval_decision-approval_decision",
                stage_id="approval_decision",
                name="approval_decision",
                kind="approval_decision",
                schema="approval_decision",
                content={
                    "task_id": "gate-source",
                    "approval_request_ref": "approval_request-approval_request",
                    "decision": "APPROVED",
                    "approved_scope": {
                        "target_files": ["src/main/java/UserService.java"],
                        "allowed_write_scope": ["src/main/java/**"],
                        "requested_operations": ["modify_files"],
                    },
                    "rejected_reason": "",
                    "decided_by": "tester",
                    "decided_at": "2026-07-11T00:00:00+00:00",
                    "decision_status": "APPROVED",
                    "workspace_write_permission_granted": False,
                    "execution_allowed": False,
                },
            )
        )
        store.write_artifact(
            Artifact(
                task_id="gate-source",
                artifact_id="approval_request-approval_request",
                stage_id="approval_request",
                name="approval_request",
                kind="approval_request",
                schema="approval_request",
                content={
                    "target_files": ["src/main/java/UserService.java"],
                    "target_tables": [],
                    "allowed_write_scope": ["src/main/java/**"],
                },
            )
        )

        code = main(
            [
                "generate-execution-gate",
                "--task-id",
                "gate-result",
                "--source-task-id",
                "gate-source",
                "--root",
                str(temp_dir),
            ]
        )

        assert code == 0
        output = capsys.readouterr().out
        assert "Status: ready_for_execution" in output
        assert "Execution allowed: false" in output
        artifact = FileArtifactStore(temp_dir).read_artifact(
            "gate-result",
            "execution_gate-execution_gate",
        )
        assert artifact.schema == "execution_gate"
        assert artifact.content["gate_status"] == "READY_FOR_EXECUTION"
        assert artifact.content["execution_allowed"] is False


def test_cli_safe_execution_simulation_pipeline(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="safe-pipeline",
                artifact_id="execution_gate-execution_gate",
                stage_id="execution_gate",
                name="execution_gate",
                kind="execution_gate",
                schema="execution_gate",
                content={
                    "task_id": "safe-pipeline",
                    "approval_decision_ref": "approval_decision-approval_decision",
                    "delivery_plan_ref": "delivery_router-delivery_plan",
                    "execution_scope": {
                        "target_files": [
                            "src/main/java/UserService.java",
                            "src/main/java/Validator.java",
                        ],
                        "allowed_write_scope": ["src/main/java/**"],
                    },
                    "approved_scope": {
                        "target_files": [
                            "src/main/java/UserService.java",
                            "src/main/java/Validator.java",
                        ],
                        "allowed_write_scope": ["src/main/java/**"],
                    },
                    "validation_result": "passed",
                    "gate_status": "READY_FOR_EXECUTION",
                    "execution_allowed": False,
                    "workspace_write_allowed": False,
                    "blocked_reason": "",
                    "created_at": "2026-07-11T00:00:00+00:00",
                },
            )
        )

        assert main(
            [
                "generate-safe-execution-run",
                "--task-id",
                "safe-pipeline",
                "--root",
                str(temp_dir),
            ]
        ) == 0
        assert "Simulation only: true" in capsys.readouterr().out
        assert main(
            [
                "generate-validation-report",
                "--task-id",
                "safe-pipeline",
                "--root",
                str(temp_dir),
            ]
        ) == 0
        assert main(
            [
                "generate-reviewer-report",
                "--task-id",
                "safe-pipeline",
                "--root",
                str(temp_dir),
            ]
        ) == 0
        assert main(
            [
                "generate-final-conclusion",
                "--task-id",
                "safe-pipeline",
                "--root",
                str(temp_dir),
            ]
        ) == 0

        safe_run = FileArtifactStore(temp_dir).read_artifact(
            "safe-pipeline",
            "safe_execution_run-safe_execution_run",
        )
        final = FileArtifactStore(temp_dir).read_artifact(
            "safe-pipeline",
            "final_conclusion-final_conclusion",
        )
        assert safe_run.content["simulation_only"] is True
        assert safe_run.content["workspace_write_performed"] is False
        assert final.content["final_status"] == "SIMULATION_COMPLETE"
        assert final.content["workspace_write_performed"] is False


def test_cli_fixture_execution_pipeline_writes_only_fixture(capsys):
    with workspace_temp_dir() as temp_dir:
        fixture = temp_dir / "safe_execution_workspace"
        shutil.copytree(Path("tests/fixtures/safe_execution_workspace"), fixture)
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="fixture-pipeline",
                artifact_id="execution_gate-execution_gate",
                stage_id="execution_gate",
                name="execution_gate",
                kind="execution_gate",
                schema="execution_gate",
                content={
                    "task_id": "fixture-pipeline",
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
        )

        assert main(
            [
                "generate-fixture-execution",
                "--task-id",
                "fixture-pipeline",
                "--root",
                str(temp_dir),
                "--fixture-workspace",
                str(fixture),
            ]
        ) == 0
        output = capsys.readouterr().out
        assert "Fixture workspace write: true" in output
        assert "Real workspace write: false" in output
        assert main(
            [
                "run-fixture-validation",
                "--task-id",
                "fixture-pipeline",
                "--root",
                str(temp_dir),
                "--fixture-workspace",
                str(fixture),
            ]
        ) == 0
        assert main(
            [
                "verify-fixture-rollback",
                "--task-id",
                "fixture-pipeline",
                "--root",
                str(temp_dir),
                "--fixture-workspace",
                str(fixture),
            ]
        ) == 0
        assert main(["generate-reviewer-report", "--task-id", "fixture-pipeline", "--root", str(temp_dir)]) == 0
        assert main(["generate-final-conclusion", "--task-id", "fixture-pipeline", "--root", str(temp_dir)]) == 0

        run = FileArtifactStore(temp_dir).read_artifact(
            "fixture-pipeline",
            "safe_execution_run-safe_execution_run",
        )
        validation = FileArtifactStore(temp_dir).read_artifact(
            "fixture-pipeline",
            "validation_report-validation_report",
        )
        assert run.content["execution_status"] == "FIXTURE_EXECUTED"
        assert run.content["fixture_workspace_write"] is True
        assert run.content["safety_boundaries"]["real_files_modified"] is False
        assert Path(run.content["diff_path"]).exists()
        assert Path(run.content["rollback_path"]).exists()
        assert validation.content["compile_check"] == "FIXTURE_PASS"
        assert validation.content["validation_mode"] == "fixture_execution"
        assert validation.content["exit_code"] == 0
        final = FileArtifactStore(temp_dir).read_artifact(
            "fixture-pipeline",
            "final_conclusion-final_conclusion",
        )
        assert final.content["final_status"] == "FIXTURE_EXECUTION_SUCCESS"
        assert "return name;" in (fixture / "src/UserService.java").read_text(encoding="utf-8")
        assert not (fixture / "src/Validator.java").exists()


def test_cli_recovery_plan_from_failed_validation(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="recovery",
                artifact_id="validation_report-validation_report",
                stage_id="validation_report",
                name="validation_report",
                kind="validation_report",
                schema="validation_report",
                content={
                    "task_id": "recovery",
                    "execution_run_ref": "safe_execution_run-safe_execution_run",
                    "checks": [],
                    "compile_check": "FIXTURE_FAIL",
                    "test_check": "FIXTURE_FAIL",
                    "safety_check": "PASS",
                    "result": "FAILED",
                    "commands": ["cmd /c exit 7"],
                    "stderr": "",
                    "stdout": "",
                    "exit_code": 7,
                    "changed_files": ["src/UserService.java"],
                    "workspace_write_performed": False,
                    "created_at": "2026-07-11T00:00:00+00:00",
                },
            )
        )

        assert main(["generate-failure-report", "--task-id", "recovery", "--root", str(temp_dir)]) == 0
        assert main(["generate-recovery-plan", "--task-id", "recovery", "--root", str(temp_dir)]) == 0
        assert main(["generate-recovery-final-conclusion", "--task-id", "recovery", "--root", str(temp_dir)]) == 0

        plan = FileArtifactStore(temp_dir).read_artifact(
            "recovery",
            "recovery_plan-recovery_plan",
        )
        final = FileArtifactStore(temp_dir).read_artifact(
            "recovery",
            "final_conclusion-final_conclusion",
        )
        assert plan.content["recommended_action"] == "rollback_then_human_review"
        assert plan.content["retry_allowed"] is False
        assert final.content["final_status"] == "FAILED_HUMAN_REQUIRED"


def test_cli_generate_and_show_task_lifecycle_report(capsys):
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="summary",
                stage_id="approval_request",
                stage_run_id="approval_request-run",
                event_type="stage_needs_human",
                message="waiting approval",
                created_at="2026-07-11T01:00:00+00:00",
            )
        )
        store.write_artifact(
            Artifact(
                task_id="summary",
                artifact_id="approval_request-approval_request",
                stage_id="approval_request",
                name="approval_request",
                kind="approval_request",
                schema="approval_request",
                content={"task_id": "summary"},
            )
        )

        assert main(["generate-task-report", "--task-id", "summary", "--root", str(temp_dir)]) == 0
        assert "WAITING_APPROVAL" in capsys.readouterr().out
        assert main(["show-task-summary", "--task-id", "summary", "--root", str(temp_dir)]) == 0
        output = capsys.readouterr().out
        assert "Task:" in output
        assert "Status:" in output
        assert "WAITING_APPROVAL" in output


def test_cli_generate_and_show_lifecycle_timeline(capsys):
    with workspace_temp_dir() as temp_dir:
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="timeline",
                stage_id="safe_execution_run",
                stage_run_id="safe_execution_run-run",
                event_type="stage_started",
                message="execution started",
                lifecycle_event_type="EXECUTION_STARTED",
                domain_stage="execution",
                created_at="2026-07-11T01:00:00+00:00",
            )
        )
        FileEventStore(temp_dir).append(
            RunEvent(
                task_id="timeline",
                stage_id="final_conclusion",
                stage_run_id="final_conclusion-run",
                event_type="stage_completed",
                message="success",
                lifecycle_event_type="FINAL_CONCLUSION_CREATED",
                domain_stage="final_conclusion",
                created_at="2026-07-11T01:01:00+00:00",
            )
        )

        assert main(["generate-lifecycle-timeline", "--task-id", "timeline", "--root", str(temp_dir)]) == 0
        assert "SUCCESS" in capsys.readouterr().out
        assert main(["show-task-timeline", "--task-id", "timeline", "--root", str(temp_dir)]) == 0
        output = capsys.readouterr().out
        assert "Timeline:" in output
        assert "EXECUTION_STARTED" in output
        assert "FINAL_CONCLUSION_CREATED" in output
        assert main(["show-task-events", "--task-id", "timeline", "--root", str(temp_dir)]) == 0
        events_output = capsys.readouterr().out
        assert "EXECUTION_STARTED" in events_output
        assert "final_conclusion" in events_output


def test_cli_run_mock_use_lock_existing_lock_fails(capsys):
    with workspace_temp_dir() as temp_dir:
        FileTaskLockStore(temp_dir).acquire("task-a", owner="other")

        code = main(
            [
                "run-mock",
                "examples/mock_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
                "--use-lock",
            ]
        )
        captured = capsys.readouterr()

        assert code == 1
        assert "already locked" in captured.err


def test_cli_observability_commands_after_run_mock(capsys):
    with workspace_temp_dir() as temp_dir:
        assert main(
            [
                "run-mock",
                "examples/mock_workflow.json",
                "--task-id",
                "task-a",
                "--root",
                str(temp_dir),
            ]
        ) == 0
        capsys.readouterr()

        assert main(["list-tasks", "--root", str(temp_dir)]) == 0
        assert "task-a" in capsys.readouterr().out

        assert main(["show-task", "--root", str(temp_dir), "--task-id", "task-a"]) == 0
        show_output = capsys.readouterr().out
        assert '"task_id": "task-a"' in show_output
        assert '"has_checkpoint": true' in show_output

        assert main(
            [
                "list-events",
                "--root",
                str(temp_dir),
                "--task-id",
                "task-a",
                "--event-type",
                "terminal",
            ]
        ) == 0
        assert "terminal" in capsys.readouterr().out

        assert main(["replay", "--root", str(temp_dir), "--task-id", "task-a"]) == 0
        assert "# Replay task-a" in capsys.readouterr().out

        assert main(
            [
                "export-report",
                "--root",
                str(temp_dir),
                "--task-id",
                "task-a",
                "--format",
                "json",
            ]
        ) == 0
        assert '"task_id": "task-a"' in capsys.readouterr().out

        output = temp_dir / "report.md"
        assert main(
            [
                "export-report",
                "--root",
                str(temp_dir),
                "--task-id",
                "task-a",
                "--output",
                str(output),
            ]
        ) == 0
        assert output.read_text(encoding="utf-8").startswith("# task-a")
