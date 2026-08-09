from __future__ import annotations

"""Bounded, read-only execution for Reviewer-generated verification plans.

The Reviewer still owns the semantic choice of what to verify.  This module
only validates and executes a small command plan, records real results, and
fails closed when the plan tries to leave the isolated workspace.
"""

import hashlib
import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


VERIFICATION_PLAN_SCHEMA = "reviewer_verification_plan.v1"
VERIFICATION_RESULT_SCHEMA = "reviewer_independent_verification.v1"
VERIFICATION_CAPABILITY_MANIFEST_SCHEMA = "verification_capability_manifest.v1"
VERIFICATION_CAPABILITY_MANIFEST_VERSION = "1"
MAX_ITEMS = 8
MAX_COMMAND_SECONDS = 30
MAX_OUTPUT_CHARS = 12_000
MAX_READ_BYTES = 64_000


# This is the contract shared by the Reviewer prompt and the local executor.
# Keep operations structured: the Reviewer chooses a capability and arguments,
# while the executor owns the concrete implementation and safety checks.
_CAPABILITY_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "capability_id": "READ_FILE",
        "purpose": "Read one bounded text file inside the configured workspace.",
        "workspace_read_allowed": True,
        "test_execution_allowed": False,
        "operation": "read_file",
        "arguments_schema": {"path": "relative file path", "max_bytes": "optional integer <= 64000"},
        "cwd_boundary": "configured workspace root",
        "timeout_seconds": 5,
        "write_allowed": False,
        "network_allowed": False,
        "example_legal_plan": {"capability_id": "READ_FILE", "arguments": {"path": "README.md"}},
    },
    {
        "capability_id": "STATIC_INSPECT",
        "purpose": "Read one bounded file and optionally assert that required text is present.",
        "workspace_read_allowed": True,
        "test_execution_allowed": False,
        "operation": "static_inspect",
        "arguments_schema": {"path": "relative file path", "contains": "optional string or list of strings"},
        "cwd_boundary": "configured workspace root",
        "timeout_seconds": 5,
        "write_allowed": False,
        "network_allowed": False,
        "example_legal_plan": {"capability_id": "STATIC_INSPECT", "arguments": {"path": "README.md", "contains": "Agent Workflow"}},
    },
    {
        "capability_id": "RUN_PYTEST",
        "purpose": "Run bounded pytest targets inside the configured workspace.",
        "workspace_read_allowed": True,
        "test_execution_allowed": True,
        "operation": "run_pytest",
        "arguments_schema": {"paths": "optional list of relative test paths", "k": "optional pytest -k expression"},
        "cwd_boundary": "configured workspace root",
        "timeout_seconds": MAX_COMMAND_SECONDS,
        "write_allowed": False,
        "network_allowed": False,
        "example_legal_plan": {"capability_id": "RUN_PYTEST", "arguments": {"paths": ["tests/test_reviewer_verification.py"]}},
    },
    {
        "capability_id": "RUN_PYTHON_MODULE",
        "purpose": "Run the approved pytest module through the current interpreter.",
        "workspace_read_allowed": True,
        "test_execution_allowed": True,
        "operation": "run_python_module",
        "arguments_schema": {"module": "pytest only", "args": "optional list of bounded pytest paths/flags"},
        "cwd_boundary": "configured workspace root",
        "timeout_seconds": MAX_COMMAND_SECONDS,
        "write_allowed": False,
        "network_allowed": False,
        "example_legal_plan": {"capability_id": "RUN_PYTHON_MODULE", "arguments": {"module": "pytest", "args": ["-q"]}},
    },
    {
        "capability_id": "RUN_PYTHON_SNIPPET",
        "purpose": "Compatibility-only execution of a tiny pure assertion/print snippet.",
        "workspace_read_allowed": False,
        "test_execution_allowed": True,
        "operation": "run_python_snippet",
        "arguments_schema": {"code": "pure print/assert/SystemExit snippet; no imports, IO, or control-flow loops"},
        "cwd_boundary": "configured workspace root",
        "timeout_seconds": MAX_COMMAND_SECONDS,
        "write_allowed": False,
        "network_allowed": False,
        "example_legal_plan": {"capability_id": "RUN_PYTHON_SNIPPET", "arguments": {"code": "assert 1 == 1; print('ok')"}},
    },
)


