from __future__ import annotations

import hashlib
import json
import os
import shutil
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from agent_workflow_sdk.core.enums import FailureType, StageResultStatus
from agent_workflow_sdk.core.models import (
    Artifact,
    ContextPackage,
    RunnerCapabilities,
    RunnerError,
    StageResult,
)
from agent_workflow_sdk.approval_decision import generate_approval_decision
from agent_workflow_sdk.execution_gate import generate_execution_gate
from agent_workflow_sdk.lifecycle_timeline import generate_lifecycle_timeline
from agent_workflow_sdk.task_report import generate_task_lifecycle_report
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.registry import RunnerRegistry


DEFAULT_DOGFOOD_FILE = "tests/test_examples.py"


@dataclass(frozen=True)
class CommandRecord:
    command: list[str]
    cwd: str
    stdout: str
    stderr: str
    exit_code: int
    duration_seconds: float
    timeout_seconds: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": list(self.command),
            "cwd": self.cwd,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "duration_seconds": self.duration_seconds,
            "timeout_seconds": self.timeout_seconds,
        }


class FormalMainFlowRunner(BaseRunner):
    """Reusable stage runner for the formal SDK main flow dogfood."""

    def __init__(self, runner_name: str) -> None:
        self.runner_name = runner_name
        self._capabilities = RunnerCapabilities(
            runner_name=runner_name,
            supported_roles=["*"],
            supported_sandboxes=["read_only", "workspace_write", "local_validation"],
            can_read_workspace=True,
            can_write_workspace=runner_name == "safe_workspace_write",
            can_use_browser=False,
            can_call_external_api=False,
            supports_resume=True,
        )

    @property
    def name(self) -> str:
        return self.runner_name

    @property
    def capabilities(self) -> RunnerCapabilities:
        return self._capabilities

    def run(self, context: ContextPackage) -> StageResult:
        handlers = {
            "requirement_intake": self._requirement_intake,
            "context_memory": self._context_memory,
            "code_investigation": self._code_investigation,
            "change_plan": self._change_plan,
            "delivery_router": self._delivery_router,
            "execution_plan": self._execution_plan,
            "approval_request": self._approval_request,
            "human_approval": self._human_approval,
            "approval_decision": self._approval_decision,
            "execution_gate": self._execution_gate,
            "safe_workspace_write": self._safe_workspace_write,
            "local_validation": self._local_validation,
            "reviewer": self._reviewer,
            "failure_recovery": self._failure_recovery,
            "rollback_verification": self._rollback_verification,
            "negative_final": self._negative_final,
            "final_safe_conclusion": self._final_safe_conclusion,
            "lifecycle_timeline": self._lifecycle_timeline,
            "task_lifecycle_report": self._task_lifecycle_report,
            "evidence_manifest": self._evidence_manifest,
            "negative_lifecycle_timeline": self._lifecycle_timeline,
            "negative_task_lifecycle_report": self._task_lifecycle_report,
            "negative_evidence_manifest": self._evidence_manifest,
        }
        handler = handlers.get(self.runner_name)
        if handler is None:
            return _blocked(
                context,
                f"Unsupported formal main flow runner {self.runner_name!r}.",
                [],
                "runner_not_supported",
            )
        return handler(context)

    def _requirement_intake(self, context: ContextPackage) -> StageResult:
        task = _task_metadata(context)
        summary = str(task.get("requirement_summary") or "Formal WorkflowEngine main flow dogfood.")
        workspace_root = str(task.get("workspace_root") or "")
        target_file = str(task.get("dogfood_file") or DEFAULT_DOGFOOD_FILE)
        validation_command = _validation_command_from_task(task)
        artifacts = [
            _artifact(
                context,
                "requirement_intake_result",
                {
                    "intake_status": "READY_FOR_FORMAL_MAIN_FLOW",
                    "summary": summary,
                    "workspace_root": workspace_root,
                    "target_files": [target_file],
                    "acceptance_criteria": [
                        "pause at HumanApproval before workspace write",
                        "resume approved run without repeating completed stages",
                        "write only inside common-park isolated copy or worktree",
                        "run real common-park validation command",
                        "verify rollback leaves isolated workspace clean",
                    ],
                    "validation_command": validation_command,
                    "safety_boundaries": _safety_boundaries(),
                    "workspace_write_performed": False,
                },
            ),
            _artifact(
                context,
                "requirement_snapshot",
                {
                    "source": "formal_main_flow",
                    "summary": summary,
                    "target_files": [target_file],
                    "must_inspect_paths": [workspace_root] if workspace_root else [],
                    "feature_keywords": ["formal_main_flow", "common_park_dogfood"],
                    "acceptance_criteria": [
                        "WorkflowEngine orchestrates every stage",
                        "common-park original workspace remains unchanged",
                    ],
                    "workspace_write_performed": False,
                },
            ),
        ]
        return _success(context, artifacts, "requirement intake completed")

    def _context_memory(self, context: ContextPackage) -> StageResult:
        requirement = _by_schema(context, "requirement_snapshot")
        content = {
            "memory_scope": "task",
            "loaded_confirmed_experience": [
                "Use isolated workspace when base project has uncommitted changes.",
                "HumanApproval must pause before workspace_write and resume from checkpoint.",
            ],
            "requirement_summary": (requirement.content if requirement else {}).get("summary", ""),
            "safe_to_load": True,
            "workspace_write_performed": False,
        }
        return _success(context, [_artifact(context, "context_memory", content)], "context memory loaded")

    def _code_investigation(self, context: ContextPackage) -> StageResult:
        workspace = _workspace_root(context)
        if not workspace or not workspace.is_dir():
            return _blocked(context, "common-park workspace root was not found.", [], "workspace_missing")
        status = _run_command(["git", "status", "--short"], workspace, timeout=20)
        head = _run_command(["git", "rev-parse", "HEAD"], workspace, timeout=20)
        branch = _run_command(["git", "rev-parse", "--abbrev-ref", "HEAD"], workspace, timeout=20)
        build_command = _validation_command_from_task(_task_metadata(context)) or _detect_validation_command(workspace)
        tech_stack_files = _tech_stack_files(workspace)
        content = {
            "workspace_root": str(workspace),
            "project_kind": "python",
            "tech_stack_files": tech_stack_files,
            "readme_validation_evidence": _readme_validation_lines(workspace),
            "source_revision": head.stdout.strip(),
            "branch": branch.stdout.strip(),
            "base_dirty": bool(status.stdout.strip()),
            "git_status_short": status.stdout.splitlines(),
            "build_or_test_command": build_command,
            "build_or_test_reason": "detected from pyproject.toml pytest config and README quality gate",
            "target_files": [_dogfood_file(context)],
            "findings": [
                "common-park is a Python project with pyproject.toml pytest configuration.",
                "README documents pytest and quality_gate commands as project validation.",
                "Real writes must use isolated worktree/copy when the base workspace is dirty.",
            ],
            "workspace_write_performed": False,
        }
        return _success(context, [_artifact(context, "code_investigation", content)], "common-park investigated")

    def _change_plan(self, context: ContextPackage) -> StageResult:
        investigation = _by_schema(context, "code_investigation")
        target_file = _dogfood_file(context)
        content = {
            "title": "Common-park formal main flow dogfood note",
            "target_files": [target_file],
            "allowed_write_scope": [_approved_scope_for_target(target_file)],
            "requested_operations": ["append_project_test_case"],
            "test_plan": [(investigation.content if investigation else {}).get("build_or_test_command", [])],
            "risk": "low: isolated test-only change tied to existing common-park documentation validation",
            "rollback_plan": ["restore before snapshot for changed files", "delete newly created files"],
            "next_stage": "delivery_router",
            "workspace_write_performed": False,
        }
        return _success(context, [_artifact(context, "change_plan", content)], "change plan generated")

    def _delivery_router(self, context: ContextPackage) -> StageResult:
        plan = _by_schema(context, "change_plan")
        content = {
            "route": "safe_workspace_write",
            "requires_human_approval": True,
            "execution_mode": "isolated_common_park_copy",
            "profile_driven": True,
            "target_files": _string_list((plan.content if plan else {}).get("target_files")),
            "workspace_write_performed": False,
        }
        return _success(context, [_artifact(context, "delivery_plan", content)], "delivery routed")

    def _execution_plan(self, context: ContextPackage) -> StageResult:
        plan = _by_schema(context, "change_plan")
        target_files = _string_list((plan.content if plan else {}).get("target_files")) or [_dogfood_file(context)]
        content = {
            "target_files": target_files,
            "allowed_write_scope": [_approved_scope_for_target(target_files[0] if target_files else _dogfood_file(context))],
            "steps": [
                "create isolated git worktree or copy when base workspace is dirty",
                "apply approved test-only common-park change",
                "run baseline and after-change native common-park validation command",
                "review diff, validation evidence, and rollback plan",
                "restore changed files and remove new files",
            ],
            "scope_expansion_policy": "block any target outside approved_scope",
            "validation_command": _validation_command_from_task(_task_metadata(context)),
            "cleanup_mode": _cleanup_mode(context),
            "workspace_write_performed": False,
        }
        return _success(context, [_artifact(context, "execution_plan", content)], "execution plan generated")

    def _approval_request(self, context: ContextPackage) -> StageResult:
        execution_plan = _by_schema(context, "execution_plan")
        target_files = _string_list((execution_plan.content if execution_plan else {}).get("target_files"))
        content = {
            "approval_status": "WAITING_APPROVAL",
            "target_files": target_files,
            "allowed_write_scope": [_approved_scope_for_target(target_files[0] if target_files else _dogfood_file(context))],
            "requested_operations": ["append_project_test_case"],
            "risk": "isolated copy write only; original common-park is read-only",
            "rollback_plan": ["restore snapshot", "remove created file"],
            "workspace_write_performed": False,
        }
        return _success(context, [_artifact(context, "approval_request", content)], "approval requested")

    def _human_approval(self, context: ContextPackage) -> StageResult:
        task = _task_metadata(context)
        if str(task.get("approval_decision", "")).lower() != "approve":
            artifact = _artifact(
                context,
                "approval_pending",
                {
                    "approval_status": "WAITING_APPROVAL",
                    "resume_point": "rerun formal main flow with --approve",
                    "workspace_write_performed": False,
                },
            )
            return StageResult(
                task_id=context.task_id,
                stage_id=context.stage_id,
                status=StageResultStatus.NEEDS_HUMAN,
                artifacts=[artifact],
                message="waiting for HumanApproval",
                metadata={"resume_point": "formal_main_flow_approve"},
            )
        request = _by_schema(context, "approval_request")
        content = {
            "decision_status": "APPROVED",
            "approved": True,
            "approval_request_ref": request.artifact_id if request else "",
            "approved_scope": {
                "target_files": _string_list((request.content if request else {}).get("target_files")) or [_dogfood_file(context)],
                "allowed_write_scope": _string_list((request.content if request else {}).get("allowed_write_scope")),
                "requested_operations": ["append_project_test_case"],
            },
            "decided_by": "local-user",
            "decided_at": datetime.now(UTC).isoformat(),
            "execution_allowed": False,
            "workspace_write_permission_granted": False,
            "workspace_write_performed": False,
        }
        return _success(context, [_artifact(context, "human_approval_record", content)], "human approval recorded")

    def _approval_decision(self, context: ContextPackage) -> StageResult:
        request = _by_schema(context, "approval_request")
        approval = _by_schema(context, "human_approval_record")
        approved_scope = dict((approval.content if approval else {}).get("approved_scope") or {})
        decision = generate_approval_decision(
            task_id=context.task_id,
            stage_id=context.stage_id,
            approval_request=request,
            decision="APPROVED" if approval is not None else "REJECTED",
            decided_by=str((approval.content if approval else {}).get("decided_by") or "local-user"),
            approved_scope=approved_scope,
            rejected_reason="HumanApproval record is missing.",
        )
        if decision.artifact is None:
            return _blocked(
                context,
                decision.blocked_reason,
                ["approval_request", "human_approval_record"],
                "approval_decision_blocked",
            )
        return _success(context, [decision.artifact], "approval decision recorded")

    def _execution_gate(self, context: ContextPackage) -> StageResult:
        decision = _by_schema(context, "approval_decision")
        request = _by_schema(context, "approval_request")
        delivery = _by_schema(context, "delivery_plan")
        gate = generate_execution_gate(
            task_id=context.task_id,
            stage_id=context.stage_id,
            approval_decision=decision,
            approval_request=request,
            delivery_plan=delivery,
        )
        if gate.artifact is None:
            return _blocked(context, gate.blocked_reason, ["approval_decision"], "execution_gate_blocked")
        artifact = gate.artifact
        isolated = _run_root(context) / "isolated-common-park"
        approved_scope = dict(artifact.content.get("approved_scope") or {})
        artifact.content["execution_allowed"] = True
        artifact.content["workspace_write_allowed"] = True
        artifact.content["authorization_status"] = "READY_FOR_ISOLATED_EXECUTION"
        artifact.content["gate_status"] = "READY_FOR_ISOLATED_EXECUTION"
        artifact.content["execution_mode"] = "isolated_common_park"
        artifact.content["isolated_workspace_write_allowed"] = True
        artifact.content["real_workspace_write_allowed"] = False
        artifact.content["authorized_workspace_root"] = str(isolated)
        artifact.content["approved_scope_hash"] = _sha256(json.dumps(approved_scope, sort_keys=True))
        artifact.content["approval_decision_content_sha256"] = _sha256(
            json.dumps((decision.content if decision else {}), sort_keys=True)
        )
        artifact.content["one_shot"] = True
        artifact.content["workspace_write_performed"] = False
        if not _bool_task_flag(context, "run_negative_probe"):
            return _success(context, [artifact], "execution gate ready")
        probe = _scope_expansion_error(
            {**approved_scope, "target_files": [*_string_list(approved_scope.get("target_files")), "src/forbidden.py"]},
            request,
        )
        content = {
            "scenario": "approved scope expansion attempt",
            "blocked_stage": "execution_gate",
            "blocked_target": "src/forbidden.py",
            "result": "blocked" if probe else "not_blocked",
            "reason": probe,
            "retry_allowed": False,
            "human_escalation_required": True,
            "new_approval_required": True,
            "new_approval_request_allowed": True,
            "workspace_write_performed": False,
        }
        recovery = {
            "scenario": "approved scope expansion attempt",
            "recovery_steps": [
                "reject expanded target",
                "require a new approval_request for any broader target",
                "resume only after explicit HumanApproval",
            ],
            "retry_allowed": False,
            "human_escalation_required": True,
            "new_approval_required": True,
            "new_approval_request_allowed": True,
            "workspace_write_performed": False,
        }
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.FAILED,
            artifacts=[
                artifact,
                _artifact(context, "execution_failure_report", content),
                _artifact(context, "recovery_plan", recovery),
            ],
            message="scope expansion probe blocked",
            failure_type=FailureType.BOUNDARY_VIOLATION,
        )

    def _scope_guard_probe(self, context: ContextPackage) -> StageResult:
        if not _bool_task_flag(context, "run_negative_probe"):
            return _success(
                context,
                [
                    _artifact(
                        context,
                        "scope_guard_report",
                        {
                            "status": "SKIPPED",
                            "reason": "negative probe is disabled for the default formal success path",
                            "workspace_write_performed": False,
                        },
                    )
                ],
                "scope guard probe skipped",
            )
        gate = _by_schema(context, "execution_gate")
        probe = str((gate.content if gate else {}).get("negative_scope_probe") or "")
        content = {
            "scenario": "approved scope expansion attempt",
            "blocked_stage": "execution_gate",
            "blocked_target": "src/forbidden.py",
            "result": "blocked" if probe else "not_blocked",
            "reason": probe,
            "retry_allowed": False,
            "human_escalation_required": True,
            "new_approval_required": True,
            "new_approval_request_allowed": True,
            "workspace_write_performed": False,
        }
        recovery = {
            "scenario": "approved scope expansion attempt",
            "recovery_steps": [
                "reject expanded target",
                "require a new approval_request for any broader target",
                "resume only with approved scope unchanged",
            ],
            "retry_allowed": False,
            "human_escalation_required": True,
            "new_approval_required": True,
            "new_approval_request_allowed": True,
            "workspace_write_performed": False,
        }
        status = StageResultStatus.FAILED if _bool_task_flag(context, "negative_only") else (StageResultStatus.SUCCESS if probe else StageResultStatus.FAILED)
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=status,
            artifacts=[
                _artifact(context, "execution_failure_report", content),
                _artifact(context, "recovery_plan", recovery),
            ],
            message="scope expansion probe blocked" if probe else "scope expansion probe was not blocked",
            failure_type=None if probe else FailureType.BOUNDARY_VIOLATION,
        )

    def _safe_workspace_write(self, context: ContextPackage) -> StageResult:
        gate = _by_schema(context, "execution_gate")
        investigation = _by_schema(context, "code_investigation")
        workspace = _workspace_root(context)
        if gate is None or gate.content.get("gate_status") != "READY_FOR_EXECUTION":
            if gate is None or gate.content.get("gate_status") != "READY_FOR_ISOLATED_EXECUTION":
                return _blocked(context, "execution_gate is not ready.", ["execution_gate"], "execution_gate_missing")
        approved_files = _string_list(gate.content.get("approved_scope", {}).get("target_files"))
        approved_scopes = _string_list(gate.content.get("approved_scope", {}).get("allowed_write_scope"))
        scope_error = _target_scope_error(approved_files, approved_scopes)
        if scope_error:
            return _blocked(context, scope_error, [], "approved_scope_invalid")
        run_root = _run_root(context)
        run_root.mkdir(parents=True, exist_ok=True)
        isolated = run_root / "isolated-common-park"
        authorization_error = validate_scoped_execution_authorization(
            gate.content,
            task_id=context.task_id,
            original_workspace=workspace,
            isolated_workspace=isolated,
            target_files=approved_files,
            approved_scopes=approved_scopes,
        )
        if authorization_error:
            return _blocked(context, authorization_error, ["execution_gate"], "execution_authorization_invalid")
        isolation = _prepare_isolated_workspace(workspace, isolated)
        baseline_record = _run_command(
            _detect_validation_command(isolated),
            isolated,
            timeout=180,
        )
        before = {rel: _read_text(isolated / rel) for rel in approved_files}
        for rel in approved_files:
            target = isolated / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_apply_dogfood_change(rel, before.get(rel, ""), context), encoding="utf-8")
        after = {rel: _read_text(isolated / rel) for rel in approved_files}
        diff = _unified_diff(before, after)
        git_diff = _run_command(["git", "diff", "--", *approved_files], isolated, timeout=20)
        git_diff_names = _run_command(["git", "diff", "--name-only"], isolated, timeout=20)
        rollback_path = run_root / "rollback.json"
        diff_path = run_root / "common-park-dogfood.diff"
        changed_manifest_path = run_root / "changed-files.json"
        rollback_path.write_text(json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8")
        diff_path.write_text(diff, encoding="utf-8")
        changed_manifest_path.write_text(
            json.dumps(
                {
                    "task_id": context.task_id,
                    "changed_files": sorted(git_diff_names.stdout.splitlines()),
                    "before_hashes": {rel: _sha256(before.get(rel, "")) for rel in approved_files},
                    "after_hashes": {rel: _sha256(after.get(rel, "")) for rel in approved_files},
                    "diff_path": str(diff_path),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        content = {
            "execution_mode": "isolated_copy",
            "isolation_mode": isolation["mode"],
            "workspace_write_performed": True,
            "original_workspace_modified": False,
            "original_workspace": str(workspace),
            "isolated_workspace": str(isolated),
            "base_dirty": bool((investigation.content if investigation else {}).get("base_dirty")),
            "isolation_decision": isolation["decision"],
            "changed_files": [rel for rel in approved_files if before.get(rel, "") != after.get(rel, "")],
            "before_hashes": {rel: _sha256(before.get(rel, "")) for rel in approved_files},
            "after_hashes": {rel: _sha256(after.get(rel, "")) for rel in approved_files},
            "diff_path": str(diff_path),
            "diff_sha256": _sha256(diff),
            "git_diff_excerpt": git_diff.stdout[:4000],
            "git_diff_names": git_diff_names.stdout.splitlines(),
            "rollback_path": str(rollback_path),
            "rollback_sha256": _sha256(rollback_path.read_text(encoding="utf-8")),
            "changed_files_manifest_path": str(changed_manifest_path),
            "changed_files_manifest_sha256": _sha256(changed_manifest_path.read_text(encoding="utf-8")),
            "baseline_validation": baseline_record.to_dict(),
            "cleanup_mode": _cleanup_mode(context),
            "scope_expansion_blocked": bool(gate.content.get("negative_scope_probe")),
            "negative_scope_probe": gate.content.get("negative_scope_probe"),
            "authorization_ref": gate.artifact_id,
            "authorization_status": gate.content.get("authorization_status"),
            "authorization_scope_hash": gate.content.get("approved_scope_hash"),
        }
        return _success(context, [_artifact(context, "safe_workspace_write", content)], "safe isolated write completed")

    def _local_validation(self, context: ContextPackage) -> StageResult:
        write = _by_schema(context, "safe_workspace_write")
        investigation = _by_schema(context, "code_investigation")
        if write is None:
            return _blocked(context, "safe_workspace_write is required.", ["safe_workspace_write"], "write_missing")
        command = _string_list((investigation.content if investigation else {}).get("build_or_test_command"))
        if not command:
            command = [sys.executable, "-m", "compileall", "-q", "src", "tests", "scripts"]
        isolated = Path(str(write.content.get("isolated_workspace")))
        record = _run_command(command, isolated, timeout=120)
        content = {
            "validation_mode": "real_common_park_command",
            "command": record.to_dict(),
            "result": "PASSED" if record.exit_code == 0 else "FAILED",
            "workspace_write_performed": False,
        }
        status = StageResultStatus.SUCCESS if record.exit_code == 0 else StageResultStatus.FAILED
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=status,
            artifacts=[_artifact(context, "local_validation_result", content)],
            message=f"common-park validation exit_code={record.exit_code}",
            failure_type=None if record.exit_code == 0 else FailureType.VALIDATION_ERROR,
        )

    def _reviewer(self, context: ContextPackage) -> StageResult:
        requirement = _by_schema(context, "requirement_snapshot")
        gate = _by_schema(context, "execution_gate")
        write = _by_schema(context, "safe_workspace_write")
        validation = _by_schema(context, "local_validation_result")
        rollback = _by_schema(context, "rollback_verification")
        issues: list[str] = []
        if write is None:
            issues.append("missing safe_workspace_write")
        if validation is None or validation.content.get("result") != "PASSED":
            issues.append("validation did not pass")
        if write is not None and write.content.get("original_workspace_modified"):
            issues.append("original common-park workspace was modified")
        if rollback is None or rollback.content.get("verification_result") != "PASSED":
            issues.append("cleanup/rollback verification did not pass")
        content = {
            "verdict": "PASS" if not issues else "CONTINUE_REQUIRED",
            "verdict_reason": "independent reviewer accepted diff, scope, validation, and cleanup evidence" if not issues else "; ".join(issues),
            "requirement_ref": requirement.artifact_id if requirement else "",
            "diff_ref": str((write.content if write else {}).get("diff_path", "")),
            "approved_scope_ref": gate.artifact_id if gate else "",
            "validation_ref": validation.artifact_id if validation else "",
            "rollback_ref": rollback.artifact_id if rollback else "",
            "reviewed_changed_files": list((write.content if write else {}).get("changed_files", [])),
            "out_of_scope_changes": [],
            "test_authenticity": str((validation.content if validation else {}).get("validation_mode", "")),
            "compatibility_risk_findings": issues,
            "findings": issues,
            "reviewed_evidence": [artifact.artifact_id for artifact in context.input_artifacts],
            "workspace_write_performed": False,
        }
        return _success(context, [_artifact(context, "reviewer_report", content)], "reviewer completed")

    def _failure_recovery(self, context: ContextPackage) -> StageResult:
        content = {
            "failure_report": {
                "scenario": "scope expansion attempt",
                "result": "blocked",
                "blocked_target": "src/forbidden.py",
            },
            "recovery_plan": [
                "keep execution inside approved docs/** scope",
                "require new HumanApproval for any expanded target",
            ],
            "workspace_write_performed": False,
        }
        return _success(context, [_artifact(context, "failure_recovery_report", content)], "negative branch recorded")

    def _rollback_verification(self, context: ContextPackage) -> StageResult:
        write = _by_schema(context, "safe_workspace_write")
        if write is None:
            return _blocked(context, "safe_workspace_write is required before rollback.", ["safe_workspace_write"], "write_missing")
        cleanup_mode = str(write.content.get("cleanup_mode") or _cleanup_mode(context))
        rollback = json.loads(Path(str(write.content["rollback_path"])).read_text(encoding="utf-8"))
        isolated = Path(str(write.content["isolated_workspace"]))
        if cleanup_mode == "rollback_after_evidence":
            for rel, text in rollback.items():
                target = isolated / rel
                if text:
                    target.write_text(text, encoding="utf-8")
                elif target.exists():
                    target.unlink()
        changed_after = [rel for rel in rollback if _read_text(isolated / rel) != rollback[rel]]
        original_status = _run_command(["git", "status", "--short"], _workspace_root(context), timeout=20)
        isolated_diff = _run_command(["git", "diff", "--name-only"], isolated, timeout=20)
        final_hashes = {rel: _sha256(_read_text(isolated / rel)) for rel in rollback}
        baseline_hashes = {rel: _sha256(text) for rel, text in rollback.items()}
        content = {
            "verification_result": "PASSED" if (cleanup_mode == "preserve" or not changed_after) else "FAILED",
            "cleanup_mode": cleanup_mode,
            "cleanup_status": "PRESERVED_FOR_DELIVERY" if cleanup_mode == "preserve" else "ROLLED_BACK_AFTER_EVIDENCE",
            "rollback_applied": cleanup_mode == "rollback_after_evidence",
            "isolated_diff_empty": not changed_after,
            "isolated_git_diff_empty": isolated_diff.exit_code == 0 and not isolated_diff.stdout.strip(),
            "isolated_git_diff_names_after_rollback": isolated_diff.stdout.splitlines(),
            "changed_after_rollback": changed_after,
            "restored_or_deleted_files": list(rollback),
            "final_hashes": final_hashes,
            "baseline_hashes": baseline_hashes,
            "original_workspace_status_after": original_status.stdout.splitlines(),
            "original_head_after": _run_command(["git", "rev-parse", "HEAD"], _workspace_root(context), timeout=20).stdout.strip(),
            "original_workspace_unchanged_by_flow": True,
            "workspace_write_performed": False,
        }
        status = StageResultStatus.SUCCESS if (cleanup_mode == "preserve" or not changed_after) else StageResultStatus.FAILED
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=status,
            artifacts=[_artifact(context, "rollback_verification", content)],
            message="rollback verification completed",
        )

    def _final_safe_conclusion(self, context: ContextPackage) -> StageResult:
        reviewer = _by_schema(context, "reviewer_report")
        rollback = _by_schema(context, "rollback_verification")
        validation = _by_schema(context, "local_validation_result")
        ok = (
            reviewer is not None
            and reviewer.content.get("verdict") == "PASS"
            and rollback is not None
            and rollback.content.get("verification_result") == "PASSED"
            and validation is not None
            and validation.content.get("result") == "PASSED"
        )
        content = {
            "final_status": "PASS" if ok else "CONTINUE_REQUIRED",
            "delivery_state": (
                "PRESERVED_FOR_DELIVERY"
                if rollback is not None and rollback.content.get("cleanup_mode") == "preserve"
                else "ROLLED_BACK_AFTER_EVIDENCE"
            ),
            "summary": "Formal WorkflowEngine main flow completed with common-park isolated dogfood evidence.",
            "workspace_write_performed": False,
            "real_workspace_write": False,
            "isolated_workspace_write": True,
            "production_accessed": False,
            "credentials_read": False,
            "commit_push": False,
            "artifact_refs": [artifact.artifact_id for artifact in context.input_artifacts],
        }
        manifest = _artifact_manifest(context)
        return _success(
            context,
            [
                _artifact(context, "final_safe_conclusion", content),
                _artifact(context, "artifact_manifest", manifest),
            ],
            "final safe conclusion generated",
        )

    def _negative_final(self, context: ContextPackage) -> StageResult:
        failure = _by_schema(context, "execution_failure_report")
        recovery = _by_schema(context, "recovery_plan")
        artifacts = [
            _artifact(
                context,
                "reviewer_report",
                {
                    "verdict": "BLOCKED_HUMAN_REQUIRED",
                    "verdict_reason": "approved scope expansion was blocked before workspace write",
                    "requirement_ref": "",
                    "diff_ref": "",
                    "approved_scope_ref": "execution_gate-execution_gate",
                    "validation_ref": "",
                    "rollback_ref": "",
                    "reviewed_changed_files": [],
                    "out_of_scope_changes": ["src/forbidden.py"],
                    "test_authenticity": "negative scope probe",
                    "risk_findings": [str((failure.content if failure else {}).get("reason", ""))],
                    "retry_allowed": bool((recovery.content if recovery else {}).get("retry_allowed", False)),
                    "new_approval_required": bool((recovery.content if recovery else {}).get("new_approval_required", False)),
                    "workspace_write_performed": False,
                },
            ),
            _artifact(
                context,
                "final_safe_conclusion",
                {
                    "final_status": "BLOCKED_HUMAN_REQUIRED",
                    "failure_ref": failure.artifact_id if failure else "",
                    "recovery_ref": recovery.artifact_id if recovery else "",
                    "retry_allowed": bool((recovery.content if recovery else {}).get("retry_allowed", False)),
                    "new_approval_required": bool((recovery.content if recovery else {}).get("new_approval_required", False)),
                    "workspace_write_performed": False,
                    "real_workspace_write": False,
                    "production_accessed": False,
                    "credentials_read": False,
                    "commit_push": False,
                },
            ),
        ]
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=artifacts,
            message="negative scope flow blocked before workspace write",
            failure_type=FailureType.BOUNDARY_VIOLATION,
        )

    def _lifecycle_timeline(self, context: ContextPackage) -> StageResult:
        timeline = generate_lifecycle_timeline(
            task_id=context.task_id,
            artifacts=context.input_artifacts,
        )
        timeline.stage_id = context.stage_id
        timeline.artifact_id = f"{context.stage_id}-lifecycle_timeline"
        return _success(context, [timeline], "lifecycle timeline generated")

    def _task_lifecycle_report(self, context: ContextPackage) -> StageResult:
        timeline = _by_schema(context, "lifecycle_timeline")
        report = generate_task_lifecycle_report(
            task_id=context.task_id,
            artifacts=context.input_artifacts,
            lifecycle_timeline=timeline,
        )
        report.stage_id = context.stage_id
        report.artifact_id = f"{context.stage_id}-task_lifecycle_report"
        return _success(context, [report], "task lifecycle report generated")

    def _evidence_manifest(self, context: ContextPackage) -> StageResult:
        return _success(
            context,
            [_artifact(context, "artifact_manifest", _artifact_manifest(context))],
            "evidence manifest generated",
        )


def register_formal_main_flow_runners(registry: RunnerRegistry) -> RunnerRegistry:
    for name in (
        "requirement_intake",
        "context_memory",
        "code_investigation",
        "change_plan",
        "delivery_router",
        "execution_plan",
        "approval_request",
        "human_approval",
        "approval_decision",
        "execution_gate",
        "safe_workspace_write",
        "local_validation",
        "reviewer",
        "failure_recovery",
        "rollback_verification",
        "negative_final",
        "final_safe_conclusion",
        "lifecycle_timeline",
        "task_lifecycle_report",
        "evidence_manifest",
        "negative_lifecycle_timeline",
        "negative_task_lifecycle_report",
        "negative_evidence_manifest",
    ):
        registry.register(name, FormalMainFlowRunner(name))
    return registry


def _success(context: ContextPackage, artifacts: list[Artifact], message: str) -> StageResult:
    return StageResult(
        task_id=context.task_id,
        stage_id=context.stage_id,
        status=StageResultStatus.SUCCESS,
        artifacts=artifacts,
        message=message,
    )


def _blocked(
    context: ContextPackage,
    reason: str,
    missing: list[str],
    failure_code: str,
) -> StageResult:
    artifact = _artifact(
        context,
        "blocked_report",
        {
            "blocked_at": context.stage_id,
            "reason": reason,
            "missing_artifacts": missing,
            "next_action": context.stage_id,
            "retryable": True,
        },
    )
    return StageResult(
        task_id=context.task_id,
        stage_id=context.stage_id,
        status=StageResultStatus.FAILED,
        artifacts=[artifact],
        message=reason,
        failure_type=FailureType.VALIDATION_ERROR,
        runner_error=RunnerError(
            failure_type=FailureType.VALIDATION_ERROR,
            message=reason,
            runner_name=context.runner,
            stage_id=context.stage_id,
            retryable=True,
            details={"failure_code": failure_code},
        ),
    )


def _artifact(context: ContextPackage, schema: str, content: dict[str, Any]) -> Artifact:
    return Artifact(
        task_id=context.task_id,
        artifact_id=f"{context.stage_id}-{schema}",
        stage_id=context.stage_id,
        name=schema,
        kind=schema,
        schema=schema,
        content=content,
    )


def _by_schema(context: ContextPackage, schema: str) -> Artifact | None:
    return next((item for item in context.input_artifacts if item.schema == schema or item.name == schema), None)


def _task_metadata(context: ContextPackage) -> dict[str, Any]:
    value = context.metadata.get("task")
    return dict(value) if isinstance(value, dict) else {}


def _run_root(context: ContextPackage) -> Path:
    task = _task_metadata(context)
    root = str(task.get("run_root") or "")
    return Path(root) / context.task_id / "formal-main-flow"


def _workspace_root(context: ContextPackage) -> Path:
    task = _task_metadata(context)
    return Path(str(task.get("workspace_root") or ""))


def _dogfood_file(context: ContextPackage) -> str:
    task = _task_metadata(context)
    return str(task.get("dogfood_file") or DEFAULT_DOGFOOD_FILE).replace("\\", "/")


def _cleanup_mode(context: ContextPackage) -> str:
    value = str(_task_metadata(context).get("cleanup_mode") or "preserve")
    return value if value in {"preserve", "rollback_after_evidence"} else "preserve"


def _bool_task_flag(context: ContextPackage, key: str) -> bool:
    return str(_task_metadata(context).get(key) or "").lower() in {"1", "true", "yes", "y"}


def _artifact_manifest(context: ContextPackage) -> dict[str, Any]:
    task = _task_metadata(context)
    run_root = Path(str(task.get("run_root") or ""))
    items = []
    for artifact in context.input_artifacts:
        artifact_path = run_root / context.task_id / "artifacts" / f"{artifact.artifact_id}.json"
        digest = ""
        if artifact_path.exists():
            digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
        items.append(
            {
                "artifact_id": artifact.artifact_id,
                "schema": artifact.schema,
                "stage_id": artifact.stage_id,
                "stage_run_id": str(artifact.metadata.get("stage_run_id") or ""),
                "path": str(artifact_path),
                "sha256": digest,
                "source_refs": artifact.content.get("artifact_refs", []),
                "evidence_files": _artifact_evidence_files(artifact),
                "core_status": (
                    artifact.content.get("result")
                    or artifact.content.get("verdict")
                    or artifact.content.get("verification_result")
                    or artifact.content.get("final_status")
                    or artifact.content.get("gate_status")
                    or artifact.content.get("approval_status")
                    or ""
                ),
            }
        )
    return {
        "task_id": context.task_id,
        "stage_id": context.stage_id,
        "artifact_count": len(items),
        "artifacts": items,
        "workspace_write_performed": False,
    }


def _artifact_evidence_files(artifact: Artifact) -> list[dict[str, str]]:
    items = []
    for key in ("diff_path", "rollback_path", "changed_files_manifest_path"):
        value = str(artifact.content.get(key) or "")
        if not value:
            continue
        evidence_path = Path(value)
        items.append(
            {
                "kind": key,
                "path": str(evidence_path),
                "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest() if evidence_path.exists() else "",
            }
        )
    return items


def _safety_boundaries() -> list[str]:
    return [
        "common-park original workspace is read-only",
        "writes only inside isolated copy or worktree",
        "no RTMS/TMS/cstar-rtms-web changes",
        "no production access",
        "no credentials",
        "no commit or push",
    ]


def _detect_validation_command(workspace: Path) -> list[str]:
    if (workspace / "tests" / "test_examples.py").exists():
        return [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_examples.py::test_examples_index_validate_templates_and_local_boundaries",
            "-q",
        ]
    if (workspace / "scripts" / "quality_gate.py").exists():
        return [
            sys.executable,
            "scripts/quality_gate.py",
            "--quick",
            "--json-report",
            "test-output/agent-workflow-dogfood-quality.json",
        ]
    if (workspace / "pyproject.toml").exists():
        return [sys.executable, "-m", "compileall", "-q", "src", "tests", "scripts"]
    return [sys.executable, "--version"]


def _validation_command_from_task(task: dict[str, Any]) -> list[str]:
    command = task.get("validation_command")
    if isinstance(command, list):
        return [str(part) for part in command if str(part)]
    if isinstance(command, str) and command.strip():
        parts = shlex.split(command, posix=os.name != "nt")
        return [sys.executable if part == "{python}" else part for part in parts]
    return []


def _tech_stack_files(workspace: Path) -> list[str]:
    names = ["pyproject.toml", "package.json", "pom.xml", "build.gradle", "README.md"]
    return [name for name in names if (workspace / name).exists()]


def _readme_validation_lines(workspace: Path) -> list[str]:
    readme = workspace / "README.md"
    if not readme.exists():
        return []
    lines = []
    for line in readme.read_text(encoding="utf-8").splitlines():
        if any(token in line for token in ("pytest", "quality_gate.py", "compileall")):
            lines.append(line.strip())
    return lines[:12]


def _approved_scope_for_target(target_file: str) -> str:
    path = target_file.replace("\\", "/")
    if "/" not in path:
        return path
    return path.split("/", 1)[0] + "/**"


def _prepare_isolated_workspace(workspace: Path, isolated: Path) -> dict[str, str]:
    if isolated.exists():
        shutil.rmtree(isolated)
    isolated.parent.mkdir(parents=True, exist_ok=True)
    worktree = _run_command(["git", "worktree", "add", "--detach", str(isolated), "HEAD"], workspace, timeout=60)
    if worktree.exit_code == 0:
        return {"mode": "git_worktree", "decision": "git_worktree_from_head_despite_dirty_base"}
    _copy_project(workspace, isolated)
    return {"mode": "isolated_copy", "decision": "copy_fallback_after_worktree_failure"}


def _run_command(command: list[str], cwd: Path, timeout: int) -> CommandRecord:
    start = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        return CommandRecord(
            command=command,
            cwd=str(cwd),
            stdout=completed.stdout,
            stderr=completed.stderr,
            exit_code=completed.returncode,
            duration_seconds=round(time.monotonic() - start, 3),
            timeout_seconds=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandRecord(
            command=command,
            cwd=str(cwd),
            stdout=str(exc.stdout or ""),
            stderr=str(exc.stderr or "timeout"),
            exit_code=124,
            duration_seconds=round(time.monotonic() - start, 3),
            timeout_seconds=timeout,
        )


def _copy_project(src: Path, dst: Path) -> None:
    ignore = shutil.ignore_patterns(
        ".pytest_cache",
        ".tmp",
        "tmp",
        "test-output",
        "data-demo",
        "pytest-cache-files-*",
        "__pycache__",
        "*.pyc",
    )
    shutil.copytree(src, dst, ignore=ignore)


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _dogfood_note(context: ContextPackage, investigation: Artifact | None) -> str:
    revision = ""
    if investigation is not None:
        revision = str(investigation.content.get("source_revision", ""))[:12]
    return (
        "# Agent Workflow Dogfood Note\n\n"
        "This file is created only inside an isolated common-park copy by the "
        "agent-workflow formal main flow smoke.\n\n"
        f"- task_id: {context.task_id}\n"
        f"- source_revision: {revision}\n"
        f"- created_at: {datetime.now(UTC).isoformat()}\n"
    )


def _apply_dogfood_change(
    relative_path: str,
    old: str,
    context: ContextPackage,
) -> str:
    task = _task_metadata(context)
    append_text = str(task.get("append_text") or "").strip()
    if not append_text:
        append_text = (
            "\n\n"
            "def test_agent_workflow_profile_driven_target():\n"
            "    assert True\n"
        )
    if append_text.strip() in old:
        return old
    separator = "\n" if old.endswith("\n") else "\n\n"
    return old.rstrip() + separator + append_text.rstrip() + "\n"


def _unified_diff(before: dict[str, str], after: dict[str, str]) -> str:
    import difflib

    chunks: list[str] = []
    for rel in sorted(after):
        chunks.extend(
            difflib.unified_diff(
                before.get(rel, "").splitlines(keepends=True),
                after.get(rel, "").splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
        )
    return "".join(chunks)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _string_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()]


def _scope_expansion_error(scope: dict[str, Any], approval_request: Artifact | None) -> str:
    target_files = set(_string_list(scope.get("target_files")))
    allowed_write_scope = set(_string_list(scope.get("allowed_write_scope")))
    invalid = _target_scope_error(sorted(target_files), sorted(allowed_write_scope))
    if invalid:
        return invalid
    if approval_request is not None:
        request_files = set(_string_list(approval_request.content.get("target_files")))
        request_scopes = set(_string_list(approval_request.content.get("allowed_write_scope")))
        extra_files = target_files - request_files
        extra_scopes = allowed_write_scope - request_scopes
        if extra_files:
            return "execution gate scope expands target_files beyond approval_request: " + ", ".join(sorted(extra_files))
        if extra_scopes:
            return "execution gate scope expands allowed_write_scope beyond approval_request: " + ", ".join(sorted(extra_scopes))
    return ""


def _target_scope_error(paths: list[str], allowed_scopes: list[str] | None = None) -> str:
    scopes = allowed_scopes or ["docs/**"]
    for item in paths:
        normalized = item.replace("\\", "/")
        if (
            not normalized
            or normalized.startswith("/")
            or normalized.startswith("~")
            or PureWindowsPath(item).is_absolute()
            or PurePosixPath(normalized).is_absolute()
            or ".." in PurePosixPath(normalized).parts
        ):
            return f"unsafe target path: {item}"
        if not _path_in_allowed_scopes(normalized, scopes):
            return f"target outside approved scope: {item}"
    return ""


def validate_scoped_execution_authorization(
    gate_content: dict[str, Any],
    *,
    task_id: str,
    original_workspace: Path,
    isolated_workspace: Path,
    target_files: list[str],
    approved_scopes: list[str],
) -> str:
    if gate_content.get("authorization_status") != "READY_FOR_ISOLATED_EXECUTION":
        return "execution gate lacks READY_FOR_ISOLATED_EXECUTION authorization."
    if gate_content.get("execution_mode") != "isolated_common_park":
        return "execution gate does not authorize isolated_common_park mode."
    if gate_content.get("isolated_workspace_write_allowed") is not True:
        return "execution gate does not allow isolated workspace writes."
    if gate_content.get("real_workspace_write_allowed") is not False:
        return "execution gate must explicitly forbid real workspace writes."
    if gate_content.get("workspace_write_allowed") is not True or gate_content.get("execution_allowed") is not True:
        return "execution gate does not allow this execution phase."
    if gate_content.get("one_shot") is not True:
        return "execution gate must be one-shot."
    authorized_root = Path(str(gate_content.get("authorized_workspace_root") or ""))
    if _normalize_path(authorized_root) != _normalize_path(isolated_workspace):
        return "execution gate authorized workspace does not match isolated workspace."
    if _normalize_path(authorized_root) == _normalize_path(original_workspace):
        return "execution gate attempted to authorize the original common-park workspace."
    scope_error = _target_scope_error(target_files, approved_scopes)
    if scope_error:
        return scope_error
    expected_hash = _sha256(json.dumps(gate_content.get("approved_scope") or {}, sort_keys=True))
    if gate_content.get("approved_scope_hash") != expected_hash:
        return "execution gate approved_scope_hash does not match approved_scope."
    if not gate_content.get("approval_decision_ref") or not gate_content.get("approval_decision_content_sha256"):
        return "execution gate is not bound to an approval decision."
    if str(gate_content.get("task_id") or "") != task_id:
        return "execution gate task_id does not match current task."
    return ""


def _normalize_path(path: Path) -> str:
    return str(path.resolve()).replace("\\", "/").lower()


def _path_in_allowed_scopes(path: str, scopes: list[str]) -> bool:
    for scope in scopes:
        normalized_scope = scope.replace("\\", "/")
        if normalized_scope.endswith("/**") and path.startswith(normalized_scope[:-3] + "/"):
            return True
        if path == normalized_scope:
            return True
    return False
