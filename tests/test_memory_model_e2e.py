from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent_workflow_sdk.cli import main
from agent_workflow_sdk.memory.architecture import TaskMemoryArchitectureStore
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.memory.long_term import (
    LongTermMemoryPermissionError,
    LongTermMemorySafetyError,
    LongTermMemoryStore,
    file_sha256,
)
from agent_workflow_sdk.runners.memory_model_e2e_runner import (
    MemoryModelDrivenE2ERunner,
    RealCodexSdkModelClient,
    ScriptedCodexSdkModelClient,
    validate_model_invocation_evidence,
)


def test_task_memory_architecture_versions_role_views_and_audit(tmp_path):
    store = TaskMemoryArchitectureStore(tmp_path, "memory-task")
    fact = store.add_fact(
        key="approval.isolated_common_park_write",
        value=True,
        status="user_confirmed",
        author_role="user",
        confirmed_by="user",
    )
    store.add_role_note("pm", "private PM scratchpad")
    store.add_role_note("developer_consultant", "private consultation scratchpad")
    store.add_role_note("developer_executor", "private implementation scratchpad")
    store.add_role_note("reviewer", "review scope note")

    approval = store.bind_approval_versions("approval-a")
    store.supersede_fact(fact.fact_id, value=False, actor_role="pm", status="user_confirmed")

    reviewer_context = store.build_context("reviewer")
    executor_context = store.build_context("developer_executor")
    consultant_context = store.build_context("developer_consultant")
    pm_context = store.build_context("pm")
    assert store.approval_invalidated(approval) is True
    assert all(
        note["role"] != "developer_executor"
        for note in reviewer_context["role_private_memory"]
    )
    assert reviewer_context["excluded_private_roles"] == [
        "developer_consultant",
        "developer_executor",
        "pm",
    ]
    assert executor_context["included_private_roles"] == ["developer_executor"]
    assert "pm" in executor_context["excluded_private_roles"]
    assert consultant_context["included_private_roles"] == ["developer_consultant"]
    assert "pm" in consultant_context["excluded_private_roles"]
    assert pm_context["included_private_roles"] == ["pm"]
    assert "developer_consultant" in pm_context["excluded_private_roles"]
    assert len(reviewer_context["included_fact_refs"]) == 1
    assert reviewer_context["included_fact_refs"][0] != fact.fact_id
    assert reviewer_context["included_private_roles"] == ["reviewer"]
    assert reviewer_context["superseded_filtered_count"] == 1
    assert reviewer_context["duplicate_removed_count"] == 0
    assert reviewer_context["estimated_bytes"] > 0
    assert reviewer_context["maximum_limit"] > 0
    assert reviewer_context["truncated"] is False
    assert reviewer_context["cross_task_ref_count"] == 0
    assert store.summary()["audit_event_count"] >= 5


def test_memory_model_e2e_runner_emits_role_memory_and_negative_probe(tmp_path):
    common_park = _seed_common_park(tmp_path / "common-park")
    run_root = tmp_path / "run"
    runner = MemoryModelDrivenE2ERunner(
        root=run_root,
        task_id="memory-e2e",
        common_park_root=common_park,
        model_client=ScriptedCodexSdkModelClient(),
    )

    result = runner.run()

    assert result["real_model_used"] is False
    assert result["model_invocation_count"] == 4
    assert result["negative_probe_blocked"] is True
    assert result["common_park_modified"] is False
    assert not (common_park / "tests" / "test_agent_workflow_memory_model_e2e.py").exists()

    artifacts = FileArtifactStore(run_root).list_artifacts("memory-e2e")
    by_id = {artifact.artifact_id: artifact for artifact in artifacts}
    assert "pm_intake" in by_id
    assert "developer_consultant_report" in by_id
    assert "developer_executor_patch" in by_id
    reviewer = by_id["independent_reviewer_report"].content
    assert reviewer["executor_private_memory_visible"] is False
    assert reviewer["reviewed_refs"]["approval_ref"] == "approval_decision"
    assert "verdict_reason" in reviewer
    assert reviewer["review_checks"]["executor_private_self_evaluation_used"] is False
    invocations = [artifact.content for artifact in artifacts if artifact.schema == "model_invocation"]
    assert len(invocations) == 4
    assert all(invocation["backend_selected"] == "codex_sdk" for invocation in invocations)
    assert all(invocation["fallback_used"] is False for invocation in invocations)
    assert all(invocation["fake_backend_used"] is False for invocation in invocations)
    assert all(invocation["actual_model"] is None for invocation in invocations)
    assert all(
        invocation["actual_model_verification_status"] == "UNAVAILABLE_FROM_PROVIDER"
        for invocation in invocations
    )
    traces = [artifact for artifact in artifacts if artifact.schema == "provider_trace"]
    assert len(traces) == 4


