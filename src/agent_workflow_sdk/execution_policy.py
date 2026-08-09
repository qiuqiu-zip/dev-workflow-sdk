from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse


SAFE_PROFILE_IDS = {"common-park", "common_park", "sdk-fixture", "sdk_fixture", "fixture"}
PROTECTED_PROFILE_MARKERS = ("rtms", "tms", "cstar-rtms-web")


@dataclass(slots=True)
class SafeProjectPolicy:
    project_id: str
    project_name: str = ""
    project_kind: str = ""
    workspace_root: str = ""
    execution_mode: str = "readonly"
    safe_execution_enabled: bool = False
    allowed_read_paths: list[str] = field(default_factory=list)
    allowed_write_paths: list[str] = field(default_factory=list)
    forbidden_paths: list[str] = field(default_factory=list)
    default_forbidden_write_paths: list[str] = field(default_factory=list)
    approval_policy: str = "human_approval_required"
    validation_requirements: list[str] = field(default_factory=list)
    validation_policy_draft: dict[str, Any] = field(default_factory=dict)
    rollback_guidance: list[str] = field(default_factory=list)
    readonly_fallback: str = "return_blocker"
    profile_source: str = "default"
    workspace_root_validation: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "project_name": self.project_name,
            "project_kind": self.project_kind,
            "workspace_root": self.workspace_root,
            "execution_mode": self.execution_mode,
            "safe_execution_enabled": self.safe_execution_enabled,
            "allowed_read_paths": list(self.allowed_read_paths),
            "allowed_write_paths": list(self.allowed_write_paths),
            "forbidden_paths": list(self.forbidden_paths),
            "default_forbidden_write_paths": list(self.default_forbidden_write_paths),
            "approval_policy": self.approval_policy,
            "validation_requirements": list(self.validation_requirements),
            "validation_policy_draft": dict(self.validation_policy_draft),
            "rollback_guidance": list(self.rollback_guidance),
            "readonly_fallback": self.readonly_fallback,
            "profile_source": self.profile_source,
            "workspace_root_validation": dict(self.workspace_root_validation),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SafeProjectPolicy":
        return cls(
            project_id=str(data.get("project_id", "")),
            project_name=str(data.get("project_name", "")),
            project_kind=str(data.get("project_kind", "")),
            workspace_root=str(data.get("workspace_root", "")),
            execution_mode=str(data.get("execution_mode", "readonly")),
            safe_execution_enabled=bool(data.get("safe_execution_enabled", False)),
            allowed_read_paths=_path_list(data.get("allowed_read_paths")),
            allowed_write_paths=_path_list(data.get("allowed_write_paths")),
            forbidden_paths=_path_list(data.get("forbidden_paths")),
            default_forbidden_write_paths=_path_list(
                data.get("default_forbidden_write_paths")
            ),
            approval_policy=str(data.get("approval_policy", "human_approval_required")),
            validation_requirements=_string_list(data.get("validation_requirements")),
            validation_policy_draft=(
                dict(data.get("validation_policy_draft", {}))
                if isinstance(data.get("validation_policy_draft"), dict)
                else {}
            ),
            rollback_guidance=_string_list(data.get("rollback_guidance")),
            readonly_fallback=str(data.get("readonly_fallback", "return_blocker")),
            profile_source=str(data.get("profile_source", "default")),
            workspace_root_validation=(
                dict(data.get("workspace_root_validation", {}))
                if isinstance(data.get("workspace_root_validation"), dict)
                else {}
            ),
        )


@dataclass(slots=True)
class PolicyDecision:
    allowed: bool
    blocker: str = ""
    resume_point: str = ""
    reason: str = ""
    policy: SafeProjectPolicy | None = None
    checked_paths: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "blocker": self.blocker,
            "resume_point": self.resume_point,
            "reason": self.reason,
            "policy": self.policy.to_dict() if self.policy else {},
            "checked_paths": list(self.checked_paths),
        }