def verification_capability_manifest() -> dict[str, Any]:
    """Return the immutable capability contract exposed to planning callers."""

    return {
        "schema": VERIFICATION_CAPABILITY_MANIFEST_SCHEMA,
        "version": VERIFICATION_CAPABILITY_MANIFEST_VERSION,
        "capabilities": [dict(item) for item in _CAPABILITY_DEFINITIONS],
        "global_constraints": {
            "max_items": MAX_ITEMS,
            "write_allowed": False,
            "network_allowed": False,
            "arbitrary_shell_allowed": False,
            "shell_composition_allowed": False,
            "workspace_boundary": "configured workspace root",
        },
    }


def verification_capability_manifest_hash() -> str:
    return _sha(verification_capability_manifest())


def verification_capability_ids() -> list[str]:
    return [str(item["capability_id"]) for item in _CAPABILITY_DEFINITIONS]


def _sha(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _workspace_error(workspace_root: Path) -> str:
    try:
        resolved = workspace_root.resolve()
    except OSError:
        return "workspace_root could not be resolved"
    if not resolved.is_dir():
        return "workspace_root is not an existing directory"
    lowered = str(resolved).replace("\\", "/").lower()
    protected = ("/rtms", "/tms", "/cstar-rtms-web", "/ideaprojects", "/evaluator")
    if any(marker in lowered for marker in protected):
        return "reviewer verification blocks protected or external-evaluator workspaces"
    return ""


def _snapshot(workspace_root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    ignored_dirs = {".git", ".venv", ".codex", ".agents", ".cache", ".tmp", ".agent-eval", "node_modules", "__pycache__", "dist", "build"}
    for current, directories, files in os.walk(workspace_root):
        directories[:] = sorted(name for name in directories if name not in ignored_dirs)
        for name in sorted(files):
            path = Path(current) / name
            if not path.is_file():
                continue
            relative = str(path.relative_to(workspace_root)).replace("\\", "/")
            if "/evaluator/" in f"/{relative.lower()}/":
                continue
            try:
                result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                result[relative] = "<unreadable>"
            if len(result) >= 500:
                return result
    return result


def _plan_error(code: str, item_index: int | None, message: str) -> dict[str, Any]:
    return {
        "code": code,
        "item_index": item_index,
        "message": message,
        "allowed_capability_ids": verification_capability_ids(),
        "manifest_schema": VERIFICATION_CAPABILITY_MANIFEST_SCHEMA,
        "manifest_version": VERIFICATION_CAPABILITY_MANIFEST_VERSION,
        "manifest_hash": verification_capability_manifest_hash(),
    }


def _safe_relative_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip().replace("\\", "/")
    path = Path(candidate)
    if path.is_absolute() or candidate.startswith("/") or "../" in f"{candidate}/" or candidate == "..":
        return None
    if any(part in {"", ".", ".."} for part in candidate.split("/")):
        return None
    return candidate


def _safe_pytest_args(arguments: Any) -> tuple[list[str] | None, str | None]:
    if not isinstance(arguments, dict):
        arguments = {}
    paths = arguments.get("paths") or []
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or not all(isinstance(path, str) and _safe_relative_path(path) for path in paths):
        return None, "paths must be relative workspace paths"
    args = ["-q", "-p", "no:cacheprovider"]
    for path in paths:
        args.append(str(_safe_relative_path(path)))
    expression = arguments.get("k")
    if expression is not None:
        if not isinstance(expression, str) or not expression.strip() or any(token in expression for token in ("\n", "\r", "\x00")):
            return None, "k must be a bounded single-line expression"
        args.extend(["-k", expression.strip()])
    return args, None


def _safe_module_args(arguments: Any) -> tuple[list[str] | None, str | None]:
    if not isinstance(arguments, dict):
        return None, "module arguments must be an object"
    raw_args = arguments.get("args") or []
    if not isinstance(raw_args, list) or not all(isinstance(item, str) and item for item in raw_args):
        return None, "module args must be a string array"
    paths: list[str] = []
    result = ["-q", "-p", "no:cacheprovider"]
    index = 0
    while index < len(raw_args):
        arg = raw_args[index]
        if arg in {"-q", "-p", "no:cacheprovider"}:
            index += 1
            continue
        if arg == "-k":
            if index + 1 >= len(raw_args) or not raw_args[index + 1].strip() or any(token in raw_args[index + 1] for token in ("\n", "\r", "\x00")):
                return None, "-k requires a bounded expression"
            result.extend(["-k", raw_args[index + 1].strip()])
            index += 2
            continue
        if arg.startswith("-"):
            return None, f"unsupported pytest flag: {arg}"
        safe = _safe_relative_path(arg)
        if safe is None:
            return None, "module target must be a relative workspace path"
        paths.append(safe)
        index += 1
    return result + paths, None


def _pure_python_snippet(code: Any) -> tuple[list[str] | None, str | None]:
    if not isinstance(code, str) or not code.strip() or len(code) > 2000:
        return None, "code must be a non-empty bounded string"
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        return None, f"snippet syntax is invalid: {exc.msg}"

    def constant(node: ast.AST) -> bool:
        return isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float, bool, type(None)))

    for statement in tree.body:
        if isinstance(statement, ast.Assert):
            if not isinstance(statement.test, ast.Compare) or not constant(statement.test.left) or not all(constant(item) for item in statement.test.comparators):
                return None, "only constant assertions are allowed"
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            if not isinstance(call.func, ast.Name) or call.func.id != "print" or not all(constant(arg) for arg in call.args) or call.keywords:
                return None, "only print of constants is allowed"
            continue
        if isinstance(statement, ast.Raise):
            call = statement.exc
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != "SystemExit" or len(call.args) > 1 or (call.args and not constant(call.args[0])):
                return None, "only SystemExit with a constant code is allowed"
            continue
        return None, "snippet contains unsupported statements"
    return [sys.executable, "-c", code], None