def test_cli_memory_model_e2e_scripted_smoke(tmp_path, monkeypatch, capsys):
    common_park = _seed_common_park(tmp_path / "common-park")
    run_root = tmp_path / "run"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "run-memory-model-e2e",
            "--task-id",
            "cli-memory-e2e",
            "--root",
            str(run_root),
            "--common-park-root",
            str(common_park),
            "--test-scripted-codex-sdk",
            "--json",
        ],
    )

    assert main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "completed"
    assert output["real_model_used"] is False
    assert output["negative_probe_blocked"] is True


def test_external_user_turns_drive_clarification_pause_resume_and_final(tmp_path):
    common_park = _seed_common_park(tmp_path / "common-park")
    run_root = tmp_path / "run-external"
    runner = MemoryModelDrivenE2ERunner(
        root=run_root,
        task_id="external-memory-e2e",
        common_park_root=common_park,
        model_client=ScriptedCodexSdkModelClient(),
    )

    first = runner.run_external_turn("I need the memory module done.")
    second = runner.run_external_turn(
        "Current common-park gap: maintainers and local users rely on a no-database FileStore baseline, "
        "but docs and package metadata do not have a focused guard. Source URL: https://example.com."
    )
    third = runner.run_external_turn(
        "Expected behavior should keep README and pyproject aligned with the no-database baseline. "
        "Scope is README.md, pyproject.toml, docs and dependency contract only. Non-scope and out of scope: "
        "runtime code and API behavior. Compatibility must keep Python 3.11 and 3.12. Acceptance is a pytest "
        "test reading existing files. Risk is overfit and regression. Use isolated common-park workspace execution and "
        "approval pause resume."
    )
    fourth = runner.run_external_turn(
        "q_common_park_isolated_only: execution is limited to an isolated common-park workspace. "
        "q_pause_resume_required: pause for explicit approval after implementation draft."
    )
    confirmed = runner.run_external_turn("确认需求，没问题。")
    final = runner.run_external_turn("可以开工，approve start.")

    assert first["status"] == "CLARIFICATION_IN_PROGRESS"
    assert second["status"] == "CLARIFICATION_IN_PROGRESS"
    assert third["status"] == "CLARIFICATION_IN_PROGRESS"
    assert fourth["status"] == "REQUIREMENT_READY_FOR_CONFIRMATION"
    assert confirmed["status"] == "WAITING_APPROVAL"
    assert final["status"] == "COMPLETED"
    assert final["pm_invocation_count"] >= 4
    assert final["sdk_internal_user_simulator_used"] is False
    assert final["negative_probe_blocked"] is True

    artifacts = FileArtifactStore(run_root).list_artifacts("external-memory-e2e")
    by_id = {artifact.artifact_id: artifact for artifact in artifacts}
    transcript = by_id["external_user_clarification_transcript"].content
    assert transcript["sdk_internal_user_simulator_used"] is False
    assert len(transcript["requirement_snapshot_versions"]) >= 5
    assert len(transcript["pm_invocations"]) >= 4
    pm_messages = [
        item for item in transcript["transcript"] if item["role"] == "pm"
    ]
    assert any(
        "Developer consultation is ready" in item["message"]
        and item.get("requires_user_confirmation") is True
        for item in pm_messages
    )


