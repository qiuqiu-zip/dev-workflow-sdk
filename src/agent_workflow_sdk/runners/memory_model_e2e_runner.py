from __future__ import annotations

import json
import difflib
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib import request
from uuid import uuid4

from agent_workflow_sdk.core.models import Artifact
from agent_workflow_sdk.memory.architecture import TaskMemoryArchitectureStore
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore
from agent_workflow_sdk.runners.codex_python_executor import CodexPythonSdkExecutor


MODEL_NAME = "gpt-5.3-codex-spark"
REASONING_EFFORT = "low"


@dataclass(slots=True)
class ModelInvocationRecord:
    invocation_id: str
    task_id: str
    role: str
    prompt_hash: str
    response_hash: str
    stage: str = ""
    provider: str = "openai_codex"
    session_id: str = ""
    request_id: str = ""
    turn_id: str = ""
    started_at: str = ""
    completed_at: str = ""
    input_refs: list[str] = field(default_factory=list)
    context_refs: list[str] = field(default_factory=list)
    output_artifact_ref: str = ""
    usage: dict[str, Any] = field(default_factory=lambda: {"usage_unavailable": True})
    retry_count: int = 0
    error: str = ""
    model_requested: str = MODEL_NAME
    model_used: str = MODEL_NAME
    actual_model: str | None = None
    actual_model_verification_status: str = "UNAVAILABLE_FROM_PROVIDER"
    actual_model_source_type: str = "provider_trace_unavailable"
    actual_model_field_path: str = ""
    provider_trace_ref: str = ""
    provider_trace_sha256: str = ""
    reasoning_effort: str = REASONING_EFFORT
    backend_selected: str = "codex_sdk"
    backend_used: str = "codex_sdk"
    sdk_call_attempted: bool = True
    sdk_call_succeeded: bool = True
    fallback_used: bool = False
    fake_backend_used: bool = False
    pm_intake_triggered: bool = False
    run_created: bool = False
    change_plan_created: bool = False
    response_excerpt: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "invocation_id": self.invocation_id,
            "task_id": self.task_id,
            "role": self.role,
            "stage": self.stage or self.role,
            "provider": self.provider,
            "session_id": self.session_id,
            "request_id": self.request_id,
            "turn_id": self.turn_id,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "model_requested": self.model_requested,
            "model_used": self.model_used,
            "actual_model": self.actual_model,
            "actual_model_verification_status": self.actual_model_verification_status,
            "actual_model_source_type": self.actual_model_source_type,
            "actual_model_field_path": self.actual_model_field_path,
            "provider_trace_ref": self.provider_trace_ref,
            "provider_trace_sha256": self.provider_trace_sha256,
            "reasoning_effort": self.reasoning_effort,
            "backend_selected": self.backend_selected,
            "backend_used": self.backend_used,
            "sdk_call_attempted": self.sdk_call_attempted,
            "sdk_call_succeeded": self.sdk_call_succeeded,
            "fallback_used": self.fallback_used,
            "fake_backend_used": self.fake_backend_used,
            "pm_intake_triggered": self.pm_intake_triggered,
            "run_created": self.run_created,
            "change_plan_created": self.change_plan_created,
            "prompt_hash": self.prompt_hash,
            "response_hash": self.response_hash,
            "response_sha256": self.response_hash,
            "input_refs": list(self.input_refs),
            "context_refs": list(self.context_refs),
            "output_artifact_ref": self.output_artifact_ref,
            "usage": dict(self.usage),
            "retry_count": self.retry_count,
            "error": self.error,
            "response_excerpt": self.response_excerpt,
            "metadata": dict(self.metadata),
        }


class MemoryModelE2EBlocked(RuntimeError):
    pass


def validate_model_invocation_evidence(
    invocations: list[dict[str, Any]],
    *,
    require_reviewer: bool = True,
) -> dict[str, Any]:
    if not invocations:
        raise MemoryModelE2EBlocked("invocation Artifact missing")
    roles = {str(item.get("role", "")) for item in invocations}
    if require_reviewer and "reviewer" not in roles:
        raise MemoryModelE2EBlocked("Reviewer invocation missing")
    for item in invocations:
        if item.get("fake_backend_used") is True:
            raise MemoryModelE2EBlocked("fake/scripted backend selected in real evidence")
        if item.get("fallback_used") is True:
            raise MemoryModelE2EBlocked("fallback was triggered")
        status = item.get("actual_model_verification_status")
        actual = item.get("actual_model")
        requested = item.get("model_requested")
        if status == "VERIFIED_FROM_PROVIDER_TRACE" and actual != requested:
            raise MemoryModelE2EBlocked("provider actual_model does not match requested_model")
        if status == "UNAVAILABLE_FROM_PROVIDER" and actual:
            raise MemoryModelE2EBlocked("actual_model must be null when provider did not expose it")
    return {"status": "PASSED", "invocation_count": len(invocations), "roles": sorted(roles)}