def default_policy_for_profile(
    project_profile: str,
    *,
    workspace_profile: str = "",
    workspace_root: str = "",
    project_kind_override: str = "",
) -> SafeProjectPolicy:
    project = (project_profile or "").strip()
    profile = (workspace_profile or project_profile or "").strip()
    profile_key = profile.lower()
    project_key = project.lower()
    detection_key = f"{project_key} {profile_key}".strip()
    if project_key in SAFE_PROFILE_IDS or profile_key in SAFE_PROFILE_IDS:
        root_validation = build_workspace_root_validation(
            workspace_root,
            project_kind="fixture",
            project_id=project_key or profile_key,
        )
        return SafeProjectPolicy(
            project_id=project_key or profile_key,
            project_name=project or profile or "common-park",
            project_kind="fixture",
            workspace_root=workspace_root,
            execution_mode="fake",
            safe_execution_enabled=True,
            allowed_read_paths=["./"],
            allowed_write_paths=[
                "sandbox/",
                "fixtures/",
                "common-park/",
                "src/crawler_platform/",
                "docs/",
            ],
            forbidden_paths=[
                ".git/",
                ".env",
                "secrets/",
                "rtms-order-service/",
                "cstar-rtms-web/",
            ],
            default_forbidden_write_paths=[
                ".git/",
                ".env",
                "secrets/",
                "production/",
            ],
            validation_requirements=["local_validation", "flow_validation"],
            validation_policy_draft={
                "required_checks": ["local_validation", "flow_validation"],
                "real_business_write": False,
            },
            rollback_guidance=[
                "Keep fixture writes reversible.",
                "Do not touch business repositories.",
            ],
            readonly_fallback="dry_run_or_readonly",
            profile_source="built_in_fixture",
            workspace_root_validation=root_validation,
        )
    protected = any(marker in detection_key for marker in PROTECTED_PROFILE_MARKERS)
    project_kind = project_kind_override or _project_kind(detection_key)
    root_validation = build_workspace_root_validation(
        workspace_root,
        project_kind=project_kind,
        project_id=project_key or profile_key or "unknown",
    )
    forbidden_template = _default_forbidden_template(project_kind)
    return SafeProjectPolicy(
        project_id=project_key or profile_key or "unknown",
        project_name=project or profile,
        project_kind=project_kind,
        workspace_root=workspace_root,
        execution_mode="blocked" if protected else "readonly",
        safe_execution_enabled=False,
        allowed_read_paths=["./"] if detection_key else [],
        allowed_write_paths=[],
        forbidden_paths=forbidden_template if protected else [],
        default_forbidden_write_paths=forbidden_template,
        validation_requirements=[
            "workspace_root_exists",
            "readonly_profile_review",
            "safe_project_profile_required_before_write",
        ],
        validation_policy_draft={
            "mode": "readonly_only",
            "required_checks": ["workspace_root_exists", "forbidden_path_review"],
            "real_business_write": False,
            "requires_explicit_future_safe_profile": True,
        },
        rollback_guidance=["Bind an explicit safe profile before workspace_write."],
        readonly_fallback="return_blocker",
        profile_source="built_in_readonly",
        workspace_root_validation=root_validation,
    )


def evaluate_workspace_write_policy(
    policy: SafeProjectPolicy,
    *,
    target_files: list[str],
    approved: bool,
    mode: str,
) -> PolicyDecision:
    checked = [_normalize_rel_path(path) for path in target_files if _normalize_rel_path(path)]
    if not policy.safe_execution_enabled:
        return PolicyDecision(
            False,
            blocker="SAFE_PROJECT_PROFILE_REQUIRED",
            resume_point="bind_safe_project_profile_before_workspace_write",
            reason="workspace_write requires an explicit safe project profile",
            policy=policy,
            checked_paths=checked,
        )
    if policy.execution_mode in {"readonly", "blocked"}:
        return PolicyDecision(
            False,
            blocker="WORKSPACE_WRITE_FORBIDDEN_BY_PROFILE",
            resume_point="use_readonly_or_dry_run_fallback",
            reason=f"profile execution_mode={policy.execution_mode} forbids workspace_write",
            policy=policy,
            checked_paths=checked,
        )
    if policy.approval_policy == "human_approval_required" and not approved:
        return PolicyDecision(
            False,
            blocker="HUMAN_APPROVAL_REQUIRED",
            resume_point="human_approval",
            reason="policy requires explicit HumanApproval before workspace_write",
            policy=policy,
            checked_paths=checked,
        )
    for path in checked:
        if _matches_any(path, policy.forbidden_paths):
            return PolicyDecision(
                False,
                blocker="FORBIDDEN_WRITE_PATH",
                resume_point="revise_change_plan_target_paths",
                reason=f"target path {path!r} matches forbidden policy",
                policy=policy,
                checked_paths=checked,
            )
    if mode == "sandbox":
        allowed = policy.allowed_write_paths
        if not checked or not all(_matches_any(path, allowed) for path in checked):
            return PolicyDecision(
                False,
                blocker="WRITE_PATH_NOT_ALLOWED",
                resume_point="bind_allowed_write_paths_or_use_dry_run",
                reason="sandbox workspace_write targets must be inside allowed_write_paths",
                policy=policy,
                checked_paths=checked,
            )
    return PolicyDecision(True, policy=policy, checked_paths=checked)