def test_external_pm_open_questions_require_structured_answers(tmp_path):
    common_park = _seed_common_park(tmp_path / "common-park")
    run_root = tmp_path / "run-open-questions"
    runner = MemoryModelDrivenE2ERunner(
        root=run_root,
        task_id="open-question-e2e",
        common_park_root=common_park,
        model_client=ScriptedCodexSdkModelClient(),
    )

    first = runner.run_external_turn(
        "Current issue: common-park docs can drift from the no-database FileStore baseline. "
        "Expected behavior: preserve that baseline. Source URL: https://example.com."
    )
    assert first["status"] == "CLARIFICATION_IN_PROGRESS"
    assert first["open_questions"]
    assert len(first["open_questions"]) <= 2
    assert first["missing_required_facts"]

    second = runner.run_external_turn(
        "q_affected_users: maintainers and local users. "
        "q_scope: README.md and pyproject.toml."
    )
    assert second["status"] == "CLARIFICATION_IN_PROGRESS"
    assert len(second["open_questions"]) <= 2
    assert "business.non_scope" in second["missing_required_facts"]

    third = runner.run_external_turn(
        "q_non_scope: runtime code and API behavior.\n"
        "q_compatibility: keep Python 3.11 and 3.12 compatible tests."
    )
    assert third["status"] == "CLARIFICATION_IN_PROGRESS"
    assert len(third["open_questions"]) <= 2

    fourth = runner.run_external_turn(
        "q_acceptance: isolated pytest reads existing README.md and pyproject.toml.\n"
        "q_risk: avoid brittle exact optional dependency version checks."
    )
    assert fourth["status"] == "CLARIFICATION_IN_PROGRESS"
    assert len(fourth["open_questions"]) <= 2

    fifth = runner.run_external_turn(
        "q_common_park_isolated_only: execution is limited to an isolated common-park workspace.\n"
        "q_pause_resume_required: pause for explicit approval after implementation draft."
    )
    assert fifth["status"] == "REQUIREMENT_READY_FOR_CONFIRMATION"
    assert fifth["missing_required_facts"] == []

    session = json.loads((run_root / "open-question-e2e" / "memory_model_external_session.json").read_text(encoding="utf-8"))
    values = [session["facts"][key] for key in MemoryModelDrivenE2ERunner._required_business_fact_keys()]
    assert len(set(values)) == len(values)
    assert all(len(value) < 500 for value in values)
    assert {
        "q_affected_users",
        "q_scope",
        "q_non_scope",
        "q_compatibility",
        "q_acceptance",
        "q_risk",
        "q_common_park_isolated_only",
        "q_pause_resume_required",
    }.issubset(set(session["answered_question_ids"]))


def test_chat_product_entry_advances_memory_model_e2e(tmp_path, monkeypatch, capsys):
    common_park = _seed_common_park(tmp_path / "common-park")
    run_root = tmp_path / "chat-run"
    chat_input = tmp_path / "chat-input.txt"
    chat_input.write_text(
        "Please improve common-park a bit; I am not sure about the exact implementation yet.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat",
            "--root",
            str(run_root),
            "--session-id",
            "memory-product",
            "--chat-backend",
            "fake",
            "--common-park-root",
            str(common_park),
            "--chat-input-file",
            str(chat_input),
        ],
    )

    assert main() == 0
    output = capsys.readouterr().out
    assert "Memory/model E2E advanced through chat product entry." in output
    artifacts = FileArtifactStore(run_root).list_artifacts("memory-product-1")
    assert any(artifact.artifact_id == "external_user_clarification_transcript" for artifact in artifacts)
    followup = tmp_path / "chat-followup.txt"
    followup.write_text(
        "Use a real URL source E2E, isolated common-park execution, approval pause resume, and reviewer isolation.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat",
            "--root",
            str(run_root),
            "--session-id",
            "memory-product",
            "--chat-backend",
            "fake",
            "--common-park-root",
            str(common_park),
            "--chat-input-file",
            str(followup),
        ],
    )
    assert main() == 0
    session = json.loads((run_root / "chat_sessions" / "memory-product.json").read_text(encoding="utf-8"))
    assert session["memory_model_e2e_active"] is True
    assert session["pending_user_action"] in {"await_user_answer", "await_requirement_confirmation"}