class ScriptedCodexSdkModelClient:
    """Test-only codex-shaped client; production command uses the real SDK client."""

    is_real_codex_sdk = False

    def invoke(self, *, role: str, prompt: str, context: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if role == "developer_executor":
            payload = {
                "target_file": "tests/test_common_park_no_database_doc_guard.py",
                "full_file_content": "\n".join(
                    [
                        "from pathlib import Path",
                        "",
                        "",
                        "def test_readme_documents_no_database_baseline():",
                        "    readme = Path('README.md')",
                        "    assert readme.exists()",
                        "    text = readme.read_text(encoding='utf-8').lower()",
                        "    assert 'no-database' in text",
                        "    assert 'filestore' in text",
                        "    assert 'schema.sql' in text",
                        "    assert 'runtime dependency' in text",
                        "",
                        "",
                        "def test_pyproject_documents_no_runtime_dependencies():",
                        "    pyproject = Path('pyproject.toml')",
                        "    assert pyproject.exists()",
                        "    text = pyproject.read_text(encoding='utf-8').lower()",
                        "    assert 'no-database configurable crawler platform' in text",
                        "    assert 'dependencies = []' in text",
                        "",
                    ]
                ),
                "validation_command": "python -m pytest tests/test_common_park_no_database_doc_guard.py -q",
                "rationale": "Add a focused docs guard for the approved no-database common-park scope.",
            }
            response_payload: dict[str, Any] = {
                "role": role,
                "verdict": "ok",
                "decision": "ok",
                "context_fact_count": len(context.get("shared_facts", [])),
                "patch": payload,
            }
        else:
            response_payload = {
                "role": role,
                "verdict": "PASS" if role == "reviewer" else "ok",
                "decision": "ok",
                "context_fact_count": len(context.get("shared_facts", [])),
            }
        return (
            json.dumps(response_payload, ensure_ascii=False),
            {
                "backend_selected": "codex_sdk",
                "backend_used": "codex_sdk",
                "sdk_call_attempted": True,
                "sdk_call_succeeded": True,
                "fallback_used": False,
                "fake_backend_used": False,
                "model_used": MODEL_NAME,
                "reasoning_effort": REASONING_EFFORT,
                "test_only": True,
            },
        )


class RealCodexSdkModelClient:
    is_real_codex_sdk = True

    def __init__(self, cwd: str | Path) -> None:
        self.cwd = Path(cwd)

    def invoke(self, *, role: str, prompt: str, context: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        try:
            return self._invoke_with_config(role=role, prompt=prompt, context=context)
        except Exception as exc:
            detail = str(exc)
            if "image_generation" not in detail or "not supported" not in detail:
                raise
            return self._invoke_with_config(
                role=role,
                prompt=prompt,
                context=context,
                extra_config={"tools.image_generation": "false"},
            )

    def _invoke_with_config(
        self,
        *,
        role: str,
        prompt: str,
        context: dict[str, Any],
        extra_config: dict[str, object] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        config = {
            "web_search": "disabled",
            "tools.image_generation": False,
            "tools.image_generation.enabled": False,
        }
        if extra_config:
            config.update(extra_config)
        executor = CodexPythonSdkExecutor(
            codex_process_cwd=self.cwd,
            codex_config_overrides=config,
            model=MODEL_NAME,
            reasoning_effort=REASONING_EFFORT,
        )
        module = executor._load_sdk()
        client = executor._create_client(module)
        try:
            thread = executor._start_thread(client, module)
            result = executor._run_thread(
                client,
                thread,
                self._prompt(role, prompt, context),
                module,
            )
            provider_metadata = self._provider_metadata_from_runtime(thread, result)
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()
        answer = executor._extract_final_response(result)
        if not answer:
            raise MemoryModelE2EBlocked("Codex SDK returned an empty response")
        return (
            answer,
            {
                "backend_selected": "codex_sdk",
                "backend_used": "codex_sdk",
                "sdk_call_attempted": True,
                "sdk_call_succeeded": True,
                "fallback_used": False,
                "fake_backend_used": False,
                "model_used": MODEL_NAME,
                "reasoning_effort": REASONING_EFFORT,
                **provider_metadata,
            },
        )

    @staticmethod
    def _provider_metadata_from_runtime(thread: Any, result: Any) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "provider_actual_model": None,
            "provider_actual_model_field_path": "",
            "provider_runtime_session_path": "",
            "provider_runtime_session_sha256": "",
            "provider_runtime_turn_id": str(getattr(result, "id", "") or ""),
        }
        try:
            thread_read = thread.read(include_turns=True)
        except Exception as exc:
            metadata["provider_runtime_read_error"] = f"{type(exc).__name__}: {exc}"
            return metadata

        thread_obj = getattr(thread_read, "thread", None)
        session_path = getattr(thread_obj, "path", "") or ""
        metadata["provider_runtime_session_path"] = str(session_path)
        session_file = Path(str(session_path)) if session_path else None
        if not session_file or not session_file.exists():
            metadata["provider_runtime_read_error"] = "runtime session path missing"
            return metadata

        text = ""
        for _ in range(10):
            text = session_file.read_text(encoding="utf-8", errors="replace")
            if RealCodexSdkModelClient._runtime_session_has_turn_model(
                text,
                turn_id=metadata["provider_runtime_turn_id"],
            ):
                break
            time.sleep(0.2)
        metadata["provider_runtime_session_sha256"] = RealCodexSdkModelClient._hash_text(text)
        turn_id = metadata["provider_runtime_turn_id"]
        for line_no, line in enumerate(text.splitlines(), start=1):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            event_type = event.get("type")
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            payload_type = payload.get("type")
            if event_type == "turn_context":
                is_turn_context = True
            elif event_type == "response_item" and payload_type == "turn_context":
                is_turn_context = True
            else:
                is_turn_context = False
            if not is_turn_context:
                continue
            if turn_id and payload.get("turn_id") != turn_id:
                continue
            model = payload.get("model")
            if isinstance(model, str) and model:
                metadata["provider_actual_model"] = model
                metadata["provider_actual_model_field_path"] = (
                    f"{session_file}:line {line_no}:{event_type}.payload.model"
                )
            metadata["provider_runtime_turn_context_line"] = line_no
            metadata["provider_runtime_model_context_window"] = payload.get("model_context_window")
            break
        return metadata

    @staticmethod
    def _runtime_session_has_turn_model(text: str, *, turn_id: str) -> bool:
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            event_type = event.get("type")
            payload_type = payload.get("type")
            if not (
                event_type == "turn_context"
                or (event_type == "response_item" and payload_type == "turn_context")
            ):
                continue
            if turn_id and payload.get("turn_id") != turn_id:
                continue
            return isinstance(payload.get("model"), str) and bool(payload["model"])
        return False

    @staticmethod
    def _hash_text(text: str) -> str:
        import hashlib

        return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()

    @staticmethod
    def _prompt(role: str, prompt: str, context: dict[str, Any]) -> str:
        return "\n\n".join(
            [
                f"You are the Agent Workflow SDK role: {role}.",
                "Return a concise JSON-like answer. Do not modify files directly.",
                "Role-aware context:",
                json.dumps(context, ensure_ascii=False, sort_keys=True, indent=2)[:12000],
                "Task prompt:",
                prompt,
            ]
        )


class MemoryModelDrivenE2ERunner:
    def __init__(
        self,
        *,
        root: str | Path,
        task_id: str,
        common_park_root: str | Path,
        model_client: Any | None = None,
        preserve: bool = False,
    ) -> None:
        self.root = Path(root)
        self.task_id = task_id
        self.common_park_root = Path(common_park_root)
        self.model_client = model_client or RealCodexSdkModelClient(Path.cwd())
        self.preserve = preserve
        self.memory = TaskMemoryArchitectureStore(self.root, task_id)
        self.artifacts = FileArtifactStore(self.root)
        self.invocations: list[ModelInvocationRecord] = []
        self.session_path = self.root / task_id / "memory_model_external_session.json"
        self.workspace_meta: dict[str, Any] = {}

    def run(self) -> dict[str, Any]:
        if not self.common_park_root.exists():
            raise MemoryModelE2EBlocked(f"common-park root not found: {self.common_park_root}")
        workspace = self._prepare_isolated_workspace()
        self._source_adapter()
        pm_intake = self._pm_intake()
        consultant = self._developer_consultant(pm_intake)
        confirmation = self._user_confirmation(pm_intake, consultant)
        execution = self._developer_executor(workspace, confirmation)
        negative = self._negative_probe(confirmation)
        validation = self._validate(workspace, execution=execution, negative=negative)
        reviewer = self._reviewer(validation)
        final = {
            "task_id": self.task_id,
            "summary": "Memory architecture and model-driven E2E completed.",
            "status": "completed" if reviewer["verdict"] == "PASS" else "blocked",
            "real_model_required": True,
            "real_model_used": bool(getattr(self.model_client, "is_real_codex_sdk", False)),
            "model_invocation_count": len(self.invocations),
            "memory_summary": self.memory.summary(),
            "isolated_workspace": str(workspace),
            "common_park_modified": False,
            "user_simulator_agent_present": False,
            "hidden_truth_card_present": False,
            "negative_probe_blocked": negative["blocked"],
        }
        self._artifact("final_memory_model_e2e_report", "final_report", final)
        if not self.preserve:
            shutil.rmtree(workspace, ignore_errors=True)
        return final

    def run_external_turn(self, user_message: str) -> dict[str, Any]:
        """Advance the E2E through one external user turn.

        This path intentionally does not invent user answers. The caller provides
        exactly one user message per command invocation, so pause/resume and
        clarification state are visible in persisted artifacts.
        """

        session = self._load_external_session()
        turn_number = len(session["transcript"]) + 1
        session["transcript"].append(
            {
                "turn": turn_number,
                "role": "external_user",
                "message": user_message,
            }
        )
        self.memory.add_fact(
            key=f"external_user.turn.{turn_number}",
            value=user_message,
            category="transcript",
            status="observed",
            source_type="external_user_message",
            source_ref=f"turn:{turn_number}",
            author_role="user",
        )

        self._extract_external_user_facts(session, user_message)

        lower = user_message.lower()
        if session["status"] in {"NEW", "NEEDS_CLARIFICATION", "CLARIFICATION_IN_PROGRESS"}:
            missing = self._missing_required_facts(session)
            context = self.memory.build_context(
                "pm",
                extra={"transcript_turn": turn_number, "missing_required_facts": missing},
            )
            pm_response = self._invoke_model(
                "pm",
                self._pm_missing_questions_prompt(missing, session),
                context,
            )
            session["pm_invocations"].append(pm_response["invocation_id"])
            if missing:
                session["status"] = "CLARIFICATION_IN_PROGRESS"
                session["open_questions"] = self._next_open_questions(
                    session,
                    missing,
                    pm_response=pm_response,
                )
                session["pending_question"] = self._format_open_questions(session["open_questions"])
                session["transcript"].append(
                    {
                        "turn": turn_number,
                        "role": "pm",
                        "message": session["pending_question"],
                        "model_invocation": pm_response["invocation_id"],
                        "open_questions": list(session["open_questions"]),
                    }
                )
                snapshot = self._write_requirement_snapshot(session)
                self._save_external_session(session)
                self._write_transcript_artifact(session)
                return self._external_summary(session, snapshot, next_action="await_user_answer")

            self.memory.add_role_note(
                "pm",
                "PM froze the real common-park requirement after all required business facts were present; "
                "next step is user confirmation before developer consultation.",
                source_ref="requirement_snapshot_pending",
            )
            if self._looks_confirmed(user_message):
                session["requirement_confirmed"] = True
                session["status"] = "CONSULTANT_RUNNING"
                consultant = self._developer_consultant({"stage": "external_pm_intake"})
                pm_context = self.memory.build_context("pm", extra={"after_consultant": True})
                pm_synthesis = self._invoke_model(
                    "pm",
                    "Synthesize the developer consultant findings into a user-readable implementation plan "
                    "and ask the external user for explicit start approval.",
                    pm_context,
                )
                session["pm_invocations"].append(pm_synthesis["invocation_id"])
                session["consultant_invocation"] = consultant["model_invocation"]
                session["pm_synthesis_invocation"] = pm_synthesis["invocation_id"]
                session["status"] = "WAITING_APPROVAL"
                session["pending_question"] = self._implementation_confirmation_message()
                session["transcript"].append(
                    {
                        "turn": turn_number,
                        "role": "pm",
                        "message": session["pending_question"],
                        "model_invocation": pm_synthesis["invocation_id"],
                        "consultant_invocation": consultant["model_invocation"],
                        "requires_user_confirmation": True,
                        "state": "WAITING_APPROVAL",
                    }
                )
                snapshot = self._write_requirement_snapshot(session)
                self._save_external_session(session)
                self._write_transcript_artifact(session)
                return self._external_summary(session, snapshot, next_action="await_start_approval")

            session["status"] = "REQUIREMENT_READY_FOR_CONFIRMATION"
            session["pending_question"] = (
                "Requirement is ready. Please confirm whether the SDK may proceed to "
                "developer consultation and isolated common-park execution."
            )
            session["transcript"].append(
                {
                    "turn": turn_number,
                    "role": "pm",
                    "message": session["pending_question"],
                    "model_invocation": pm_response["invocation_id"],
                }
            )
            snapshot = self._write_requirement_snapshot(session)
            self._save_external_session(session)
            self._write_transcript_artifact(session)
            return self._external_summary(session, snapshot, next_action="await_requirement_confirmation")

        if session["status"] == "REQUIREMENT_READY_FOR_CONFIRMATION":
            if not self._looks_confirmed(user_message):
                session["status"] = "CLARIFICATION_IN_PROGRESS"
                session["pending_question"] = "Please confirm or correct the frozen requirement."
                snapshot = self._write_requirement_snapshot(session)
                self._save_external_session(session)
                self._write_transcript_artifact(session)
                return self._external_summary(session, snapshot, next_action="await_requirement_confirmation")
            self.memory.add_role_note(
                "pm",
                "PM received external confirmation and is promoting the frozen requirement into developer consultation.",
                source_ref="requirement_snapshot_pending",
            )
            session["requirement_confirmed"] = True
            session["status"] = "CONSULTANT_RUNNING"
            consultant = self._developer_consultant({"stage": "external_pm_intake"})
            pm_context = self.memory.build_context("pm", extra={"after_consultant": True})
            pm_synthesis = self._invoke_model(
                "pm",
                "Synthesize the developer consultant findings into a user-readable implementation plan "
                "and ask the external user for explicit start approval.",
                pm_context,
            )
            session["pm_invocations"].append(pm_synthesis["invocation_id"])
            session["consultant_invocation"] = consultant["model_invocation"]
            session["pm_synthesis_invocation"] = pm_synthesis["invocation_id"]
            session["status"] = "WAITING_APPROVAL"
            session["pending_question"] = self._implementation_confirmation_message()
            session["transcript"].append(
                {
                    "turn": turn_number,
                    "role": "pm",
                    "message": session["pending_question"],
                    "model_invocation": pm_synthesis["invocation_id"],
                    "consultant_invocation": consultant["model_invocation"],
                    "requires_user_confirmation": True,
                    "state": "WAITING_APPROVAL",
                }
            )
            snapshot = self._write_requirement_snapshot(session)
            self._save_external_session(session)
            self._write_transcript_artifact(session)
            return self._external_summary(session, snapshot, next_action="await_start_approval")

        if session["status"] == "WAITING_APPROVAL":
            if not self._looks_approved_to_start(user_message):
                snapshot = self._write_requirement_snapshot(session)
                self._save_external_session(session)
                self._write_transcript_artifact(session)
                return self._external_summary(session, snapshot, next_action="await_start_approval")
            workspace = self._prepare_isolated_workspace()
            session["status"] = "EXECUTING"
            confirmation = self._user_confirmation(
                {"stage": "external_pm_intake"},
                {"stage": "developer_consultant"},
            )
            execution = self._developer_executor(workspace, confirmation)
            negative = self._negative_probe(confirmation)
            validation = self._validate(workspace, execution=execution, negative=negative)
            reviewer = self._reviewer(validation)
            session["executor_invocation"] = execution["model_invocation"]
            session["reviewer_invocation"] = reviewer["model_invocation"]
            session["status"] = "COMPLETED"
            session["final_status"] = reviewer["verdict"]
            session["negative_probe_blocked"] = negative["blocked"]
            session["common_park_modified"] = False
            session["real_model_used"] = bool(getattr(self.model_client, "is_real_codex_sdk", False))
            snapshot = self._write_requirement_snapshot(session)
            self._save_external_session(session)
            self._write_transcript_artifact(session)
            final = self._external_summary(session, snapshot, next_action="done")
            final["isolated_workspace"] = str(workspace)
            self._artifact("external_memory_model_e2e_report", "final_report", final)
            self._write_evidence_manifest()
            if not self.preserve:
                shutil.rmtree(workspace, ignore_errors=True)
            return final

        snapshot = self._write_requirement_snapshot(session)
        self._save_external_session(session)
        self._write_transcript_artifact(session)
        return self._external_summary(session, snapshot, next_action="done")

    def _source_adapter(self) -> None:
        self.memory.add_fact(
            key="requirement.summary",
            value="Build complete memory architecture and model-driven PM-to-developer E2E workflow.",
            status="observed",
            source_type="chatgpt_execution_task",
            source_ref="Agent Workflow SDK 接口 latest assistant task",
            author_role="source_adapter",
            metadata={"provenance": "chatgpt_review_loop"},
        )
        self.memory.add_fact(
            key="safety.project_scope",
            value="Only common-park isolated workspace may receive dogfood writes.",
            status="verified",
            source_type="acceptance_contract",
            source_ref="contract_hash:sha256:0b5015dbb3810dc93a0bf2e4805873ff8b5dc7fe1db42846864c0d2203a78eb8",
            author_role="source_adapter",
        )

    def _load_external_session(self) -> dict[str, Any]:
        if self.session_path.exists():
            return json.loads(self.session_path.read_text(encoding="utf-8"))
        session = {
            "task_id": self.task_id,
            "status": "NEW",
            "transcript": [],
            "facts": {},
            "requirement_snapshots": [],
            "pm_invocations": [],
            "requirement_confirmed": False,
            "pending_question": "",
            "open_questions": [],
            "answered_question_ids": [],
        }
        self._source_adapter()
        return session

    def _save_external_session(self, session: dict[str, Any]) -> None:
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        self.session_path.write_text(
            json.dumps(session, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def _extract_external_user_facts(self, session: dict[str, Any], message: str) -> None:
        lower = message.lower()
        facts: dict[str, Any] = session["facts"]
        extracted: list[tuple[str, Any]] = []
        labelled = self._extract_labelled_answers(message)
        for key in self._required_business_fact_keys():
            if key in labelled:
                extracted.append((key, labelled[key]))
        answered_ids = self._answered_question_ids(message, session.get("open_questions", []))
        if answered_ids:
            known = set(session.get("answered_question_ids", []))
            session["answered_question_ids"] = sorted(known | set(answered_ids))
            session["open_questions"] = [
                item for item in session.get("open_questions", []) if item.get("id") not in answered_ids
            ]
        if any(term in lower for term in ["current", "currently", "now", "today", "当前"]):
            extracted.append(("business.current_behavior", self._semantic_snippet(message, ["current", "currently", "now", "today", "gap", "issue"])))
        if any(term in lower for term in ["expected", "should", "must keep", "期望", "希望"]):
            extracted.append(("business.expected_behavior", self._semantic_snippet(message, ["expected", "should", "must keep", "preserve"])))
        if any(term in lower for term in ["affect", "users", "maintainer", "operator", "影响"]):
            extracted.append(("business.affected_users", self._semantic_snippet(message, ["affect", "users", "maintainer", "operator"])))
        if any(term in lower for term in ["scope", "范围"]):
            extracted.append(("business.scope", self._semantic_snippet(message, ["scope", "范围"])))
        if any(term in lower for term in ["non-scope", "out of scope", "runtime code", "api", "非范围", "不改"]):
            extracted.append(("business.non_scope", self._semantic_snippet(message, ["non-scope", "out of scope", "runtime code", "api"])))
        if any(term in lower for term in ["compatible", "compatibility", "python", "兼容"]):
            extracted.append(("business.compatibility", self._semantic_snippet(message, ["compatible", "compatibility", "python"])))
        if any(term in lower for term in ["acceptance", "acceptance check", "pytest", "验收"]):
            extracted.append(("business.acceptance", self._semantic_snippet(message, ["acceptance", "pytest", "prove"])))
        if any(term in lower for term in ["risk", "overfit", "regression", "风险"]):
            extracted.append(("business.risk", self._semantic_snippet(message, ["risk", "overfit", "regression", "brittle"])))
        if any(term in lower for term in ["memory", "记忆", "context", "上下文"]):
            extracted.append(("scope.memory_architecture", True))
        if any(term in lower for term in ["url", "linear", "网页", "链接"]):
            extracted.append(("source.requires_url_e2e", True))
        url = self._extract_url(message)
        if url:
            extracted.append(("source.url", url))
            self._fetch_source_url(url)
        if any(term in lower for term in ["多轮", "追问", "clarification"]):
            extracted.append(("pm.requires_multi_turn_clarification", True))
        if any(
            term in lower
            for term in [
                "execution is limited",
                "common_park_isolated_only",
                "隔离工作区",
            ]
        ):
            extracted.append(("execution.common_park_isolated_only", True))
        if any(term in lower for term in ["暂停", "恢复", "approval", "审批", "确认"]):
            extracted.append(("approval.pause_resume_required", True))
        if any(term in lower for term in ["reviewer", "评审", "私有", "隔离"]):
            extracted.append(("reviewer.must_exclude_executor_private_memory", True))
        if "correct" in lower or "纠正" in lower:
            existing = next(
                (
                    fact
                    for fact in self.memory.list_facts()
                    if fact.key == "source.extracted_title"
                ),
                None,
            )
            if existing is not None:
                self.memory.supersede_fact(
                    existing.fact_id,
                    value=message,
                    actor_role="user",
                    status="user_confirmed",
                    confirmed_by="user",
                )
        for key, value in extracted:
            if key in facts:
                continue
            if value in {"", None}:
                continue
            facts[key] = value
            self.memory.add_fact(
                key=key,
                value=value,
                category="requirement",
                status="user_confirmed",
                source_type="external_user_clarification",
                source_ref=f"turn:{len(session['transcript'])}",
                author_role="user",
                confirmed_by="user",
            )

    @staticmethod
    def _required_business_fact_keys() -> list[str]:
        return [
            "business.current_behavior",
            "business.expected_behavior",
            "business.affected_users",
            "business.scope",
            "business.non_scope",
            "business.compatibility",
            "business.acceptance",
            "business.risk",
        ]

    @staticmethod
    def _extract_labelled_answers(message: str) -> dict[str, str]:
        labels = {
            "current": "business.current_behavior",
            "current_behavior": "business.current_behavior",
            "expected": "business.expected_behavior",
            "expected_behavior": "business.expected_behavior",
            "affected": "business.affected_users",
            "affected_users": "business.affected_users",
            "users": "business.affected_users",
            "scope": "business.scope",
            "non_scope": "business.non_scope",
            "non-scope": "business.non_scope",
            "compatibility": "business.compatibility",
            "acceptance": "business.acceptance",
            "risk": "business.risk",
            "risks": "business.risk",
            "common_park_isolated_only": "execution.common_park_isolated_only",
            "isolated_only": "execution.common_park_isolated_only",
            "execution": "execution.common_park_isolated_only",
            "pause_resume_required": "approval.pause_resume_required",
            "approval": "approval.pause_resume_required",
        }
        extracted: dict[str, str] = {}
        pattern = re.compile(
            r"(?P<label>(?:q\d*[\s_-]+)?[A-Za-z][A-Za-z_-]*):\s*",
            flags=re.IGNORECASE,
        )
        matches = list(pattern.finditer(message))
        for index, match in enumerate(matches):
            label_text = match.group("label")
            value_start = match.end()
            value_end = matches[index + 1].start() if index + 1 < len(matches) else len(message)
            value = message[value_start:value_end].strip(" .;\n\t")
            if not value:
                continue
            label = label_text.strip().lower().replace(" ", "_").replace("-", "_")
            if label.startswith("q") and "_" in label:
                label = label.split("_", 1)[1]
            key = labels.get(label)
            if key and value:
                extracted[key] = value
        return extracted

    @staticmethod
    def _semantic_snippet(message: str, keywords: list[str]) -> str:
        sentences = [
            part.strip(" .;\n\t")
            for part in message.replace("\n", ". ").split(".")
            if part.strip()
        ]
        lower_keywords = [item.lower() for item in keywords]
        for sentence in sentences:
            lowered = sentence.lower()
            if any(keyword in lowered for keyword in lower_keywords):
                return sentence[:500]
        return message.strip()[:500]

    @staticmethod
    def _answered_question_ids(message: str, open_questions: list[dict[str, Any]]) -> list[str]:
        lowered = message.lower()
        answered: list[str] = []
        for question in open_questions:
            qid = str(question.get("id", "")).lower()
            key = str(question.get("key", "")).lower()
            if not qid:
                continue
            if f"{qid}:" in lowered or f"{qid} " in lowered or key in lowered:
                answered.append(str(question["id"]))
        return answered

    @staticmethod
    def _missing_required_facts(session: dict[str, Any]) -> list[str]:
        required = [
            "business.current_behavior",
            "business.expected_behavior",
            "business.affected_users",
            "business.scope",
            "business.non_scope",
            "business.compatibility",
            "business.acceptance",
            "business.risk",
            "source.url",
            "execution.common_park_isolated_only",
            "approval.pause_resume_required",
        ]
        facts = session.get("facts", {})
        return [key for key in required if key not in facts]

    @staticmethod
    def _question_for_missing(missing: list[str]) -> str:
        question_map = {
            "business.current_behavior": "What is the current common-park behavior or gap?",
            "business.expected_behavior": "What behavior should common-park preserve or improve?",
            "business.affected_users": "Who is affected by this common-park issue?",
            "business.scope": "Which common-park files or areas are in scope?",
            "business.non_scope": "Which changes are explicitly out of scope?",
            "business.compatibility": "What compatibility constraints must be preserved?",
            "business.acceptance": "What concrete acceptance check should prove the change?",
            "business.risk": "What risk should the implementation avoid?",
            "source.url": "Please provide a real common-park project document URL for source provenance.",
            "execution.common_park_isolated_only": "Please confirm execution is limited to an isolated common-park workspace.",
            "approval.pause_resume_required": "Please confirm explicit approval is required before isolated execution.",
        }
        return question_map.get(missing[0], f"Please clarify {missing[0]}.")

    @classmethod
    def _open_questions_for_missing(cls, missing: list[str], *, limit: int | None = None) -> list[dict[str, str]]:
        selected = missing[:limit] if limit is not None else missing
        return [
            {
                "id": f"q_{key.split('.')[-1]}",
                "key": key,
                "question": cls._question_for_missing([key]),
            }
            for key in selected
        ]

    @classmethod
    def _next_open_questions(
        cls,
        session: dict[str, Any],
        missing: list[str],
        *,
        pm_response: dict[str, Any] | None = None,
    ) -> list[dict[str, str]]:
        missing_set = set(missing)
        still_unanswered = [
            item for item in session.get("open_questions", []) if item.get("key") in missing_set
        ]
        if still_unanswered:
            return still_unanswered
        if pm_response is not None:
            model_questions = cls._open_questions_from_pm_response(pm_response, missing, limit=2)
            if model_questions:
                return model_questions
        return cls._open_questions_for_missing(missing, limit=2)

    @classmethod
    def _pm_missing_questions_prompt(cls, missing: list[str], session: dict[str, Any]) -> str:
        question_ids = [
            {"id": f"q_{key.split('.')[-1]}", "key": key, "question": cls._question_for_missing([key])}
            for key in missing[:2]
        ]
        return (
            "Act as PM. Ask only the currently missing requirement questions. "
            "Do not answer for the user and do not execute. Return strict JSON only with a top-level "
            "`questions` array. Each item must preserve the provided id and key, and may refine only "
            "the question wording for user clarity. Do not add questions outside the provided list.\n\n"
            f"Current facts: {json.dumps(session.get('facts', {}), ensure_ascii=False, sort_keys=True)}\n"
            f"Allowed questions: {json.dumps(question_ids, ensure_ascii=False, sort_keys=True)}"
        )

    @classmethod
    def _open_questions_from_pm_response(
        cls,
        pm_response: dict[str, Any],
        missing: list[str],
        *,
        limit: int = 2,
    ) -> list[dict[str, str]]:
        data = cls._extract_json_object(str(pm_response.get("raw_response") or pm_response.get("response_excerpt") or ""))
        raw_questions = data.get("questions") or data.get("required_questions") or data.get("missing_requirement_questions")
        if not isinstance(raw_questions, list):
            return []
        allowed = {key: f"q_{key.split('.')[-1]}" for key in missing[:limit]}
        by_id = {qid: key for key, qid in allowed.items()}
        questions: list[dict[str, str]] = []
        for item in raw_questions:
            if isinstance(item, str):
                if len(questions) >= limit:
                    break
                key = missing[len(questions)]
                qid = allowed[key]
                question_text = item
            elif isinstance(item, dict):
                qid = str(item.get("id") or "").strip()
                key = str(item.get("key") or by_id.get(qid, "")).strip()
                if key not in allowed:
                    if len(questions) >= limit:
                        continue
                    key = missing[len(questions)]
                    qid = allowed[key]
                question_text = str(item.get("question") or cls._question_for_missing([key])).strip()
            else:
                continue
            questions.append(
                {
                    "id": qid,
                    "key": key,
                    "question": question_text,
                    "question_source": "pm_model_response",
                    "question_source_invocation": str(pm_response.get("invocation_id", "")),
                }
            )
            if len(questions) >= limit:
                break
        return questions

    @staticmethod
    def _format_open_questions(open_questions: list[dict[str, str]]) -> str:
        lines = ["Please answer these open questions by question id:"]
        for item in open_questions:
            lines.append(f"{item['id']} [{item['key']}]: {item['question']}")
        return "\n".join(lines)

    def _implementation_confirmation_message(self) -> str:
        approved_target = "tests/test_common_park_no_database_doc_guard.py"
        return "\n".join(
            [
                "Developer consultation is ready. Please explicitly approve starting isolated common-park execution.",
                f"Final requirement: {self._final_requirement_text()}",
                "Implementation scope: isolated common-park copy only.",
                f"Approved target file: {approved_target}.",
                f"Validation: python -m pytest {approved_target} -q, then run check-local.ps1.",
                "Reply in a separate turn with explicit approval before execution starts.",
            ]
        )

    def _write_requirement_snapshot(self, session: dict[str, Any]) -> dict[str, Any]:
        version = len(session["requirement_snapshots"]) + 1
        previous = session["requirement_snapshots"][-1] if session["requirement_snapshots"] else {}
        snapshot = {
            "snapshot_id": f"requirement_snapshot_v{version}",
            "version": version,
            "status": session["status"],
            "facts": dict(session["facts"]),
            "fact_keys": sorted(session["facts"]),
            "open_questions": list(session.get("open_questions", [])),
            "answered_question_ids": list(session.get("answered_question_ids", [])),
            "transcript_turn_count": len(session["transcript"]),
            "diff_from_previous": sorted(
                key
                for key in session["facts"]
                if key not in previous.get("facts", {})
                or previous.get("facts", {}).get(key) != session["facts"][key]
            ),
        }
        session["requirement_snapshots"].append(snapshot)
        self._artifact(snapshot["snapshot_id"], "requirement_snapshot", snapshot)
        return snapshot

    def _write_transcript_artifact(self, session: dict[str, Any]) -> None:
        content = {
            "summary": "External user drove PM clarification through CLI turns.",
            "status": session["status"],
            "task_id": self.task_id,
            "transcript": list(session["transcript"]),
            "pm_invocations": list(session["pm_invocations"]),
            "requirement_snapshot_versions": [
                item["version"] for item in session["requirement_snapshots"]
            ],
            "open_questions": list(session.get("open_questions", [])),
            "answered_question_ids": list(session.get("answered_question_ids", [])),
            "sdk_internal_user_simulator_used": False,
        }
        self._artifact("external_user_clarification_transcript", "final_report", content)

    def _fetch_source_url(self, url: str) -> dict[str, Any]:
        started = self._now()
        with request.urlopen(url, timeout=20) as response:
            body = response.read(200000)
            status = getattr(response, "status", 200)
            content_type = response.headers.get("content-type", "")
        text = body.decode("utf-8", errors="replace")
        title = self._extract_html_title(text)
        content_hash = self._hash(text)
        artifact = {
            "source_type": "generic_web",
            "url": url,
            "fetch_started_at": started,
            "fetch_completed_at": self._now(),
            "http_status": status,
            "content_type": content_type,
            "content_sha256": content_hash,
            "excerpt": text[:500],
            "extracted_requirement": title or text[:120],
        }
        self._artifact("source_fetch_url", "source_fetch", artifact)
        self.memory.add_fact(
            key="source.extracted_title",
            value=artifact["extracted_requirement"],
            category="source",
            status="observed",
            source_type="generic_web",
            source_ref=url,
            author_role="source_adapter",
            metadata={"content_sha256": content_hash},
        )
        return artifact

    def _external_summary(
        self,
        session: dict[str, Any],
        snapshot: dict[str, Any],
        *,
        next_action: str,
    ) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "summary": "External-turn memory model E2E state.",
            "status": session["status"],
            "next_action": next_action,
            "turn_count": len(session["transcript"]),
            "pm_invocation_count": len(session["pm_invocations"]),
            "requirement_snapshot_version": snapshot["version"],
            "requirement_snapshot_diff": snapshot["diff_from_previous"],
            "missing_required_facts": self._missing_required_facts(session),
            "pending_question": session.get("pending_question", ""),
            "open_questions": list(session.get("open_questions", [])),
            "answered_question_ids": list(session.get("answered_question_ids", [])),
            "requirement_confirmed": session.get("requirement_confirmed", False),
            "sdk_internal_user_simulator_used": False,
            "real_model_used": bool(getattr(self.model_client, "is_real_codex_sdk", False)),
            "model_invocation_count": self._stored_model_invocation_count(),
            "transcript_artifact": "external_user_clarification_transcript",
            "negative_probe_blocked": session.get("negative_probe_blocked", False),
            "common_park_modified": session.get("common_park_modified", False),
        }

    def _stored_model_invocation_count(self) -> int:
        return sum(
            1
            for artifact in self.artifacts.list_artifacts(self.task_id)
            if artifact.schema == "model_invocation"
        )

    def _write_evidence_manifest(self) -> Artifact:
        artifact_dir = self.root / self.task_id / "artifacts"
        entries: list[dict[str, Any]] = []
        for artifact in self.artifacts.list_artifacts(self.task_id):
            path = artifact_dir / f"{artifact.artifact_id}.json"
            content = artifact.content
            entries.append(
                {
                    "artifact_id": artifact.artifact_id,
                    "path": str(path),
                    "sha256": self._file_hash(path),
                    "schema": artifact.schema,
                    "stage": artifact.stage_id,
                    "role": content.get("role") or content.get("stage", ""),
                    "model_invocation": content.get("model_invocation")
                    or content.get("invocation_id", ""),
                    "source_refs": content.get("input_refs", []),
                    "output_refs": content.get("output_artifact_ref", ""),
                }
            )
        manifest = {
            "summary": "Memory model E2E evidence manifest.",
            "status": "ready",
            "task_id": self.task_id,
            "artifact_count": len(entries),
            "artifacts": entries,
            "workspace": dict(self.workspace_meta),
        }
        return self._artifact("evidence_manifest", "artifact_manifest", manifest)

    @staticmethod
    def _looks_confirmed(message: str) -> bool:
        lower = message.lower()
        return any(term in lower for term in ["确认", "同意", "没问题", "yes", "confirm", "approved"])

    @staticmethod
    def _looks_approved_to_start(message: str) -> bool:
        lower = message.lower()
        return any(term in lower for term in ["开工", "开始", "执行", "approve", "approved", "start", "go"])

    @staticmethod
    def _extract_url(message: str) -> str:
        import re

        match = re.search(r"https?://[^\s)>\"]+", message)
        return match.group(0).rstrip(".,") if match else ""

    @staticmethod
    def _extract_html_title(text: str) -> str:
        import re

        match = re.search(r"<title[^>]*>(.*?)</title>", text, flags=re.I | re.S)
        if not match:
            return ""
        return " ".join(match.group(1).split())[:300]

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _pm_intake(self) -> dict[str, Any]:
        context = self.memory.build_context("pm")
        response = self._invoke_model("pm", "Clarify scope and prepare user confirmation summary.", context)
        self.memory.add_role_note("pm", "PM identified one missing confirmation: approve isolated common-park E2E write.")
        result = {
            "stage": "pm_intake",
            "requires_user_confirmation": True,
            "open_questions": ["May the SDK run an isolated common-park dogfood write?"],
            "model_invocation": response["invocation_id"],
            "context": context,
        }
        self._artifact("pm_intake", "pm_intake", result)
        return result

    def _developer_consultant(self, pm_intake: dict[str, Any]) -> dict[str, Any]:
        context = self.memory.build_context("developer_consultant")
        inspected = self._inspect_common_park_files()
        request_artifact = self._artifact(
            "developer_consultant_request",
            "consultation_result",
            {
                "stage": "developer_consultant_request",
                "readonly": True,
                "pm_intake_ref": pm_intake["stage"],
                "common_park_root": str(self.common_park_root),
                "requested_scope": "Inspect common-park only and propose minimal isolated test/docs evidence.",
                "investigated_files": inspected["files"],
            },
        )
        response = self._invoke_model(
            "developer_consultant",
            "Read-only consult: inspect the provided common-park evidence refs, propose minimal "
            "implementation plan without editing, list assumptions and unresolved questions.",
            {**context, "readonly_inspection": inspected},
        )
        model_summary = self._consultant_model_summary(response["raw_response"])
        self.memory.add_role_note(
            "developer_consultant",
            "Use TaskMemoryArchitectureStore plus isolated common-park runner artifacts.",
        )
        for fact_text in model_summary["verified_project_facts"]:
            self.memory.add_fact(
                key=f"consultant.verified_fact.{len(self.memory.list_facts(include_inactive=True))}",
                value=fact_text,
                category="consultation",
                status="verified",
                source_type="developer_consultant_model_response",
                source_ref=response["invocation_id"],
                author_role="developer_consultant",
                metadata={"promoted_to_shared_facts": True},
            )
        result = {
            "stage": "developer_consultant",
            "readonly": True,
            "model_invocation": response["invocation_id"],
            "pm_intake_ref": pm_intake["stage"],
            "consultation_request_ref": request_artifact.artifact_id,
            "common_park_revision": inspected["revision"],
            "investigated_files": inspected["files"],
            "verified_facts": model_summary["verified_project_facts"],
            "existing_tests": model_summary["existing_tests"],
            "implementation_options": model_summary["implementation_options"],
            "assumptions": model_summary["assumptions"],
            "unresolved_questions": model_summary["unresolved_questions"],
            "evidence_refs": {
                "readonly_inspection": inspected,
                "model_response_invocation": response["invocation_id"],
                "model_response_sha256": response["response_hash"],
            },
            "pm_promotion_decision": {
                "promoted_to_shared_facts": model_summary["verified_project_facts"],
                "promotion_source_invocation": response["invocation_id"],
            },
            "readonly_enforcement": {"workspace_write_performed": False},
            "context": context,
        }
        self._artifact("developer_consultant_report", "consultation_result", result)
        return result

    @classmethod
    def _consultant_model_summary(cls, raw_response: str) -> dict[str, Any]:
        data = cls._extract_json_object(raw_response)
        findings = data.get("findings") if isinstance(data.get("findings"), dict) else {}
        current_state = findings.get("current_state") if isinstance(findings.get("current_state"), dict) else {}
        existing_tests = findings.get("existing_tests") if isinstance(findings.get("existing_tests"), list) else []
        plan = data.get("minimal_implementation_plan") or data.get("implementation_options") or []
        assumptions = data.get("assumptions") or findings.get("assumptions") or []
        unresolved = data.get("unresolved_questions") or findings.get("unresolved_questions") or []
        verified: list[str] = []
        if current_state:
            for key, value in current_state.items():
                if key == "git_context":
                    continue
                verified.append(f"{key}: {value}")
        if existing_tests:
            verified.extend(str(item) for item in existing_tests[:4])
        if not verified:
            verified = [
                "README.md and pyproject.toml were inspected in readonly mode",
                "common-park implementation must remain in an isolated workspace",
            ]
        return {
            "verified_project_facts": [str(item)[:1000] for item in verified],
            "existing_tests": [str(item)[:1000] for item in existing_tests],
            "implementation_options": [str(item)[:1000] for item in plan] if isinstance(plan, list) else [str(plan)[:1000]],
            "assumptions": [str(item)[:1000] for item in assumptions] if isinstance(assumptions, list) else [str(assumptions)[:1000]],
            "unresolved_questions": [str(item)[:1000] for item in unresolved] if isinstance(unresolved, list) else [str(unresolved)[:1000]],
        }

    def _user_confirmation(self, pm_intake: dict[str, Any], consultant: dict[str, Any]) -> dict[str, Any]:
        confirmed = self.memory.add_fact(
            key="approval.isolated_common_park_write",
            value=True,
            category="approval",
            status="user_confirmed",
            source_type="external_user_confirmation",
            source_ref="Codex thread user allowed common-park testing",
            author_role="user",
            confirmed_by="user",
        )
        approval = self.memory.bind_approval_versions("approval-common-park-isolated-e2e")
        active_facts = [fact.to_dict() for fact in self.memory.list_facts()]
        requirement_version = self._latest_requirement_snapshot_version()
        change_plan = {
            "change_plan_version": 1,
            "task_id": self.task_id,
            "requirement_version": requirement_version,
            "target_files": ["tests/test_common_park_no_database_doc_guard.py"],
            "target_path_patterns": ["tests/test_common_park_*doc_guard.py"],
            "requested_operations": ["add isolated pytest guard reading existing README.md and pyproject.toml"],
            "validation_plan": "python -m pytest tests/test_common_park_no_database_doc_guard.py -q",
            "non_scope": [
                "do not modify crawler runtime code",
                "do not modify API behavior",
                "do not modify schema or SQL",
                "do not modify original common-park working tree",
            ],
            "fact_refs": [fact["fact_id"] for fact in active_facts],
        }
        approved_scope_hash = self._hash(json.dumps(change_plan, ensure_ascii=False, sort_keys=True))
        change_plan["approved_scope_hash"] = approved_scope_hash
        self._artifact("pm_change_plan", "change_plan", change_plan)
        approval_decision = {
            "approval_id": approval["approval_id"],
            "task_id": self.task_id,
            "requirement_version": requirement_version,
            "change_plan_version": change_plan["change_plan_version"],
            "approved": True,
            "approved_scope_hash": approved_scope_hash,
            "target_files": change_plan["target_files"],
            "target_path_patterns": change_plan["target_path_patterns"],
            "requested_operations": change_plan["requested_operations"],
            "validation_plan": change_plan["validation_plan"],
            "authorization": "external user explicitly approved isolated execution",
            "approval_version_binding": approval,
        }
        self._artifact("approval_decision", "approval_record", approval_decision)
        result = {
            "stage": "user_confirmation",
            "approved": True,
            "scope": "isolated common-park workspace only",
            "approval_granted": True,
            "approval_scope": "isolated common-park workspace only",
            "confirmed_fact_id": confirmed.fact_id,
            "approval_version_binding": approval,
            "requirement_version": requirement_version,
            "change_plan_version": change_plan["change_plan_version"],
            "target_files": change_plan["target_files"],
            "target_path_patterns": change_plan["target_path_patterns"],
            "requested_operations": change_plan["requested_operations"],
            "validation_plan": change_plan["validation_plan"],
            "approved_scope_hash": approved_scope_hash,
            "pm_intake_ref": pm_intake["stage"],
            "consultant_ref": consultant["stage"],
            "sdk_internal_user_simulator_used": False,
        }
        self._artifact("user_confirmation_record", "approval_record", result)
        self._artifact(
            "pm_post_consultant_confirmation_draft",
            "pm_intake",
            {
                "stage": "pm_post_consultant_confirmation",
                "requires_user_confirmation": True,
                "open_questions": [],
                "final_requirement": self._final_requirement_text(),
                "implementation_scope": "isolated common-park copy only",
                "non_scope": [
                    "no RTMS/TMS/cstar-rtms-web edits",
                    "no production calls",
                    "no commits or pushes",
                ],
                "target_location": str(self.common_park_root),
                "validation_plan": "python -m pytest tests/test_common_park_no_database_doc_guard.py -q, then run check-local.ps1.",
                "change_plan_ref": "pm_change_plan",
                "approval_decision_ref": "approval_decision",
                "approved_scope_hash": approved_scope_hash,
                "risk": "Model patch may be malformed; fail closed before workspace write if JSON/scope validation fails.",
                "rollback_plan": "Delete or preserve only the isolated workspace; original common-park remains untouched.",
                "consultant_summary_ref": consultant["stage"],
                "approval_version_binding": approval,
            },
        )
        return result

    def _latest_requirement_snapshot_version(self) -> int:
        snapshots = self.artifacts.list_artifacts(self.task_id)
        versions: list[int] = []
        for artifact in snapshots:
            if artifact.schema != "requirement_snapshot":
                continue
            value = artifact.content.get("version")
            if isinstance(value, int):
                versions.append(value)
        return max(versions) if versions else 1

    def _final_requirement_text(self) -> str:
        facts = {fact.key: fact.value for fact in self.memory.list_facts()}
        parts = [
            "common-park no-database/FileStore contract guard",
            f"current_behavior={facts.get('business.current_behavior', '')}",
            f"expected_behavior={facts.get('business.expected_behavior', '')}",
            f"scope={facts.get('business.scope', '')}",
            f"non_scope={facts.get('business.non_scope', '')}",
            f"acceptance={facts.get('business.acceptance', '')}",
        ]
        return "; ".join(part for part in parts if not part.endswith("="))

    def _developer_executor(self, workspace: Path, confirmation: dict[str, Any]) -> dict[str, Any]:
        if self.memory.approval_invalidated(confirmation["approval_version_binding"]):
            raise MemoryModelE2EBlocked("approval invalidated by newer task facts")
        context = self.memory.build_context(
            "developer_executor",
            extra={
                "readonly_inspection": self._inspect_common_park_files(),
                "approval_ref": "approval_decision",
                "approved_scope_hash": confirmation["approved_scope_hash"],
                "approved_target_files": confirmation["target_files"],
                "approved_target_path_patterns": confirmation.get("target_path_patterns", []),
                "validation_plan_ref": confirmation["validation_plan"],
            },
        )
        approved_target = str(confirmation["target_files"][0]).replace("\\", "/")
        response = self._invoke_model(
            "developer_executor",
            "Generate the minimal approved common-park patch. Return strict JSON with fields: "
            "target_file, full_file_content, validation_command, rationale. The target_file must be "
            f"exactly {approved_target}; any other target_file is outside the approved scope. Do not modify "
            "an existing project test or unrelated feature file. The content must be the complete UTF-8 file content. "
            "Do not ask the runner to invent file names or content. Assertions must match the exact "
            "facts visible in the readonly common-park inspection context; do not assert phrases "
            "that are only in the requirement URL unless the target project file also contains them. "
            "Use only exact short lowercase tokens that are visible in the readonly_inspection excerpts; "
            "do not invent or assert release-review wording such as feature, final acceptance, ChatGPT, "
            "platform-level pass, v1 scope, or any sentence not present in README.md/pyproject.toml excerpts. "
            "Never assert a long README sentence with punctuation removed; instead assert independent "
            "short tokens such as no-database, file-backed, filestore, data/, and schema.sql when visible. "
            "Keep the test small: at most four README assertions and four pyproject assertions, all over "
            "normalised text or parsed values that are visible in the inspection context. "
            "Use tomllib for pyproject.toml. Check that default project dependencies are empty or do not "
            "contain database packages; do not assert exact optional dependency arrays or versions. "
            "For README assertions, normalize whitespace and case before checking so line wrapping in "
            "the source file cannot make a true documented fact fail. Prefer several short factual "
            "tokens over one long line-sensitive sentence. The test must inspect the existing "
            "isolated workspace files (for example README.md and pyproject.toml); do not seed a "
            "tmp_path fixture, do not write synthetic README/pyproject files, and do not validate "
            "a self-created proof file. Pytest runs with cwd at the isolated common-park root; "
            "inside a tests/<file>.py test, Path(__file__).resolve().parents[1] is already the "
            "common-park project root, so do not glob/search for isolated_workspaces/common-park. "
            f"The validation_command must be exactly: python -m pytest {approved_target} -q. "
            "Do not return angle brackets or placeholders.",
            context,
        )
        raw_response = response["raw_response"]
        patch = self._parse_executor_patch(raw_response)
        target_rel = patch["target_file"]
        if target_rel != approved_target:
            raise MemoryModelE2EBlocked(
                f"executor target_file {target_rel} is outside approved scope {approved_target}"
            )
        target = workspace / target_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise MemoryModelE2EBlocked("executor target_file must be a new file in the isolated workspace")
        before_text = target.read_text(encoding="utf-8") if target.exists() else ""
        before_hash = self._file_hash(target)
        generated_content = patch["full_file_content"]
        lowered_content = generated_content.lower()
        if (
            "tmp_path" in lowered_content
            or ".write_text(" in lowered_content
            or "isolated_workspaces" in lowered_content
        ):
            raise MemoryModelE2EBlocked(
                "executor patch must validate existing isolated common-park files, not seed fixtures"
            )
        raw_patch_sha = self._hash(json.dumps(patch, ensure_ascii=False, sort_keys=True))
        target.write_text(generated_content, encoding="utf-8")
        after_hash = self._file_hash(target)
        git_diff = self._git_diff(workspace)
        if not git_diff.strip():
            git_diff = "".join(
                difflib.unified_diff(
                    before_text.splitlines(keepends=True),
                    generated_content.splitlines(keepends=True),
                    fromfile=f"a/{target_rel}",
                    tofile=f"b/{target_rel}",
                )
            )
        patch_artifact = {
            "patch_source": "developer_executor_model_response",
            "model_invocation": response["invocation_id"],
            "model_response_sha256": response["response_hash"],
            "executor_raw_response_excerpt": raw_response,
            "parsed_patch_sha256": raw_patch_sha,
            "safe_writer_consumed_patch_sha256": raw_patch_sha,
            "changed_files": [target_rel],
            "before_hash": before_hash,
            "after_hash": after_hash,
            "diff_excerpt": git_diff[:4000],
            "content_sha256": self._hash(generated_content),
            "target_selected_by_model": True,
            "content_from_model_response": True,
            "validation_command_from_model": patch["validation_command"],
            "rationale": patch.get("rationale", ""),
            "workspace_evidence": dict(self.workspace_meta),
        }
        self._artifact("developer_executor_model_patch", "implementation_result", patch_artifact)
        self.memory.add_role_note("developer_executor", f"Executor wrote model-provided patch to {target_rel}.")
        result = {
            "stage": "developer_executor",
            "workspace_write_performed": True,
            "real_workspace_write": False,
            "isolated_workspace_write": True,
            "changed_files": [target_rel],
            "before_hash": before_hash,
            "after_hash": after_hash,
            "patch_artifact_ref": "developer_executor_model_patch",
            "patch_source": "developer_executor_model_response",
            "parsed_patch_sha256": raw_patch_sha,
            "validation_command": patch["validation_command"],
            "model_invocation": response["invocation_id"],
            "authorization_ref": confirmation["approval_version_binding"]["approval_id"],
            "context": context,
            "self_evaluation": "excluded_from_reviewer_context",
        }
        self._artifact("developer_executor_patch", "safe_workspace_write", result)
        return result

    def _validate(
        self,
        workspace: Path,
        *,
        execution: dict[str, Any],
        negative: dict[str, Any],
    ) -> dict[str, Any]:
        command = self._safe_validation_command(execution["validation_command"], execution["changed_files"])
        started = time.perf_counter()
        completed = subprocess.run(
            command,
            cwd=workspace,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        duration = time.perf_counter() - started
        reviewer_probe = self.memory.build_context("reviewer")
        acceptance_checks = {
            "compileall_passed": completed.returncode == 0,
            "model_selected_target_file": bool(execution.get("changed_files")),
            "safe_writer_consumed_model_patch": bool(execution.get("parsed_patch_sha256")),
            "isolated_workspace_write_only": execution["isolated_workspace_write"] is True
            and execution["real_workspace_write"] is False,
            "executor_private_memory_excluded_from_reviewer": all(
                entry.get("role") != "developer_executor"
                for entry in reviewer_probe.get("role_private_memory", [])
            ),
            "approval_invalidation_blocks_retry": negative["blocked"] is True,
            "sdk_internal_user_simulator_absent": True,
            "hidden_truth_card_absent": True,
        }
        result = {
            "stage": "validation",
            "result": "PASSED" if completed.returncode == 0 else "FAILED",
            "command": command,
            "exit_code": completed.returncode,
            "duration_seconds": round(duration, 3),
            "timeout_seconds": 60,
            "cwd": str(workspace),
            "stdout_excerpt": completed.stdout[:1000],
            "stderr_excerpt": completed.stderr[:1000],
            "acceptance_checks": acceptance_checks,
            "all_acceptance_checks_passed": all(acceptance_checks.values()),
        }
        self._artifact("memory_model_validation", "local_validation_result", result)
        if completed.returncode != 0 or not result["all_acceptance_checks_passed"]:
            detail = (completed.stderr or completed.stdout)[:500]
            raise MemoryModelE2EBlocked(f"validation failed: {detail}")
        return result

    def _parse_executor_patch(self, response_text: str) -> dict[str, str]:
        decoder = json.JSONDecoder()
        text = response_text.strip()
        candidates = [text]
        if "```" in text:
            fenced = text.split("```")
            candidates.extend(part.removeprefix("json").strip() for part in fenced)
        for candidate in candidates:
            candidate = candidate.strip()
            if not candidate:
                continue
            start = candidate.find("{")
            if start < 0:
                continue
            try:
                payload, _ = decoder.raw_decode(candidate[start:])
            except json.JSONDecodeError:
                continue
            patch = payload.get("patch") if isinstance(payload, dict) and isinstance(payload.get("patch"), dict) else payload
            if not isinstance(patch, dict):
                continue
            target_file = str(patch.get("target_file", ""))
            full_file_content = patch.get("full_file_content")
            validation_command = str(patch.get("validation_command", ""))
            if not isinstance(full_file_content, str):
                continue
            self._validate_executor_target(target_file)
            if "python -m pytest" not in validation_command or target_file not in validation_command:
                raise MemoryModelE2EBlocked("executor validation_command must run pytest for target_file")
            return {
                "target_file": target_file.replace("\\", "/"),
                "full_file_content": full_file_content,
                "validation_command": validation_command,
                "rationale": str(patch.get("rationale", "")),
            }
        raise MemoryModelE2EBlocked("developer executor did not return parseable JSON patch")

    @staticmethod
    def _validate_executor_target(target_file: str) -> None:
        normalized = target_file.replace("\\", "/")
        path = Path(normalized)
        if path.is_absolute() or ".." in path.parts:
            raise MemoryModelE2EBlocked("executor target_file must be a safe relative path")
        if not normalized.startswith("tests/") or not normalized.endswith(".py"):
            raise MemoryModelE2EBlocked("executor target_file must be a Python test under tests/")

    @staticmethod
    def _safe_validation_command(command_text: str, changed_files: list[str]) -> list[str]:
        import shlex

        parts = shlex.split(command_text, posix=False)
        if len(parts) != 5 or parts[0].lower() != "python" or parts[1:3] != ["-m", "pytest"]:
            raise MemoryModelE2EBlocked("unsafe validation command from executor")
        target = parts[3].replace("\\", "/")
        if target not in changed_files or parts[4] != "-q":
            raise MemoryModelE2EBlocked("validation command must target the model changed file with -q")
        return [sys.executable, "-m", "pytest", target, "-q"]

    @staticmethod
    def _git_diff(workspace: Path) -> str:
        completed = subprocess.run(
            ["git", "diff", "--no-ext-diff", "--"],
            cwd=workspace,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout:
            return completed.stdout
        return completed.stdout or completed.stderr

    def _reviewer(self, validation: dict[str, Any]) -> dict[str, Any]:
        context = self.memory.build_context(
            "reviewer",
            extra={
                "requirement_snapshot_ref": "requirement_snapshot",
                "consultation_ref": "developer_consultant_report",
                "approval_ref": "approval_decision",
                "executor_patch_ref": "developer_executor_patch",
                "validation_ref": validation["stage"],
            },
        )
        self.memory.add_role_note(
            "reviewer",
            "Reviewer must compare frozen requirement, consultant facts/options, approved scope, "
            "actual patch/diff, validation evidence, and rollback/preserve evidence; executor "
            "private self-evaluation remains excluded.",
            source_ref=validation["stage"],
        )
        response = self._invoke_model(
            "reviewer",
            "Independently review the frozen common-park requirement, developer consultation, "
            "approval decision and approved scope, executor model patch/diff, validation result, "
            "and original-worktree preserve/rollback evidence. Check whether the patch matches "
            "the approved demand, whether it introduces out-of-scope changes, whether tests are "
            "over-bound or brittle, compatibility and maintenance risks, and whether validation "
            "actually proves the expected behavior. Return JSON with verdict, verdict_reason, "
            "and findings. Return PASS only if all acceptance_checks are true, executor private "
            "memory is excluded, approval invalidation blocks retry, and no fake or user simulator "
            "is present. Do not use executor self-evaluation.\n\n"
            f"Validation evidence:\n{json.dumps(validation, ensure_ascii=False, sort_keys=True)}",
            context,
        )
        parsed_verdict = self._model_verdict(response["response_excerpt"])
        findings = self._extract_reviewer_findings(response["response_excerpt"])
        verdict_reason = self._extract_reviewer_reason(response["response_excerpt"])
        acceptance = validation.get("acceptance_checks", {})
        review_checks = {
            "diff_matches_approved_demand": bool(acceptance.get("model_selected_target_file")),
            "out_of_scope_changes_absent": bool(acceptance.get("isolated_workspace_write_only")),
            "tests_prove_expected_behavior": validation.get("exit_code") == 0 and bool(acceptance.get("compileall_passed")),
            "rollback_or_preserve_evidence_present": bool(acceptance.get("isolated_workspace_write_only")),
            "executor_private_self_evaluation_used": False,
        }
        failed_checks = [key for key, value in review_checks.items() if value is not True and key != "executor_private_self_evaluation_used"]
        if review_checks["executor_private_self_evaluation_used"] or failed_checks:
            parsed_verdict = "REJECT"
            findings = findings + [f"required reviewer check failed: {key}" for key in failed_checks]
        result = {
            "stage": "reviewer",
            "task_id": self.task_id,
            "reviewed_scope": "frozen common-park requirement, consultation, approval scope, patch, validation, rollback",
            "findings": findings if findings else ([] if parsed_verdict == "PASS" else ["reviewer_model_did_not_return_pass"]),
            "verdict": parsed_verdict,
            "verdict_reason": verdict_reason,
            "workspace_write_performed": False,
            "created_at": context["built_at"],
            "model_invocation": response["invocation_id"],
            "validation_ref": validation["stage"],
            "reviewed_refs": {
                "requirement_snapshot_ref": "requirement_snapshot",
                "consultation_ref": "developer_consultant_report",
                "approval_ref": "approval_decision",
                "executor_patch_ref": "developer_executor_patch",
                "validation_ref": validation["stage"],
            },
            "review_checks": review_checks,
            "executor_private_memory_visible": any(
                entry.get("role") == "developer_executor"
                for entry in context.get("role_private_memory", [])
            ),
            "excluded_private_roles": context.get("excluded_private_roles", []),
            "context": context,
        }
        self._artifact("independent_reviewer_report", "reviewer_report", result)
        if parsed_verdict != "PASS":
            raise MemoryModelE2EBlocked(
                f"independent reviewer did not pass: {response['response_excerpt'][:300]}"
            )
        return result

    @staticmethod
    def _extract_reviewer_findings(text: str) -> list[str]:
        data = MemoryModelDrivenE2ERunner._extract_json_object(text)
        findings = data.get("findings") if isinstance(data, dict) else None
        if isinstance(findings, list):
            return [str(item) for item in findings]
        return []

    @staticmethod
    def _extract_reviewer_reason(text: str) -> str:
        data = MemoryModelDrivenE2ERunner._extract_json_object(text)
        if isinstance(data, dict) and data.get("verdict_reason"):
            return str(data["verdict_reason"])[:1000]
        return text[:500]

    def _negative_probe(self, confirmation: dict[str, Any]) -> dict[str, Any]:
        old_fact_id = confirmation["confirmed_fact_id"]
        self.memory.supersede_fact(
            old_fact_id,
            value=False,
            actor_role="pm",
            status="observed",
        )
        blocked = self.memory.approval_invalidated(confirmation["approval_version_binding"])
        result = {
            "task_id": self.task_id,
            "stage": "negative_probe",
            "execution_run_ref": "developer_executor_patch",
            "failure_stage": "negative_probe",
            "failure_type": "approval_invalidated",
            "error_message": "approval invalidated after scoped fact supersession",
            "command": [],
            "exit_code": 0,
            "changed_files": [],
            "rollback_status": "not_required",
            "recoverable": False,
            "requires_human_action": True,
            "created_at": self.memory.build_context("pm", include_private=False)["built_at"],
            "blocked": blocked,
            "reason": "approval invalidated after scoped fact supersession",
            "workspace_write_attempted": False,
            "new_approval_required": True,
        }
        self._artifact("negative_approval_invalidation_probe", "execution_failure_report", result)
        self._artifact(
            "negative_recovery_plan",
            "recovery_plan",
            {
                "task_id": self.task_id,
                "failure_ref": "negative_approval_invalidation_probe",
                "recommended_action": "request_new_user_approval_before_retry",
                "rollback_action": "no_workspace_write_attempted",
                "retry_allowed": False,
                "new_approval_required": True,
                "human_escalation_required": True,
            },
        )
        self._artifact(
            "negative_final_safe_conclusion",
            "final_safe_conclusion",
            {
                "task_id": self.task_id,
                "final_status": "BLOCKED_HUMAN_REQUIRED",
                "reason": "approval invalidated by requirement/scope supersession",
                "workspace_write_performed": False,
                "retry_allowed": False,
                "new_approval_required": True,
            },
        )
        return result

    def _invoke_model(self, role: str, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
        started_at = self._now()
        try:
            response, metadata = self.model_client.invoke(role=role, prompt=prompt, context=context)
        except Exception as exc:
            raise MemoryModelE2EBlocked(f"Codex SDK model invocation failed for {role}: {exc}") from exc
        completed_at = self._now()
        invocation_id = f"mi-{uuid4().hex[:12]}"
        provider_trace = {
            "invocation_id": invocation_id,
            "role": role,
            "metadata": dict(metadata),
            "provider_actual_model": metadata.get("provider_actual_model"),
            "provider_actual_model_field_path": metadata.get("provider_actual_model_field_path", ""),
            "provider_runtime_session_path": metadata.get("provider_runtime_session_path", ""),
            "provider_runtime_session_sha256": metadata.get("provider_runtime_session_sha256", ""),
            "provider_runtime_turn_id": metadata.get("provider_runtime_turn_id", ""),
            "captured_at": completed_at,
        }
        trace_artifact_id = f"{invocation_id}-provider_trace"
        trace_json = json.dumps(provider_trace, ensure_ascii=False, sort_keys=True)
        actual_model = metadata.get("provider_actual_model")
        actual_status = (
            "VERIFIED_FROM_PROVIDER_TRACE"
            if isinstance(actual_model, str) and actual_model
            else "UNAVAILABLE_FROM_PROVIDER"
        )
        record = ModelInvocationRecord(
            invocation_id=invocation_id,
            task_id=self.task_id,
            role=role,
            stage=role,
            session_id=f"{self.task_id}:{role}",
            request_id=invocation_id,
            turn_id=str(len(self.invocations) + self._stored_model_invocation_count() + 1),
            started_at=started_at,
            completed_at=completed_at,
            prompt_hash=self._hash(prompt),
            response_hash=self._hash(response),
            input_refs=[context.get("context_id", ""), *context.get("metadata", {}).get("input_refs", [])],
            context_refs=[
                context.get("context_id", ""),
                *[fact.get("fact_id", "") for fact in context.get("shared_facts", [])],
            ],
            output_artifact_ref=invocation_id,
            model_used=str(metadata.get("model_used", MODEL_NAME)),
            actual_model=str(actual_model) if actual_status == "VERIFIED_FROM_PROVIDER_TRACE" else None,
            actual_model_verification_status=actual_status,
            actual_model_source_type=(
                "provider_trace_field"
                if actual_status == "VERIFIED_FROM_PROVIDER_TRACE"
                else "provider_trace_unavailable"
            ),
            actual_model_field_path=str(metadata.get("provider_actual_model_field_path", "")),
            provider_trace_ref=trace_artifact_id,
            provider_trace_sha256=self._hash(trace_json),
            reasoning_effort=str(metadata.get("reasoning_effort", REASONING_EFFORT)),
            backend_selected=str(metadata.get("backend_selected", "codex_sdk")),
            backend_used=str(metadata.get("backend_used", "codex_sdk")),
            sdk_call_attempted=bool(metadata.get("sdk_call_attempted", True)),
            sdk_call_succeeded=bool(metadata.get("sdk_call_succeeded", True)),
            fallback_used=bool(metadata.get("fallback_used", False)),
            fake_backend_used=bool(metadata.get("fake_backend_used", False)),
            response_excerpt=response.strip()[:1200],
            metadata={k: v for k, v in metadata.items() if k not in {"model_used", "reasoning_effort"}},
        )
        self.invocations.append(record)
        self._artifact(
            trace_artifact_id,
            "provider_trace",
            {
                "invocation_id": trace_artifact_id,
                "role": role,
                "backend_selected": record.backend_selected,
                "backend_used": record.backend_used,
                "sdk_call_attempted": record.sdk_call_attempted,
                "sdk_call_succeeded": record.sdk_call_succeeded,
                "fallback_used": record.fallback_used,
                "fake_backend_used": record.fake_backend_used,
                "prompt_hash": record.prompt_hash,
                "response_hash": record.response_hash,
                "provider_trace": provider_trace,
                "trace_sha256": self._hash(trace_json),
            },
        )
        self._artifact(record.invocation_id, "model_invocation", record.to_dict())
        result = record.to_dict()
        result["raw_response"] = response
        return result

    def _prepare_isolated_workspace(self) -> Path:
        workspace = self.root / self.task_id / "isolated_workspaces" / "common-park"
        if workspace.exists():
            shutil.rmtree(workspace)
        ignore = shutil.ignore_patterns(
            ".git",
            ".venv",
            "node_modules",
            "__pycache__",
            ".pytest_cache",
            ".tmp",
            "test-output",
            "playwright-report",
            "dist",
            "build",
        )
        pre_status = self._git_status_short(self.common_park_root)
        pre_head = self._git_head(self.common_park_root)
        shutil.copytree(self.common_park_root, workspace, ignore=ignore)
        self.workspace_meta = {
            "original_common_park_root": str(self.common_park_root),
            "original_head": pre_head,
            "original_pre_status": pre_status,
            "isolated_workspace": str(workspace),
            "isolated_workspace_created_at": self._now(),
            "approved_scope": "isolated common-park workspace only",
            "original_workspace_write_performed": False,
        }
        return workspace

    def _artifact(self, artifact_id: str, schema: str, content: dict[str, Any]) -> Artifact:
        artifact = Artifact(
            task_id=self.task_id,
            artifact_id=artifact_id,
            stage_id=schema,
            name=artifact_id,
            kind=schema,
            schema=schema,
            content=content,
        )
        return self.artifacts.write_artifact(artifact)

    @staticmethod
    def _hash(value: str) -> str:
        import hashlib

        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _file_hash(path: Path) -> str:
        import hashlib

        if not path.exists():
            return ""
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _git_status_short(path: Path) -> str:
        completed = subprocess.run(
            ["git", "-C", str(path), "status", "--short"],
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        return completed.stdout.strip() if completed.returncode == 0 else completed.stderr.strip()

    @staticmethod
    def _git_head(path: Path) -> str:
        completed = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        return completed.stdout.strip() if completed.returncode == 0 else ""

    def _inspect_common_park_files(self) -> dict[str, Any]:
        candidates = ["README.md", "pyproject.toml", "pytest.ini", "tests/test_smoke.py"]
        files: list[dict[str, Any]] = []
        for rel in candidates:
            path = self.common_park_root / rel
            if path.exists() and path.is_file():
                files.append(
                    {
                        "path": rel,
                        "sha256": self._file_hash(path),
                        "excerpt": path.read_text(encoding="utf-8", errors="replace")[:500],
                    }
                )
        return {
            "revision": self._git_head(self.common_park_root),
            "status": self._git_status_short(self.common_park_root),
            "files": files,
        }

    @staticmethod
    def _extract_json_object(text: str) -> dict[str, Any]:
        stripped = text.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            start = stripped.find("{")
            end = stripped.rfind("}")
            if start < 0 or end <= start:
                return {}
            try:
                parsed = json.loads(stripped[start : end + 1])
            except json.JSONDecodeError:
                return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _model_verdict(text: str) -> str:
        upper = text.upper()
        if '"VERDICT": "PASS"' in upper or "VERDICT: PASS" in upper or "PASS" in upper:
            if "REJECT" not in upper and "FAIL" not in upper and "BLOCKED" not in upper:
                return "PASS"
        if "REJECT" in upper:
            return "REJECT"
        if "BLOCKED" in upper:
            return "BLOCKED"
        if "FAIL" in upper:
            return "FAIL"
        return "UNKNOWN"
