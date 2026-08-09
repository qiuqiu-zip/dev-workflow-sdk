from __future__ import annotations

import importlib
import inspect
import json
import hashlib
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from agent_workflow_sdk.core.errors import RunnerExecutionError
from agent_workflow_sdk.core.models import ContextPackage


@dataclass(frozen=True)
class _TargetProbePath:
    path: str
    required: bool
    feature_keywords: list[str]


class CodexPythonSdkExecutor:
    """Lazy optional adapter for a future Codex-native handoff surface."""

    _BASE_INSTRUCTIONS = (
        "Run only a read-only investigation for this Agent Workflow Control Plane stage. "
        "You may inspect workspace files and use bounded read-only local "
        "inspection commands when needed to understand the readable cwd and "
        "repository context. Do not modify files, use a browser, or request "
        "workspace-write access. Return only the requested JSON investigation "
        "result."
    )

    def __init__(
        self,
        sandbox: str = "read_only",
        model: str | None = None,
        *,
        reasoning_effort: str | None = None,
        base_instructions: str | None = None,
        thread_config: dict[str, object] | None = None,
        codex_config_overrides: dict[str, object] | None = None,
        codex_env: dict[str, str] | None = None,
        codex_process_cwd: str | Path | None = None,
        diagnostic_callback: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        if sandbox not in {"read_only", "workspace_write"}:
            raise ValueError(
                "CodexPythonSdkExecutor supports read_only and workspace_write sandboxes"
            )
        self.sandbox = sandbox
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.base_instructions = base_instructions or self._BASE_INSTRUCTIONS
        self.thread_config = dict(thread_config or {})
        self.codex_config_overrides = dict(codex_config_overrides or {})
        self.codex_env = dict(codex_env or {})
        self.codex_process_cwd = (
            None if codex_process_cwd is None else str(codex_process_cwd)
        )
        self.diagnostic_callback = diagnostic_callback
        self.last_diagnostics: dict[str, Any] = {}

    def _diagnostic(self, event: str, **values: Any) -> None:
        self.last_diagnostics.update(values)
        if self.diagnostic_callback is not None:
            self.diagnostic_callback(event, dict(self.last_diagnostics))

    def __call__(self, prompt: str, context: ContextPackage) -> str:
        started = time.monotonic()
        self.last_diagnostics = self._base_diagnostics()
        probe = self._workspace_probe(context)
        preflight = self._target_manifest_preflight(probe)
        if preflight is not None:
            self.last_diagnostics.update(
                {
                    "final_status": "target_preflight_failed",
                    "duration_seconds": round(time.monotonic() - started, 3),
                }
            )
            return json.dumps(preflight, ensure_ascii=False)

        self._diagnostic("sdk_client_create_started", sdk_client_create_started=True)
        module = self._load_sdk()
        client = self._create_client(module)
        self._diagnostic("sdk_client_create_completed", sdk_client_created=True)
        try:
            self._diagnostic("thread_start_started", thread_start_attempted=True)
            thread = self._start_thread(client, module)
            self._diagnostic(
                "thread_start_completed",
                thread_started=True,
                thread_id=str(getattr(thread, "id", "") or ""),
            )
            self._diagnostic(
                "turn_start_started",
                turn_started=True,
                start_at=datetime.now(timezone.utc).isoformat(),
            )
            result = self._run_thread(
                client,
                thread,
                self._augment_prompt_with_workspace_probe(prompt, context, probe),
                module,
            )
            self._diagnostic(
                "turn_completed",
                provider_event_received=True,
                first_provider_event_at=datetime.now(timezone.utc).isoformat(),
                model_output_received=True,
                turn_completed=True,
                turn_id=str(getattr(result, "id", "") or ""),
            )
            self.last_diagnostics.update(self._provider_metadata_from_runtime(thread, result))
        except RunnerExecutionError:
            raise
        except Exception as exc:
            detail = str(exc).strip()
            suffix = f": {detail}" if detail else "."
            self.last_diagnostics.update(
                {
                    "turn_failed": True,
                    "final_status": "failed",
                    "error_type": type(exc).__name__,
                    "error_summary": detail[:500],
                    "duration_seconds": round(time.monotonic() - started, 3),
                }
            )
            raise RunnerExecutionError(
                f"openai_codex execution failed with {type(exc).__name__}{suffix}"
            ) from exc
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()
                self.last_diagnostics["child_process_cleanup"] = True

        final_response = self._extract_final_response(result)
        if not final_response:
            self.last_diagnostics.update(
                {
                    "final_status": "empty_response",
                    "duration_seconds": round(time.monotonic() - started, 3),
                }
            )
            raise RunnerExecutionError(
                "openai_codex returned an empty final response."
            )
        self.last_diagnostics.update(
            {
                "sdk_call_succeeded": True,
                "final_status": "succeeded",
                "end_at": datetime.now(timezone.utc).isoformat(),
                "duration_seconds": round(time.monotonic() - started, 3),
            }
        )
        return final_response

    @staticmethod
    def _provider_metadata_from_runtime(thread: Any, result: Any) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "actual_model": "",
            "provider_actual_model_field_path": "",
            "provider_trace_path": "",
            "provider_trace_sha256": "",
        }
        turn_id = str(getattr(result, "id", "") or "")
        try:
            thread_read = thread.read(include_turns=True)
        except Exception as exc:
            metadata["provider_trace_read_error"] = f"{type(exc).__name__}: {exc}"
            return metadata
        thread_obj = getattr(thread_read, "thread", None)
        session_path = str(getattr(thread_obj, "path", "") or "")
        metadata["provider_trace_path"] = session_path
        session_file = Path(session_path) if session_path else None
        if not session_file or not session_file.exists():
            metadata["provider_trace_read_error"] = "runtime session path missing"
            return metadata
        text = session_file.read_text(encoding="utf-8", errors="replace")
        metadata["provider_trace_sha256"] = hashlib.sha256(
            text.encode("utf-8", errors="replace")
        ).hexdigest()
        for line_no, line in enumerate(text.splitlines(), start=1):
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
            model = payload.get("model")
            if isinstance(model, str) and model:
                metadata["actual_model"] = model
                metadata["provider_actual_model_field_path"] = (
                    f"{session_file}:line {line_no}:{event_type}.payload.model"
                )
                break
        return metadata

    def _base_diagnostics(self) -> dict[str, Any]:
        return {
            "backend_selected": "codex_sdk",
            "backend_used": "codex_sdk",
            "sdk_call_attempted": True,
            "sdk_call_succeeded": False,
            "fallback_used": False,
            "fake_backend_used": False,
            "requested_model": self.model,
            "actual_model": "",
            "reasoning_effort": self.reasoning_effort,
            "base_instructions_kind": (
                "default_readonly_investigation"
                if self.base_instructions == self._BASE_INSTRUCTIONS
                else "custom"
            ),
            "enabled_tools": self._enabled_tools_summary(),
            "thread_config": dict(self.thread_config),
            "codex_config_overrides": dict(self.codex_config_overrides),
            "cwd": self._effective_cwd(),
            "sdk_client_created": False,
            "thread_started": False,
            "turn_started": False,
            "provider_event_received": False,
            "model_output_received": False,
            "turn_completed": False,
            "turn_failed": False,
            "cancellation_requested": False,
            "child_process_cleanup": False,
        }

    def _enabled_tools_summary(self) -> dict[str, object]:
        disabled = []
        for key, value in {**self.codex_config_overrides, **self.thread_config}.items():
            lowered_key = str(key).lower()
            lowered_value = str(value).lower()
            if "web_search" in lowered_key and lowered_value in {"disabled", "false", "0"}:
                disabled.append("web_search")
            if "image_generation" in lowered_key and lowered_value in {"disabled", "false", "0"}:
                disabled.append("image_generation")
        return {
            "web_search": "disabled" if "web_search" in disabled else "unspecified",
            "image_generation": (
                "disabled" if "image_generation" in disabled else "unspecified"
            ),
        }

    @staticmethod
    def _load_sdk() -> Any:
        try:
            return importlib.import_module("openai_codex")
        except ModuleNotFoundError as exc:
            if exc.name == "openai_codex":
                raise RunnerExecutionError(
                    "openai_codex is not installed. Install the optional "
                    "extra agent-workflow-control-plane[codex] before enabling the real "
                    "Codex Python SDK runner."
                ) from exc
            raise

    def _create_client(self, module: Any) -> Any:
        config = self._codex_config(module)
        for name in ("Codex", "Client", "OpenAICodex"):
            factory = getattr(module, name, None)
            if factory is not None:
                if config is None:
                    return factory()
                if not self._supports_kwarg(factory, "config"):
                    raise RunnerExecutionError(
                        "openai_codex client factory does not support config "
                        "needed for runtime configuration."
                    )
                return factory(config=config)
        raise RunnerExecutionError(
            "openai_codex does not expose a supported Codex client factory."
        )

    def _codex_config(self, module: Any) -> Any | None:
        if not self._has_runtime_config():
            return None
        config_factory = getattr(module, "CodexConfig", None)
        if config_factory is None:
            raise RunnerExecutionError(
                "openai_codex does not expose CodexConfig required for "
                "runtime configuration."
            )
        return config_factory(
            config_overrides=self._config_override_items(),
            env=self.codex_env or None,
            cwd=self.codex_process_cwd,
        )

    def _has_runtime_config(self) -> bool:
        return bool(
            self.codex_config_overrides
            or self.codex_env
            or self.codex_process_cwd
        )

    def _config_override_items(self) -> tuple[str, ...]:
        def encode(value: object) -> str:
            if isinstance(value, (bool, int, float)) or value is None:
                return json.dumps(value)
            return str(value)

        return tuple(f"{key}={encode(value)}" for key, value in self.codex_config_overrides.items())

    def _effective_cwd(self) -> str:
        return self.codex_process_cwd or str(Path.cwd())

    def _augment_prompt_with_workspace_probe(
        self,
        prompt: str,
        context: ContextPackage,
        probe: dict[str, Any] | None = None,
    ) -> str:
        if probe is None:
            probe = self._workspace_probe(context)
        if probe is None:
            return prompt
        return "\n\n".join(
            [
                prompt,
                "Deterministic Workspace Probe:",
                (
                    "The following workspace probe was generated locally in "
                    "read-only mode before the Codex handoff. Treat it as "
                    "trusted local evidence from the readable cwd and use it "
                    "when direct workspace tool access is limited. When "
                    "target_manifest.required is true, the corresponding "
                    "relative path is a mandatory inspection target."
                ),
                json.dumps(probe, ensure_ascii=False, sort_keys=True, indent=2),
            ]
        )

    def _workspace_probe(self, context: ContextPackage) -> dict[str, Any] | None:
        cwd = Path(self._effective_cwd())
        if not cwd.exists() or not cwd.is_dir():
            return None
        top_level_entries = sorted(
            child.name for child in cwd.iterdir() if child.name != ".git"
        )[:20]
        target_paths = self._target_probe_paths(context)
        target_manifest = [
            self._probe_target(
                cwd,
                target.path,
                required=target.required,
                feature_keywords=target.feature_keywords,
            )
            for target in target_paths
        ]
        priority_paths = [
            *(target.path for target in target_paths),
            "pyproject.toml",
            "README.md",
            "src/agent_workflow_sdk",
            "tests",
            "examples",
        ]
        priority_paths = list(dict.fromkeys(priority_paths))
        return {
            "cwd_label": cwd.name,
            "top_level_entries": top_level_entries,
            "target_manifest": target_manifest,
            "priority_targets": [
                self._probe_target(cwd, relative_path) for relative_path in priority_paths
            ],
        }

    @staticmethod
    def _target_probe_paths(context: ContextPackage) -> list["_TargetProbePath"]:
        paths: dict[str, _TargetProbePath] = {}
        feature_keywords: list[str] = []
        for artifact in context.input_artifacts:
            content = artifact.content if isinstance(artifact.content, dict) else {}
            value = content.get("feature_keywords")
            if not isinstance(value, list):
                continue
            feature_keywords.extend(
                item for item in value if isinstance(item, str) and item.strip()
            )
        for artifact in context.input_artifacts:
            content = artifact.content if isinstance(artifact.content, dict) else {}
            for key in ("must_inspect_paths", "target_files"):
                value = content.get(key)
                if not isinstance(value, list):
                    continue
                required = key == "must_inspect_paths"
                for item in value:
                    if not isinstance(item, str) or not item.strip():
                        continue
                    normalized = item.replace("\\", "/")
                    existing = paths.get(normalized)
                    paths[normalized] = _TargetProbePath(
                        path=normalized,
                        required=required or bool(existing and existing.required),
                        feature_keywords=feature_keywords,
                    )
        return list(paths.values())

    def _probe_target(
        self,
        cwd: Path,
        relative_path: str,
        *,
        required: bool = False,
        feature_keywords: list[str] | None = None,
    ) -> dict[str, Any]:
        target = cwd / relative_path
        payload: dict[str, Any] = {
            "path": relative_path,
            "required": required,
            "exists": target.exists(),
            "readable": False,
            "kind": "missing",
        }
        if not target.exists():
            return payload
        if target.is_dir():
            payload["kind"] = "directory"
            payload["readable"] = True
            payload["sample_files"] = self._sample_directory(target, cwd)
            return payload
        payload["kind"] = "file"
        metadata = self._preview_file(target, feature_keywords=feature_keywords or [])
        payload.update(metadata)
        return payload

    @staticmethod
    def _sample_directory(target: Path, cwd: Path) -> list[str]:
        samples: list[str] = []
        for child in sorted(target.rglob("*")):
            if not child.is_file():
                continue
            if ".git" in child.parts:
                continue
            samples.append(str(child.relative_to(cwd)).replace("\\", "/"))
            if len(samples) >= 12:
                break
        return samples

    @staticmethod
    def _preview_file(
        target: Path, *, feature_keywords: list[str] | None = None
    ) -> dict[str, Any]:
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {
                "readable": False,
                "preview": [],
                "line_count": 0,
                "size_bytes": None,
                "digest": None,
                "feature_keyword_hits": {},
            }
        keywords = list(dict.fromkeys(feature_keywords or []))
        return {
            "readable": True,
            "preview": text.splitlines()[:20],
            "line_count": len(text.splitlines()),
            "size_bytes": target.stat().st_size,
            "digest": hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest(),
            "feature_keyword_hits": {
                keyword: keyword.lower() in text.lower() for keyword in keywords
            },
        }

    @staticmethod
    def _target_manifest_preflight(probe: dict[str, Any] | None) -> dict[str, Any] | None:
        if not probe:
            return None
        failures = [
            item
            for item in probe.get("target_manifest", [])
            if item.get("required")
            and (not item.get("exists") or not item.get("readable"))
        ]
        if not failures:
            return None
        return {
            "files": [],
            "findings": [
                {
                    "summary": "Required target preflight failed before Codex handoff.",
                    "target_manifest": failures,
                }
            ],
            "target_preflight_status": "failed",
            "target_manifest": probe.get("target_manifest", []),
            "unknowns": ["One or more required targets were missing or unreadable."],
        }

    def _start_thread(self, client: Any, module: Any) -> Any:
        kwargs = {
            "approval_mode": self._approval_mode(module),
            "base_instructions": self.base_instructions,
            "config": self.thread_config or None,
            "cwd": self._effective_cwd(),
            "model": self.model,
            "sandbox": self._sandbox(module),
        }
        if hasattr(client, "thread_start"):
            return self._call_with_supported_kwargs(
                client.thread_start,
                kwargs,
                required_kwargs=("model",),
            )
        threads = getattr(client, "threads", None)
        if threads is not None:
            if hasattr(threads, "start"):
                return self._call_with_supported_kwargs(
                    threads.start,
                    kwargs,
                    required_kwargs=("model",),
                )
            if hasattr(threads, "create"):
                return self._call_with_supported_kwargs(
                    threads.create,
                    kwargs,
                    required_kwargs=("model",),
                )
        raise RunnerExecutionError(
            "openai_codex client does not expose a supported thread start API."
        )

    def _run_thread(
        self,
        client: Any,
        thread: Any,
        prompt: str,
        module: Any,
    ) -> Any:
        kwargs = {
            "approval_mode": self._approval_mode(module),
            "cwd": self._effective_cwd(),
            "effort": self.reasoning_effort,
            "model": self.model,
            "sandbox": self._sandbox(module),
        }
        if hasattr(thread, "run"):
            return self._call_with_supported_kwargs(
                thread.run,
                kwargs,
                prompt,
                required_kwargs=("model",),
            )
        if hasattr(client, "thread_run"):
            return self._call_with_supported_kwargs(
                client.thread_run,
                kwargs,
                thread,
                prompt,
                required_kwargs=("model",),
            )
        runs = getattr(client, "runs", None)
        if runs is not None and hasattr(runs, "create"):
            return self._call_with_supported_kwargs(
                runs.create,
                {"thread": thread, "prompt": prompt, **kwargs},
                required_kwargs=("model",),
            )
        raise RunnerExecutionError(
            "openai_codex client does not expose a supported thread run API."
        )

    def _sandbox(self, module: Any) -> Any:
        sandbox = getattr(getattr(module, "Sandbox", None), self.sandbox, None)
        return sandbox if sandbox is not None else self.sandbox

    @staticmethod
    def _approval_mode(module: Any) -> Any:
        approval_mode = getattr(getattr(module, "ApprovalMode", None), "deny_all", None)
        return approval_mode

    @staticmethod
    def _call_with_supported_kwargs(
        func: Any,
        kwargs: dict[str, Any],
        *args: Any,
        required_kwargs: tuple[str, ...] = (),
    ) -> Any:
        for key in required_kwargs:
            if kwargs.get(key) is not None and not CodexPythonSdkExecutor._supports_kwarg(
                func,
                key,
            ):
                raise RunnerExecutionError(
                    f"openai_codex API does not support explicit {key} parameter."
                )
        supported = CodexPythonSdkExecutor._supported_kwargs(func, kwargs)
        return func(*args, **supported)

    @staticmethod
    def _supports_kwarg(func: Any, key: str) -> bool:
        try:
            signature = inspect.signature(func)
        except (TypeError, ValueError):
            return True
        if any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        ):
            return True
        return key in signature.parameters

    @staticmethod
    def _supported_kwargs(func: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
        try:
            signature = inspect.signature(func)
        except (TypeError, ValueError):
            return {key: value for key, value in kwargs.items() if value is not None}
        if any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        ):
            return {key: value for key, value in kwargs.items() if value is not None}
        return {
            key: value
            for key, value in kwargs.items()
            if value is not None and key in signature.parameters
        }

    @staticmethod
    def _extract_final_response(result: Any) -> str:
        if isinstance(result, str):
            return result.strip()
        if isinstance(result, dict):
            for key in ("final_response", "output_text", "text"):
                value = result.get(key)
                if isinstance(value, str):
                    return value.strip()
            return ""
        for attr in ("final_response", "output_text", "text"):
            value = getattr(result, attr, None)
            if isinstance(value, str):
                return value.strip()
        return ""