def test_chat_product_entry_multiple_unfinished_conversations_are_isolated(tmp_path, monkeypatch, capsys):
    common_park = _seed_common_park(tmp_path / "common-park")
    run_root = tmp_path / "chat-run"
    prompts = {
        "persist-one": "Please improve common-park memory persistence with unclear details.\n",
        "persist-two": "Please improve common-park approval resume with unclear details.\n",
        "persist-three": "Please improve common-park transcript isolation with unclear details.\n",
    }

    for session_id, text in prompts.items():
        input_path = tmp_path / f"{session_id}.txt"
        input_path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "agent-workflow",
                "chat",
                "--root",
                str(run_root),
                "--session-id",
                session_id,
                "--chat-backend",
                "fake",
                "--common-park-root",
                str(common_park),
                "--chat-input-file",
                str(input_path),
            ],
        )
        assert main() == 0
        capsys.readouterr()

    registry = json.loads((run_root / "chat_sessions" / "conversation_registry.json").read_text(encoding="utf-8"))
    ids = {item["conversation_id"] for item in registry["conversations"]}
    assert set(prompts) <= ids

    for session_id, text in prompts.items():
        session = json.loads((run_root / "chat_sessions" / f"{session_id}.json").read_text(encoding="utf-8"))
        external = json.loads((run_root / f"{session_id}-1" / "memory_model_external_session.json").read_text(encoding="utf-8"))
        assert session["conversation_id"] == session_id
        assert session["current_task_id"] == f"{session_id}-1"
        assert session["memory_model_e2e_active"] is True
        assert external["task_id"] == f"{session_id}-1"
        assert external["transcript"][0]["message"] == text.strip()
        assert all(
            other not in json.dumps(session, ensure_ascii=False)
            for other in prompts
            if other != session_id
        )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat-list",
            "--root",
            str(run_root),
        ],
    )
    assert main() == 0
    list_output = capsys.readouterr().out
    assert "persist-one" in list_output
    assert "persist-two" in list_output
    assert "persist-three" in list_output

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat-open",
            "--root",
            str(run_root),
            "--conversation-id",
            "persist-two",
        ],
    )
    assert main() == 0
    open_output = capsys.readouterr().out
    assert "conversation_id: persist-two" in open_output
    assert "task_id: persist-two-1" in open_output


def test_chat_product_entry_conversation_id_resume_does_not_replay_prior_invocations(
    tmp_path, monkeypatch, capsys
):
    common_park = _seed_common_park(tmp_path / "common-park")
    run_root = tmp_path / "chat-run"
    first_input = tmp_path / "first.txt"
    second_input = tmp_path / "second.txt"
    first_input.write_text(
        "Please improve common-park memory persistence with unclear details.\n",
        encoding="utf-8",
    )
    second_input.write_text(
        "q_current_behavior: current behavior loses conversation state after restart.\n"
        "q_expected_behavior: expected behavior resumes the old conversation by id.\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat",
            "--root",
            str(run_root),
            "--conversation-id",
            "resume-thread",
            "--chat-backend",
            "fake",
            "--common-park-root",
            str(common_park),
            "--chat-input-file",
            str(first_input),
        ],
    )
    assert main() == 0
    capsys.readouterr()
    external_path = run_root / "resume-thread-1" / "memory_model_external_session.json"
    transcript_path = run_root / "chat_sessions" / "conversations" / "resume-thread" / "transcript.jsonl"
    first_external = json.loads(external_path.read_text(encoding="utf-8"))
    first_invocations = list(first_external["pm_invocations"])
    first_transcript_lines = transcript_path.read_text(encoding="utf-8").splitlines()

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat",
            "--root",
            str(run_root),
            "--conversation-id",
            "resume-thread",
            "--chat-backend",
            "fake",
            "--common-park-root",
            str(common_park),
            "--chat-input-file",
            str(second_input),
        ],
    )
    assert main() == 0
    capsys.readouterr()
    second_external = json.loads(external_path.read_text(encoding="utf-8"))
    assert second_external["task_id"] == "resume-thread-1"
    assert second_external["pm_invocations"][: len(first_invocations)] == first_invocations
    assert len(second_external["pm_invocations"]) == len(set(second_external["pm_invocations"]))
    assert {"q_current_behavior", "q_expected_behavior"}.issubset(
        set(second_external["answered_question_ids"])
    )
    second_transcript_lines = transcript_path.read_text(encoding="utf-8").splitlines()
    assert second_transcript_lines[: len(first_transcript_lines)] == first_transcript_lines