def _normalize_legacy_command(value: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Keep old tests usable without reintroducing arbitrary shell execution."""

    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
        return None, "command_or_test must be a non-empty argv array"
    command = [str(item) for item in value]
    executable = Path(command[0]).name.lower()
    if executable in {"python", "python.exe", "py", "py.exe"} and len(command) == 3 and command[1] == "-c":
        normalized, reason = _pure_python_snippet(command[2])
        if normalized is None:
            return None, reason
        return {"capability_id": "RUN_PYTHON_SNIPPET", "arguments": {"code": command[2]}, "command": normalized}, None
    joined = " ".join(command).lower().replace("\\", "/")
    forbidden = (
        "git ", "curl", "wget", "invoke-webrequest", "powershell", "pwsh", "cmd.exe",
        "ssh", "scp", "docker", "npm", "mvn", "evaluator", "credential", "secret",
        "../", "/../", "..\\", "socket", "urllib", "requests", "|", ">", "<", "&&", ";;",
    )
    if any(token in joined for token in forbidden):
        return None, "raw command uses a forbidden executable or shell composition"
    if executable in {"pytest", "pytest.exe"} or (command[0] == sys.executable and len(command) >= 3 and command[1:3] == ["-m", "pytest"]):
        tail = command[1:] if executable.startswith("pytest") else command[3:]
        if any(arg.startswith("-") and arg not in {"-q", "-k"} for arg in tail):
            return None, "pytest argv contains an unsupported flag"
        paths = [arg for arg in tail if not arg.startswith("-")]
        if any(_safe_relative_path(path) is None for path in paths):
            return None, "pytest target must be a relative workspace path"
        return {"capability_id": "RUN_PYTEST", "arguments": {"paths": paths}, "command": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *paths]}, None
    return None, "raw command is not represented by a supported verification capability"


def _normalize_plan(raw: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if isinstance(raw, dict):
        supplied_hash = raw.get("capability_manifest_hash")
        if supplied_hash and supplied_hash != verification_capability_manifest_hash():
            return [], [_plan_error("CAPABILITY_MANIFEST_MISMATCH", None, "verification plan was created against a different capability manifest")]
        raw = raw.get("verification_plan")
    if not isinstance(raw, list) or not raw:
        return [], [_plan_error("INVALID_VERIFICATION_PLAN", None, "verification_plan_missing_or_empty")]
    if len(raw) > MAX_ITEMS:
        return [], [_plan_error("INVALID_VERIFICATION_PLAN", None, "verification_plan_too_large")]
    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(_plan_error("INVALID_ARGV", index, f"item_{index}_not_object"))
            continue
        verification_type = str(item.get("verification_type") or item.get("type") or "").upper()
        capability_id = str(item.get("capability_id") or (verification_type if verification_type in verification_capability_ids() else "")).upper()
        arguments = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
        legacy = None
        legacy_reason = None
        if not capability_id and (item.get("command_or_test") is not None or item.get("command") is not None):
            legacy, legacy_reason = _normalize_legacy_command(item.get("command_or_test") or item.get("command"))
            if legacy:
                capability_id = str(legacy["capability_id"])
                arguments = dict(legacy["arguments"])
        command: list[str] = list(legacy.get("command") or []) if legacy else []
        normalized = {
            "criterion_id": str(item.get("criterion_id") or f"criterion_{index + 1}"),
            "requirement_text": str(item.get("requirement_text") or ""),
            "risk_or_boundary": str(item.get("risk_or_boundary") or ""),
            "verification_type": verification_type or capability_id or "UNKNOWN",
            "capability_id": capability_id,
            "arguments": arguments,
            "command": command,
            "expected_behavior": str(item.get("expected_behavior") or ""),
            "evidence": str(item.get("evidence") or ""),
        }
        if verification_type == "NOT_RUNTIME_VERIFIABLE":
            if not normalized["evidence"]:
                errors.append(_plan_error("INVALID_VERIFICATION_PLAN", index, "item_missing_static_evidence"))
            normalized["execution_status"] = "STATIC_EVIDENCE"
        else:
            definition = next((entry for entry in _CAPABILITY_DEFINITIONS if entry["capability_id"] == capability_id), None)
            if definition is None:
                code = "UNSUPPORTED_CAPABILITY" if legacy_reason is None else "UNSAFE_COMMAND"
                errors.append(_plan_error(code, index, legacy_reason or "item does not name a supported capability"))
                normalized["execution_status"] = "INVALID"
            elif capability_id in {"READ_FILE", "STATIC_INSPECT"}:
                safe_path = _safe_relative_path(arguments.get("path"))
                if safe_path is None:
                    errors.append(_plan_error("INVALID_ARGV", index, "file path must be relative and must not traverse"))
                    normalized["execution_status"] = "INVALID"
                elif capability_id == "STATIC_INSPECT" and arguments.get("contains") is not None and not isinstance(arguments.get("contains"), (str, list)):
                    errors.append(_plan_error("INVALID_ARGV", index, "contains must be a string or list of strings"))
                    normalized["execution_status"] = "INVALID"
                else:
                    normalized["arguments"] = {**arguments, "path": safe_path}
                    normalized["execution_status"] = "PENDING"
            elif capability_id in {"RUN_PYTEST", "RUN_PYTHON_MODULE"}:
                if capability_id == "RUN_PYTHON_MODULE" and arguments.get("module", "pytest") != "pytest":
                    errors.append(_plan_error("UNSUPPORTED_CAPABILITY", index, "RUN_PYTHON_MODULE only permits the pytest module"))
                    normalized["execution_status"] = "INVALID"
                else:
                    pytest_args, reason = (
                        _safe_module_args(arguments)
                        if capability_id == "RUN_PYTHON_MODULE"
                        else _safe_pytest_args(arguments)
                    )
                    if pytest_args is None:
                        errors.append(_plan_error("INVALID_ARGV", index, reason or "invalid pytest arguments"))
                        normalized["execution_status"] = "INVALID"
                    else:
                        normalized["arguments"] = {**arguments, "module": "pytest", "args": pytest_args}
                        normalized["command"] = [sys.executable, "-m", "pytest", *pytest_args]
                        normalized["execution_status"] = "PENDING"
            elif capability_id == "RUN_PYTHON_SNIPPET":
                code = arguments.get("code")
                safe_command, reason = _pure_python_snippet(code)
                if safe_command is None:
                    errors.append(_plan_error("UNSAFE_COMMAND", index, reason or "snippet is not permitted"))
                    normalized["execution_status"] = "INVALID"
                else:
                    normalized["arguments"] = {"code": code}
                    normalized["command"] = safe_command
                    normalized["execution_status"] = "PENDING"
            else:
                errors.append(_plan_error("UNSUPPORTED_CAPABILITY", index, "capability has no executor implementation"))
                normalized["execution_status"] = "INVALID"
        items.append(normalized)
    return items, errors


def _bounded_file(root: Path, relative_path: str) -> tuple[Path | None, str | None]:
    try:
        candidate = (root / relative_path).resolve()
        workspace = root.resolve()
    except OSError as exc:
        return None, str(exc)
    if candidate != workspace and workspace not in candidate.parents:
        return None, "path escapes configured workspace root"
    if not candidate.is_file():
        return None, "file does not exist"
    return candidate, None


def _execute_structured(item: dict[str, Any], root: Path) -> dict[str, Any]:
    capability_id = item.get("capability_id")
    arguments = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
    started = time.monotonic()
    if capability_id in {"READ_FILE", "STATIC_INSPECT"}:
        path, reason = _bounded_file(root, str(arguments.get("path") or ""))
        if path is None:
            return {"status": "EXECUTION_ERROR", "exit_code": None, "stdout": "", "stderr": reason or "file read failed", "duration_ms": round((time.monotonic() - started) * 1000, 3)}
        try:
            max_bytes = min(int(arguments.get("max_bytes") or MAX_READ_BYTES), MAX_READ_BYTES)
            if max_bytes <= 0:
                raise ValueError("max_bytes must be positive")
            content = path.read_bytes()[:max_bytes].decode("utf-8", errors="replace")
            required = arguments.get("contains")
            required_values = [required] if isinstance(required, str) else list(required or [])
            missing = [value for value in required_values if not isinstance(value, str) or value not in content]
            status = "PASS" if not missing else "FAIL"
            stderr = "" if not missing else "missing required text: " + ", ".join(str(value) for value in missing)
            return {"status": status, "exit_code": 0 if status == "PASS" else 1, "stdout": content[-MAX_OUTPUT_CHARS:], "stderr": stderr, "duration_ms": round((time.monotonic() - started) * 1000, 3)}
        except (OSError, ValueError) as exc:
            return {"status": "EXECUTION_ERROR", "exit_code": None, "stdout": "", "stderr": str(exc)[-MAX_OUTPUT_CHARS:], "duration_ms": round((time.monotonic() - started) * 1000, 3)}

    command = list(item.get("command") or [])
    try:
        env = dict(os.environ)
        env.update({"PYTHONNOUSERSITE": "1", "AGENT_WORKFLOW_REVIEWER_VERIFICATION": "1"})
        completed = subprocess.run(
            command,
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=MAX_COMMAND_SECONDS,
            check=False,
            shell=False,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {
            "status": "PASS" if completed.returncode == 0 else "FAIL",
            "exit_code": completed.returncode,
            "stdout": completed.stdout[-MAX_OUTPUT_CHARS:],
            "stderr": completed.stderr[-MAX_OUTPUT_CHARS:],
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "status": "TIMEOUT",
            "exit_code": None,
            "stdout": str(exc.stdout or "")[-MAX_OUTPUT_CHARS:],
            "stderr": str(exc.stderr or "")[-MAX_OUTPUT_CHARS:],
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
        }
    except OSError as exc:
        return {
            "status": "EXECUTION_ERROR",
            "exit_code": None,
            "stdout": "",
            "stderr": str(exc)[-MAX_OUTPUT_CHARS:],
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
        }


def execute_reviewer_verification(
    *,
    task_id: str,
    reviewer_invocation_id: str,
    revision_round: int,
    attempt_id: str,
    workspace_root: str | Path,
    verification_plan: Any,
) -> dict[str, Any]:
    """Execute a Reviewer plan and return durable, current-round evidence."""

    started = time.monotonic()
    root = Path(workspace_root)
    errors: list[str] = []
    workspace_reason = _workspace_error(root)
    if workspace_reason:
        errors.append(workspace_reason)
    items, plan_errors = _normalize_plan(verification_plan)
    before = _snapshot(root) if not errors and not plan_errors else {}
    executions: list[dict[str, Any]] = []
    if not errors and not plan_errors:
        for item in items:
            if item["execution_status"] == "STATIC_EVIDENCE":
                executions.append({**item, "status": "PASS", "exit_code": None, "duration_ms": 0})
                continue
            executions.append({**item, **_execute_structured(item, root)})
    after = _snapshot(root) if not errors and not plan_errors else before
    changed_files = sorted(set(before) | set(after))
    changed_files = [path for path in changed_files if before.get(path) != after.get(path)]
    if changed_files:
        errors.append("reviewer_verification_modified_target_workspace")
    if any(item.get("status") != "PASS" for item in executions):
        errors.append("independent_verification_execution_failed")
    if plan_errors:
        errors.append("verification_plan_invalid")
    failure_kind = ""
    if plan_errors:
        failure_kind = "VERIFICATION_PLAN_INVALID"
    elif errors:
        failure_kind = "IMPLEMENTATION_VERIFICATION_FAILED"
    return {
        "schema": VERIFICATION_RESULT_SCHEMA,
        "plan_schema": VERIFICATION_PLAN_SCHEMA,
        "capability_manifest_schema": VERIFICATION_CAPABILITY_MANIFEST_SCHEMA,
        "capability_manifest_version": VERIFICATION_CAPABILITY_MANIFEST_VERSION,
        "capability_manifest_hash": verification_capability_manifest_hash(),
        "verification_id": f"verification-{uuid_fragment(task_id, reviewer_invocation_id, revision_round)}",
        "task_id": task_id,
        "reviewer_invocation_id": reviewer_invocation_id,
        "revision_round": revision_round,
        "attempt_id": attempt_id,
        "workspace_root": str(root.resolve()) if root.exists() else str(root),
        "plan_hash": _sha(items),
        "plan_validation_status": "INVALID" if plan_errors else "VALID",
        "plan_errors": plan_errors,
        "allowed_capability_ids": verification_capability_ids(),
        "items": executions,
        "execution_status": "PLAN_INVALID" if plan_errors else ("PASS" if not errors else "FAIL"),
        "failure_kind": failure_kind,
        "errors": list(dict.fromkeys(errors)),
        "changed_files": changed_files,
        "workspace_write_performed": bool(changed_files),
        "started_at_monotonic": started,
        "duration_ms": round((time.monotonic() - started) * 1000, 3),
        "evidence_source": "controlled_subprocess_result",
    }


def uuid_fragment(task_id: str, invocation_id: str, revision_round: int) -> str:
    return _sha({"task_id": task_id, "invocation_id": invocation_id, "round": revision_round})[:16]


def verification_gate(
    result: Any,
    *,
    task_id: str,
    revision_round: int,
    attempt_id: str,
) -> dict[str, Any]:
    """Fail closed unless evidence is real and bound to this loop attempt."""

    if not isinstance(result, dict):
        return {"passed": False, "reason": "verification_result_missing"}
    required = {"schema", "verification_id", "task_id", "revision_round", "attempt_id", "items", "execution_status"}
    missing = sorted(required - set(result))
    reasons = [f"missing_{key}" for key in missing]
    if result.get("schema") != VERIFICATION_RESULT_SCHEMA:
        reasons.append("verification_schema_invalid")
    if result.get("task_id") != task_id:
        reasons.append("verification_task_mismatch")
    if int(result.get("revision_round") or 0) != int(revision_round):
        reasons.append("verification_round_mismatch")
    if result.get("attempt_id") != attempt_id:
        reasons.append("verification_attempt_mismatch")
    if result.get("capability_manifest_schema") != VERIFICATION_CAPABILITY_MANIFEST_SCHEMA:
        reasons.append("verification_capability_manifest_invalid")
    if result.get("capability_manifest_hash") != verification_capability_manifest_hash():
        reasons.append("verification_capability_manifest_mismatch")
    if result.get("plan_validation_status") != "VALID":
        reasons.append("verification_plan_invalid")
    items = result.get("items") if isinstance(result.get("items"), list) else []
    if not items:
        reasons.append("verification_items_missing")
    if result.get("execution_status") != "PASS":
        reasons.append("verification_execution_not_passed")
    for item in items:
        if not isinstance(item, dict) or item.get("status") != "PASS":
            reasons.append("verification_item_not_passed")
            break
        if not item.get("capability_id") and str(item.get("verification_type") or "").upper() != "NOT_RUNTIME_VERIFIABLE":
            reasons.append("verification_capability_missing")
            break
        if str(item.get("verification_type") or "").upper() != "NOT_RUNTIME_VERIFIABLE" and not item.get("exit_code") == 0:
            reasons.append("runtime_result_missing_or_nonzero")
            break
    if result.get("workspace_write_performed"):
        reasons.append("reviewer_target_write_detected")
    reasons.extend(str(item) for item in (result.get("errors") or []))
    reasons = list(dict.fromkeys(reasons))
    return {
        "passed": not reasons,
        "verification_id": result.get("verification_id"),
        "task_id": result.get("task_id"),
        "revision_round": result.get("revision_round"),
        "attempt_id": result.get("attempt_id"),
        "reasons": reasons,
        "evidence": "controlled_subprocess_result" if not reasons else "verification artifact rejected",
    }
