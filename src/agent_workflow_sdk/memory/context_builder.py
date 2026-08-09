from __future__ import annotations

import re
from typing import Any

from agent_workflow_sdk.backends import (
    backend_selection_for_stage,
)
from agent_workflow_sdk.core.models import Artifact, ContextMemory, ContextPackage, TaskSession
from agent_workflow_sdk.core.roles import get_default_role
from agent_workflow_sdk.memory.artifact_store import FileArtifactStore


class ContextBuilder:
    def __init__(self, artifact_store: FileArtifactStore) -> None:
        self.artifact_store = artifact_store

    def build(
        self,
        task: TaskSession,
        stage_id: str,
        stage_config: dict[str, Any],
    ) -> ContextPackage:
        inputs = list(stage_config.get("inputs", []))
        artifacts = [
            self.artifact_store.read_artifact(task.task_id, artifact_id)
            for artifact_id in inputs
        ]
        role = stage_config.get("role", "agent")
        runner = stage_config["runner"]
        role_definition = get_default_role(role)
        context_memory = self._build_context_memory(task, artifacts)
        selection = backend_selection_for_stage(
            role,
            runner,
            backend=stage_config.get("backend"),
            model=stage_config.get("model"),
        )
        return ContextPackage(
            task_id=task.task_id,
            stage_id=stage_id,
            role=role,
            runner=runner,
            skill=stage_config.get("skill"),
            sandbox=stage_config.get("sandbox", "read_only"),
            input_artifacts=artifacts,
            expected_outputs=list(stage_config.get("outputs", [])),
            allowed_artifact_schemas=list(
                stage_config.get("allowed_artifact_schemas", [])
            ),
            requires_approval=bool(stage_config.get("requires_approval", False)),
            requires_browser=bool(stage_config.get("requires_browser", False)),
            requires_external_api=bool(stage_config.get("requires_external_api", False)),
            backend=selection.backend,
            backend_role=stage_config.get("backend_role")
            or selection.backend_role,
            backend_input_policy=stage_config.get(
                "backend_input_policy",
                selection.backend_input_policy,
            ),
            backend_capabilities_required=list(
                stage_config.get(
                    "backend_capabilities_required",
                    selection.backend_capabilities_required,
                )
            ),
            model=selection.model,
            role_allowed_actions=(
                list(role_definition.allowed_actions) if role_definition else []
            ),
            role_forbidden_actions=(
                list(role_definition.forbidden_actions) if role_definition else []
            ),
            context_memory=context_memory,
            metadata={
                "artifact_store_root": str(self.artifact_store.root),
                "inputs": inputs,
                "context_memory": context_memory.to_dict(),
                "task": self._safe_task_metadata(task.metadata),
                "stage": {
                    key: value
                    for key, value in stage_config.items()
                    if key not in {"inputs", "outputs", "on"}
                },
            },
        )

    def _build_context_memory(
        self, task: TaskSession, artifacts: list[Artifact]
    ) -> ContextMemory:
        memory = ContextMemory(
            upstream_artifact_refs=[
                {
                    "artifact_id": artifact.artifact_id,
                    "stage_id": artifact.stage_id,
                    "name": artifact.name,
                    "kind": artifact.kind,
                    "schema": artifact.schema,
                }
                for artifact in artifacts
            ],
            safety_constraints=[
                "Do not include raw source content.",
                "Do not include tokens, cookies, credentials, or authentication material.",
                "Do not include full logs.",
                "Do not include absolute local paths.",
            ],
        )

        task_memory = task.metadata.get("context_memory", {})
        if isinstance(task_memory, dict):
            memory.blocker = self._safe_text(task_memory.get("blocker", ""))
            memory.resume_point = self._safe_text(task_memory.get("resume_point", ""))
        task_memory_pack = task.metadata.get("memory_pack", {})
        if isinstance(task_memory_pack, dict):
            memory.memory_pack = self._safe_memory_pack(task_memory_pack)
        task_skill_pack = task.metadata.get("skill_pack", {})
        if isinstance(task_skill_pack, dict):
            memory.skill_pack = self._safe_skill_pack(task_skill_pack)

        for artifact in artifacts:
            content = artifact.content if isinstance(artifact.content, dict) else {}
            memory.requirement_summary = memory.requirement_summary or self._safe_text(
                content.get("summary", "")
                or content.get("requirement_summary", "")
                or content.get("description", "")
            )
            memory.constraints.extend(self._safe_string_list(content.get("constraints")))
            memory.target_files.extend(self._safe_path_list(content.get("target_files")))
            memory.feature_keywords.extend(
                self._safe_string_list(content.get("feature_keywords"))
            )
            memory.must_inspect_paths.extend(
                self._safe_path_list(content.get("must_inspect_paths"))
            )
            if not memory.blocker:
                memory.blocker = self._safe_text(
                    content.get("reason", "") or content.get("blocker", "")
                )
            if not memory.resume_point:
                memory.resume_point = self._safe_text(content.get("resume_point", ""))
            if not memory.memory_pack and isinstance(content.get("memory_pack"), dict):
                memory.memory_pack = self._safe_memory_pack(content["memory_pack"])
            if not memory.skill_pack and isinstance(content.get("skill_pack"), dict):
                memory.skill_pack = self._safe_skill_pack(content["skill_pack"])
            self._merge_manifest(memory, content)

        memory.constraints = self._dedupe(memory.constraints)
        memory.target_files = self._dedupe(memory.target_files)
        memory.feature_keywords = self._dedupe(memory.feature_keywords)
        memory.must_inspect_paths = self._dedupe(memory.must_inspect_paths)
        memory.metadata = {
            "source": "task-local-context-builder",
            "artifact_count": len(artifacts),
            "safe_summary_only": True,
        }
        return memory

    def _merge_manifest(self, memory: ContextMemory, content: dict[str, Any]) -> None:
        workspace_manifest = content.get("workspace_manifest")
        if isinstance(workspace_manifest, dict) and not memory.workspace_manifest:
            memory.workspace_manifest = self._safe_mapping(workspace_manifest)
        for key in ("target_manifest", "priority_targets"):
            value = content.get(key)
            if not isinstance(value, list):
                continue
            memory.target_manifest.extend(
                self._safe_mapping(item) for item in value if isinstance(item, dict)
            )

    @classmethod
    def _safe_mapping(cls, value: dict[str, Any]) -> dict[str, Any]:
        allowed_keys = {
            "path",
            "required",
            "exists",
            "readable",
            "kind",
            "line_count",
            "size_bytes",
            "digest",
            "feature_keyword_hits",
            "sample_files",
            "cwd_label",
            "source_id",
            "target_id",
            "relation",
            "weight",
            "source_memory_id",
            "title",
            "summary",
            "keywords",
            "status",
        }
        safe: dict[str, Any] = {}
        for key, item in value.items():
            if key not in allowed_keys:
                continue
            if key in {"path"}:
                safe[key] = cls._safe_path(str(item))
            elif key == "sample_files" and isinstance(item, list):
                safe[key] = cls._safe_path_list(item)
            elif key == "feature_keyword_hits" and isinstance(item, dict):
                safe[key] = {
                    cls._safe_text(name, max_length=80): bool(hit)
                    for name, hit in item.items()
                    if isinstance(name, str)
                }
            elif isinstance(item, (str, int, float, bool)) or item is None:
                safe[key] = cls._safe_text(item) if isinstance(item, str) else item
        return safe

    @classmethod
    def _safe_memory_pack(cls, value: dict[str, Any]) -> dict[str, Any]:
        safe: dict[str, Any] = {}
        for key in (
            "pack_id",
            "token_budget",
            "estimated_tokens",
            "safety_boundaries",
            "items",
            "graph_edges",
            "skill_candidates",
        ):
            item = value.get(key)
            if key in {"pack_id"} and isinstance(item, str):
                safe[key] = cls._safe_text(item, max_length=120)
            elif key in {"token_budget", "estimated_tokens"} and isinstance(item, int):
                safe[key] = item
            elif key == "safety_boundaries" and isinstance(item, list):
                safe[key] = cls._safe_string_list(item)
            elif key == "items" and isinstance(item, list):
                safe[key] = [
                    {
                        "memory_id": cls._safe_text(entry.get("memory_id", ""), max_length=120),
                        "memory_type": cls._safe_text(entry.get("memory_type", ""), max_length=80),
                        "scope": cls._safe_text(entry.get("scope", ""), max_length=120),
                        "summary": cls._safe_text(entry.get("summary", ""), max_length=500),
                        "keywords": cls._safe_string_list(entry.get("keywords", [])),
                    }
                    for entry in item
                    if isinstance(entry, dict)
                ]
            elif key in {"graph_edges", "skill_candidates"} and isinstance(item, list):
                safe[key] = [
                    cls._safe_mapping(entry)
                    for entry in item
                    if isinstance(entry, dict)
                ]
        return safe

    @classmethod
    def _safe_skill_pack(cls, value: dict[str, Any]) -> dict[str, Any]:
        safe: dict[str, Any] = {}
        for key in (
            "pack_id",
            "estimated_context",
            "context_budget",
            "safety_boundaries",
            "skills",
        ):
            item = value.get(key)
            if key == "pack_id" and isinstance(item, str):
                safe[key] = cls._safe_text(item, max_length=120)
            elif key in {"estimated_context", "context_budget"} and isinstance(item, int):
                safe[key] = item
            elif key == "safety_boundaries" and isinstance(item, list):
                safe[key] = cls._safe_string_list(item)
            elif key == "skills" and isinstance(item, list):
                safe[key] = [
                    {
                        "skill_id": cls._safe_text(entry.get("skill_id", ""), max_length=120),
                        "version": cls._safe_text(entry.get("version", ""), max_length=40),
                        "title": cls._safe_text(entry.get("title", ""), max_length=120),
                        "summary": cls._safe_text(entry.get("summary", ""), max_length=500),
                        "trigger_terms": cls._safe_string_list(entry.get("trigger_terms", [])),
                        "safety_level": cls._safe_text(entry.get("safety_level", ""), max_length=80),
                    }
                    for entry in item
                    if isinstance(entry, dict)
                ]
        return safe

    @classmethod
    def _safe_task_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        safe: dict[str, Any] = {}
        for key in (
            "approval_decision",
            "dogfood_file",
            "append_text",
            "cleanup_mode",
            "requirement_summary",
            "run_negative_probe",
            "negative_only",
            "validation_command",
        ):
            item = value.get(key)
            if isinstance(item, str):
                safe[key] = cls._safe_text(item, max_length=1000)
        for key in ("run_root", "workspace_root", "scheduler_child_process_registry"):
            item = value.get(key)
            if isinstance(item, str):
                safe[key] = item
        owner_pid = value.get("scheduler_owner_pid")
        if isinstance(owner_pid, int):
            safe["scheduler_owner_pid"] = owner_pid
        approval = value.get("approval")
        if isinstance(approval, dict):
            decision = approval.get("decision")
            if isinstance(decision, str):
                safe["approval_decision"] = cls._safe_text(decision, max_length=80)
        scheduler_claim = value.get("scheduler_claim")
        if isinstance(scheduler_claim, dict):
            safe["scheduler_claim"] = {
                key: item
                for key, item in scheduler_claim.items()
                if key
                in {
                    "worker_id",
                    "lease_owner",
                    "worker_instance_id",
                    "attempt_id",
                    "lease_generation",
                    "queue_generation",
                    "attempt",
                    "claimed_at",
                }
                and isinstance(item, (str, int, float, bool))
            }
        scheduler_resume = value.get("scheduler_resume")
        if isinstance(scheduler_resume, dict):
            safe["scheduler_resume"] = {
                key: item
                for key, item in scheduler_resume.items()
                if key
                in {
                    "new_approval_artifact",
                    "new_approval_artifact_schema",
                    "new_approval_artifact_content_sha256",
                    "new_authorization_artifact",
                    "new_authorization_artifact_schema",
                    "new_authorization_artifact_content_sha256",
                    "revalidation_artifact",
                    "revalidation_artifact_schema",
                    "revalidation_artifact_content_sha256",
                    "integration_workspace",
                    "integration_output_file",
                    "allow_integration_after_new_approval",
                }
                and isinstance(item, (str, int, float, bool))
            }
        return safe

    @staticmethod
    def _safe_string_list(value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [
            ContextBuilder._safe_text(item)
            for item in value
            if isinstance(item, str) and item.strip()
        ]

    @staticmethod
    def _safe_path_list(value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [
            ContextBuilder._safe_path(item)
            for item in value
            if isinstance(item, str) and item.strip()
        ]

    @staticmethod
    def _safe_text(value: Any, *, max_length: int = 500) -> str:
        if not isinstance(value, str):
            return ""
        text = value.strip()
        text = re.sub(r"[A-Za-z]:[\\/][^\s,;]+", "<redacted-path>", text)
        text = re.sub(r"(?i)(api[_-]?key|token|cookie|authorization|password|secret|localstorage)\s*[:=]\s*\S+", r"\1=<redacted>", text)
        if len(text) > max_length:
            return text[:max_length].rstrip() + "..."
        return text

    @staticmethod
    def _safe_path(value: str) -> str:
        path = value.strip().replace("\\", "/")
        if re.match(r"^[A-Za-z]:/", path) or path.startswith("/"):
            return "<redacted-path>"
        return path

    @staticmethod
    def _dedupe(values: list[str]) -> list[str]:
        return list(dict.fromkeys(item for item in values if item))