def test_chat_product_entry_checkpoint_failure_does_not_return_success(
    tmp_path, monkeypatch, capsys
):
    common_park = _seed_common_park(tmp_path / "common-park")
    run_root = tmp_path / "chat-run"
    input_path = tmp_path / "input.txt"
    input_path.write_text(
        "Please improve common-park memory persistence with unclear details.\n",
        encoding="utf-8",
    )

    from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore

    original_save = FileCheckpointStore.save

    def fail_save(self, checkpoint):
        raise OSError("injected checkpoint failure")

    monkeypatch.setattr(FileCheckpointStore, "save", fail_save)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat",
            "--root",
            str(run_root),
            "--conversation-id",
            "fault-thread",
            "--chat-backend",
            "fake",
            "--common-park-root",
            str(common_park),
            "--chat-input-file",
            str(input_path),
        ],
    )
    assert main() == 1
    captured = capsys.readouterr()
    assert "injected checkpoint failure" in captured.err
    transcript_path = run_root / "chat_sessions" / "conversations" / "fault-thread" / "transcript.jsonl"
    assert transcript_path.exists()
    failed_entries = [json.loads(line) for line in transcript_path.read_text(encoding="utf-8").splitlines()]
    assert len(failed_entries) == 1
    assert not (run_root / "fault-thread-1" / "checkpoint.json").exists()
    receipt_path = (
        run_root
        / "chat_sessions"
        / "conversations"
        / "fault-thread"
        / "conversation_commit_receipt.json"
    )
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["commit_status"] == "repair_required"
    assert receipt["repair_required"] is True
    assert receipt["pending_commit_stage"] == "task_checkpoint"
    assert receipt["conversation_id"] == "fault-thread"
    assert receipt["session_id"] == "fault-thread"
    task_id = "fault-thread-1"
    assert receipt["task_id"] == "fault-thread-1"
    assert receipt["user_id"] == "local-default-user"
    assert receipt["project_id"] == "common-park"
    assert receipt["idempotency_key"]
    failed_idempotency_key = receipt["idempotency_key"]
    failed_commit_attempt_id = receipt["commit_attempt_id"]
    assert receipt["committed_at"] == ""
    assert receipt["refs"]["persistence_event_log_ref"].endswith("persistence_events.jsonl")
    event_log_path = run_root / "chat_sessions" / "conversations" / "fault-thread" / "persistence_events.jsonl"
    failure_events = [
        json.loads(line) for line in event_log_path.read_text(encoding="utf-8").splitlines()
    ]
    failure_event_types = [event["event_type"] for event in failure_events]
    assert "transcript_appended" in failure_event_types
    assert "task_saved" in failure_event_types
    assert "commit_receipt_repair_required" in failure_event_types
    assert "success_response_emitted" not in failure_event_types

    monkeypatch.setattr(FileCheckpointStore, "save", original_save)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat",
            "--root",
            str(run_root),
            "--conversation-id",
            "fault-thread",
            "--chat-backend",
            "fake",
            "--common-park-root",
            str(common_park),
            "--chat-input-file",
            str(input_path),
        ],
    )
    assert main() == 0
    capsys.readouterr()
    repaired_entries = [
        json.loads(line) for line in transcript_path.read_text(encoding="utf-8").splitlines()
    ]
    assert repaired_entries[0] == failed_entries[0]
    assert [entry["sequence"] for entry in repaired_entries] == list(
        range(1, len(repaired_entries) + 1)
    )
    assert (run_root / "fault-thread-1" / "checkpoint.json").exists()
    repaired_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert repaired_receipt["commit_status"] == "committed"
    assert repaired_receipt["repair_required"] is False
    assert repaired_receipt["user_id"] == "local-default-user"
    assert repaired_receipt["project_id"] == "common-park"
    assert repaired_receipt["committed_at"]
    assert repaired_receipt["idempotency_key"] == failed_idempotency_key
    assert repaired_receipt["request_idempotency_key"] == receipt["request_idempotency_key"]
    assert repaired_receipt["transaction_id"] == receipt["transaction_id"]
    assert repaired_receipt["commit_attempt_id"] != failed_commit_attempt_id
    assert repaired_receipt["retry_of_attempt_id"] == failed_commit_attempt_id
    repaired_events = [
        json.loads(line) for line in event_log_path.read_text(encoding="utf-8").splitlines()
    ]
    repaired_event_types = [event["event_type"] for event in repaired_events]
    assert "checkpoint_saved" in repaired_event_types
    assert "requirement_state_saved" in repaired_event_types
    assert "registry_saved" in repaired_event_types
    assert "commit_receipt_committed" in repaired_event_types
    assert "success_response_emitted" in repaired_event_types
    committed_sequence = max(
        event["sequence"] for event in repaired_events if event["event_type"] == "commit_receipt_committed"
    )
    success_sequence = max(
        event["sequence"] for event in repaired_events if event["event_type"] == "success_response_emitted"
    )
    assert success_sequence > committed_sequence
    failed_attempt_events = [
        event
        for event in repaired_events
        if event.get("commit_attempt_id") == failed_commit_attempt_id and event.get("task_id") == task_id
    ]
    assert any(event["event_type"] == "commit_receipt_repair_required" for event in failed_attempt_events)
    assert all(
        event["event_type"] not in {"commit_receipt_committed", "success_response_emitted"}
        for event in failed_attempt_events
    )