def _matches_any(path: str, patterns: list[str]) -> bool:
    if not patterns:
        return False
    for pattern in patterns:
        normalized = _normalize_rel_path(pattern)
        if normalized == "*":
            return True
        if normalized.endswith("/"):
            if path.startswith(normalized):
                return True
        elif path == normalized or path.startswith(normalized.rstrip("/") + "/"):
            return True
    return False


def _project_kind(profile_key: str) -> str:
    if "cstar-rtms-web" in profile_key:
        return "cstar-rtms-web"
    if "rtms" in profile_key:
        return "rtms"
    if "tms" in profile_key:
        return "tms"
    if not profile_key:
        return "unknown"
    return "generic-real-project"


def build_workspace_root_validation(
    workspace_root: str,
    *,
    project_kind: str,
    project_id: str = "",
) -> dict[str, Any]:
    root = Path(workspace_root) if workspace_root else None
    exists = bool(root and root.is_dir())
    marker_templates = _marker_templates(project_kind)
    matched: list[str] = []
    missing: list[str] = []
    warnings: list[str] = []
    if exists and root is not None:
        for marker in marker_templates:
            if (root / marker).exists():
                matched.append(marker)
            else:
                missing.append(marker)
        name_key = root.name.lower()
        project_key = project_id.lower()
        if project_key and project_key not in name_key and name_key not in project_key:
            warnings.append("project_id_workspace_path_mismatch")
    else:
        missing = list(marker_templates)
    git_remote = _sanitized_git_remote(root) if exists and root is not None else "unavailable"
    if not workspace_root:
        status = "not_provided"
        next_action = "provide_workspace_root"
    elif not exists:
        status = "PROFILE_VALIDATION_FAILED"
        next_action = "repair_project_workspace_binding"
    elif missing and project_kind != "fixture":
        status = "PROFILE_EVIDENCE_INSUFFICIENT"
        next_action = "add_or_verify_project_markers_before_real_profile_use"
    elif warnings:
        status = "PROFILE_EVIDENCE_WARNING"
        next_action = "review_project_id_and_workspace_binding"
    else:
        status = "basic_project_features_confirmed"
        next_action = "readonly_profile_evidence_ready"
    confidence = (
        "none"
        if not exists
        else ("high" if matched and not missing and not warnings else "medium" if matched else "low")
    )
    return {
        "root": workspace_root,
        "resolved_path": str(root.resolve()) if exists and root is not None else workspace_root,
        "exists": exists,
        "project_kind": project_kind,
        "matched_markers": matched,
        "missing_markers": missing,
        "git_remote": git_remote,
        "confidence": confidence,
        "status": status,
        "validation": status,
        "warnings": warnings,
        "next_action": next_action,
    }


def _marker_templates(project_kind: str) -> list[str]:
    if project_kind in {"rtms", "tms"}:
        return ["pom.xml", "src/main/java"]
    if project_kind == "cstar-rtms-web":
        return ["package.json", "src", "public/config"]
    if project_kind == "fixture":
        return []
    return ["README.md"]


def _sanitized_git_remote(root: Path | None) -> str:
    if root is None:
        return "unavailable"
    config_path = root / ".git" / "config"
    if not config_path.is_file():
        return "unavailable"
    current_remote = ""
    for line in config_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if stripped.startswith("[remote "):
            current_remote = stripped
        elif current_remote and stripped.startswith("url ="):
            url = stripped.split("=", 1)[1].strip()
            return _sanitize_remote_url(url)
    return "unavailable"


def _sanitize_remote_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme and parsed.netloc:
        host = parsed.hostname or parsed.netloc.split("@")[-1]
        return f"{parsed.scheme}://{host}{parsed.path}"
    if "@" in url and ":" in url:
        host_path = url.split("@", 1)[1]
        return f"ssh://{host_path}"
    return "configured"


def _default_forbidden_template(project_kind: str) -> list[str]:
    base = [
        ".git/",
        ".env",
        "secrets/",
        "credentials/",
        "config/prod/",
        "deploy/",
        "deployment/",
        "dist/",
        "build/",
        "target/",
        "migrations/",
        "scripts/deploy",
    ]
    if project_kind in {"rtms", "tms"}:
        return [
            *base,
            "src/main/resources/prod/",
            "src/main/resources/application-prod",
            "src/main/java/",
        ]
    if project_kind == "cstar-rtms-web":
        return [
            *base,
            "src/",
            "public/config/",
            "vue.config",
        ]
    return base


def _normalize_rel_path(value: str) -> str:
    path = str(value).replace("\\", "/").strip()
    if not path:
        return ""
    if path.startswith("/") or ":" in path:
        return ""
    if ".." in PurePosixPath(path).parts:
        return ""
    return path


def _path_list(value: object) -> list[str]:
    return list(dict.fromkeys(path for item in _string_list(value) if (path := _normalize_rel_path(item))))


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item.strip()]