def test_chat_product_entry_registry_failure_does_not_return_success(
    tmp_path, monkeypatch, capsys
):
    common_park = _seed_common_park(tmp_path / "common-park")
    run_root = tmp_path / "chat-run"
    input_path = tmp_path / "input.txt"
    input_path.write_text(
        "Please improve common-park memory persistence with unclear details.\n",
        encoding="utf-8",
    )

    import agent_workflow_sdk.cli as cli_module

    original_registry = cli_module._chat_update_conversation_registry

    def fail_registry(args, session):
        if session.get("current_task_id"):
            raise OSError("injected registry failure")
        return original_registry(args, session)

    monkeypatch.setattr(cli_module, "_chat_update_conversation_registry", fail_registry)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat",
            "--root",
            str(run_root),
            "--conversation-id",
            "registry-fault-thread",
            "--chat-backend",
            "fake",
            "--common-park-root",
            str(common_park),
            "--chat-input-file",
            str(input_path),
        ],
    )
    assert main() == 1
    captured = capsys.readouterr()
    assert "injected registry failure" in captured.err
    task_id = "registry-fault-thread-1"
    assert (run_root / task_id / "task.json").exists()
    assert (run_root / task_id / "checkpoint.json").exists()
    receipt_path = (
        run_root
        / "chat_sessions"
        / "conversations"
        / "registry-fault-thread"
        / "conversation_commit_receipt.json"
    )
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["commit_status"] == "repair_required"
    assert receipt["pending_commit_stage"] == "conversation_registry"
    assert receipt["conversation_id"] == "registry-fault-thread"
    assert receipt["session_id"] == "registry-fault-thread"
    assert receipt["task_id"] == task_id
    assert receipt["user_id"] == "local-default-user"
    assert receipt["project_id"] == "common-park"
    assert receipt["refs"]["session_ref"].endswith("registry-fault-thread.json")
    assert receipt["refs"]["checkpoint_ref"].endswith("checkpoint.json")
    assert receipt["refs"]["registry_ref"].endswith("conversation_registry.json")
    assert receipt["refs"]["persistence_event_log_ref"].endswith("persistence_events.jsonl")
    failed_idempotency_key = receipt["idempotency_key"]
    failed_commit_attempt_id = receipt["commit_attempt_id"]
    event_log_path = (
        run_root
        / "chat_sessions"
        / "conversations"
        / "registry-fault-thread"
        / "persistence_events.jsonl"
    )
    failure_events = [
        json.loads(line) for line in event_log_path.read_text(encoding="utf-8").splitlines()
    ]
    task_failure_types = [
        event["event_type"] for event in failure_events if event.get("task_id") == task_id
    ]
    assert "registry_saved" not in task_failure_types
    assert "commit_receipt_repair_required" in task_failure_types
    assert "success_response_emitted" not in task_failure_types
    registry_path = run_root / "chat_sessions" / "conversation_registry.json"
    if registry_path.exists():
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        assert all(item.get("task_id") != task_id for item in registry["conversations"])

    monkeypatch.setattr(cli_module, "_chat_update_conversation_registry", original_registry)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agent-workflow",
            "chat",
            "--root",
            str(run_root),
            "--conversation-id",
            "registry-fault-thread",
            "--chat-backend",
            "fake",
            "--common-park-root",
            str(common_park),
            "--chat-input-file",
            str(input_path),
        ],
    )
    assert main() == 0
    capsys.readouterr()
    repaired_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert repaired_receipt["commit_status"] == "committed"
    assert repaired_receipt["committed_at"]
    assert repaired_receipt["idempotency_key"] == failed_idempotency_key
    assert repaired_receipt["request_idempotency_key"] == receipt["request_idempotency_key"]
    assert repaired_receipt["transaction_id"] == receipt["transaction_id"]
    assert repaired_receipt["commit_attempt_id"] != failed_commit_attempt_id
    assert repaired_receipt["retry_of_attempt_id"] == failed_commit_attempt_id
    repaired_registry = json.loads(
        (run_root / "chat_sessions" / "conversation_registry.json").read_text(encoding="utf-8")
    )
    assert any(item.get("task_id") == task_id for item in repaired_registry["conversations"])
    repaired_events = [
        json.loads(line) for line in event_log_path.read_text(encoding="utf-8").splitlines()
    ]
    repaired_types = [event["event_type"] for event in repaired_events]
    assert "registry_saved" in repaired_types
    assert "commit_receipt_committed" in repaired_types
    assert "success_response_emitted" in repaired_types
    committed_sequence = max(
        event["sequence"] for event in repaired_events if event["event_type"] == "commit_receipt_committed"
    )
    success_sequence = max(
        event["sequence"] for event in repaired_events if event["event_type"] == "success_response_emitted"
    )
    assert success_sequence > committed_sequence
    failed_attempt_events = [
        event for event in repaired_events if event.get("commit_attempt_id") == failed_commit_attempt_id
    ]
    assert any(event["event_type"] == "commit_receipt_repair_required" for event in failed_attempt_events)
    assert all(
        event["event_type"] not in {"registry_saved", "commit_receipt_committed", "success_response_emitted"}
        for event in failed_attempt_events
    )


def test_long_term_memory_promotion_permissions_restart_and_task_isolation(tmp_path):
    long_term = LongTermMemoryStore(tmp_path)
    task_a = TaskMemoryArchitectureStore(tmp_path, "task-a")
    task_b = TaskMemoryArchitectureStore(tmp_path, "task-b")

    task_a.add_fact(key="temporary.fact", value="do not promote automatically")
    assert long_term.list_records(include_inactive=True) == []

    candidate = long_term.propose(
        scope="project",
        memory_type="safety_rule",
        text="common-park writes must stay in isolated copies",
        actor_role="pm",
        project_profile="common-park",
        provenance={"task_id": "task-a", "source": "explicit_candidate"},
    )
    try:
        long_term.promote(candidate.memory_id, actor_role="pm")
    except LongTermMemoryPermissionError:
        pass
    else:
        raise AssertionError("PM must not directly promote long-term safety rules")

    approved = long_term.promote(candidate.memory_id, actor_role="human")
    assert approved.status == "approved"
    active = long_term.active_context(scopes=["project"], project_profile="common-park")
    assert active["record_refs"] == [approved.memory_id]
    assert file_sha256(long_term.records_path)

    restarted = LongTermMemoryStore(tmp_path)
    assert restarted.active_context(scopes=["project"], project_profile="common-park")["record_refs"] == [approved.memory_id]

    replacement = restarted.supersede(
        approved.memory_id,
        text="common-park writes must stay in isolated workspaces and preserve original git status",
        actor_role="human",
        provenance={"reason": "more precise"},
    )
    restarted.revoke(replacement.memory_id, actor_role="human", reason="demonstrate revoked filtering")
    assert restarted.active_context(scopes=["project"], project_profile="common-park")["record_refs"] == []

    with pytest.raises(LongTermMemorySafetyError):
        restarted.propose(
            scope="user",
            memory_type="stable_preference",
            text="token lin_api_abc123 should never be stored",
            actor_role="pm",
        )

    with pytest.raises(PermissionError):
        task_a.add_role_note("developer_consultant", "bad pm write", actor_role="pm")
    with pytest.raises(PermissionError):
        task_a.add_role_note("developer_executor", "bad consultant write", actor_role="developer_consultant")
    with pytest.raises(PermissionError):
        task_a.add_role_note("reviewer", "bad executor write", actor_role="developer_executor")
    with pytest.raises(PermissionError):
        task_a.add_role_note("pm", "bad reviewer write", actor_role="reviewer")

    task_a.add_role_note("pm", "task A private")
    task_b.add_role_note("pm", "task B private")
    context_a = task_a.build_context("pm")
    context_b = task_b.build_context("pm")
    assert context_a["task_id"] == "task-a"
    assert context_b["task_id"] == "task-b"
    assert context_a["context_id"] != context_b["context_id"]
    assert all(fact["task_id"] == "task-a" for fact in context_a["shared_facts"])
    assert all(fact["task_id"] == "task-b" for fact in context_b["shared_facts"])
    assert len(restarted.list_audit()) >= 5


def test_model_invocation_evidence_fail_closed_cases():
    base = {
        "role": "reviewer",
        "model_requested": "gpt-5.3-codex-spark",
        "actual_model": None,
        "actual_model_verification_status": "UNAVAILABLE_FROM_PROVIDER",
        "fake_backend_used": False,
        "fallback_used": False,
    }
    assert validate_model_invocation_evidence([base])["status"] == "PASSED"
    with pytest.raises(Exception, match="actual_model"):
        validate_model_invocation_evidence([{**base, "actual_model": "gpt-5.3-codex-spark"}])
    with pytest.raises(Exception, match="does not match"):
        validate_model_invocation_evidence(
            [
                {
                    **base,
                    "actual_model": "other-model",
                    "actual_model_verification_status": "VERIFIED_FROM_PROVIDER_TRACE",
                }
            ]
        )
    with pytest.raises(Exception, match="fake"):
        validate_model_invocation_evidence([{**base, "fake_backend_used": True}])
    with pytest.raises(Exception, match="fallback"):
        validate_model_invocation_evidence([{**base, "fallback_used": True}])
    with pytest.raises(Exception, match="Reviewer"):
        validate_model_invocation_evidence([{**base, "role": "pm"}])


def test_provider_runtime_session_model_is_captured_without_runner_backfill(tmp_path):
    session_path = tmp_path / "rollout.jsonl"
    turn_id = "turn-provider-model-1"
    session_path.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"model_provider": "openai"}}),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "turn_context",
                            "turn_id": turn_id,
                            "model": "gpt-5.3-codex-spark",
                            "model_context_window": 121600,
                        },
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )

    class ThreadRead:
        thread = type("ThreadValue", (), {"path": str(session_path)})()

    class Thread:
        def read(self, *, include_turns):
            assert include_turns is True
            return ThreadRead()

    result = type("Result", (), {"id": turn_id})()
    metadata = RealCodexSdkModelClient._provider_metadata_from_runtime(Thread(), result)

    assert metadata["provider_actual_model"] == "gpt-5.3-codex-spark"
    assert metadata["provider_runtime_turn_id"] == turn_id
    assert metadata["provider_runtime_session_sha256"]
    assert "payload.model" in metadata["provider_actual_model_field_path"]

    session_path.write_text(
        json.dumps(
            {
                "type": "turn_context",
                "payload": {
                    "turn_id": turn_id,
                    "model": "gpt-5.3-codex-spark",
                    "model_context_window": 121600,
                },
            }
        ),
        encoding="utf-8",
    )
    metadata = RealCodexSdkModelClient._provider_metadata_from_runtime(Thread(), result)
    assert metadata["provider_actual_model"] == "gpt-5.3-codex-spark"
    assert "turn_context.payload.model" in metadata["provider_actual_model_field_path"]


def _seed_common_park(root: Path) -> Path:
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_smoke.py").write_text(
        "def test_smoke():\n    assert True\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text(
        "\n".join(
            [
                "# common-park",
                "",
                "This pilot keeps a no-database baseline for local testing.",
                "FileStore is the runtime storage path.",
                "schema.sql is documentation only, not a runtime dependency.",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        "\n".join(
            [
                "[project]",
                'name = "common-park-crawler-platform"',
                'description = "No-database configurable crawler platform"',
                'requires-python = ">=3.10"',
                "dependencies = []",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return root
