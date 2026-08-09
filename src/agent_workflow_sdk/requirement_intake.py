from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse


DEFAULT_REQUIREMENT_LINK_SAFETY_BOUNDARIES = [
    "start in read_only mode",
    "do not commit or push",
    "do not touch production systems",
    "do not read or expose authentication material",
    "do not send raw evidence to external reviewers",
    "require human approval before workspace_write",
]

SUPPORTED_REQUIREMENT_LINK_SCHEMES = {"http", "https"}
UNIFIED_REQUIREMENT_STATUSES = {
    "NEEDS_CLARIFICATION",
    "READY_FOR_READONLY_INVESTIGATION",
    "BLOCKED",
}
REQUIREMENT_SOURCE_KINDS = {
    "free_text",
    "url",
    "linear_url",
    "markdown_file",
    "stdin",
    "pasted_log",
    "workspace_hint",
}
SUPPORTED_TASK_TYPES = {
    "bugfix",
    "feature",
    "refactor",
    "investigation",
    "review",
    "test",
    "docs",
    "unknown",
}
LINK_LABELS = (
    "\u9700\u6c42\u94fe\u63a5",
    "\u505a\u8fd9\u4e2a",
    "requirement link",
    "do this",
)


@dataclass(slots=True)
class RequirementSource:
    kind: str
    content: str = ""
    source_path: str = ""
    url: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    project_profile: str = ""
    workspace: str = ""
    raw_input_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": _valid_choice(self.kind, REQUIREMENT_SOURCE_KINDS, "free_text"),
            "content": _safe_text(self.content, max_length=6000),
            "source_path": _safe_text(self.source_path, max_length=500),
            "url": _safe_text(self.url, max_length=1000),
            "metadata": _safe_mapping(self.metadata),
            "project_profile": _safe_text(self.project_profile, max_length=120),
            "workspace": _safe_text(self.workspace, max_length=500),
            "raw_input_hash": _safe_text(self.raw_input_hash, max_length=120),
        }


@dataclass(slots=True)
class NormalizedRequirement:
    title: str = ""
    problem_statement: str = ""
    expected_behavior: str = ""
    acceptance_criteria: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    non_goals: list[str] = field(default_factory=list)
    target_hints: list[str] = field(default_factory=list)
    risk_notes: list[str] = field(default_factory=list)
    user_language: str = "unknown"
    suggested_task_type: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": _safe_text(self.title, max_length=240),
            "problem_statement": _safe_text(self.problem_statement, max_length=1000),
            "expected_behavior": _safe_text(self.expected_behavior, max_length=1000),
            "acceptance_criteria": _safe_list(self.acceptance_criteria, max_length=300),
            "constraints": _safe_list(self.constraints, max_length=300),
            "non_goals": _safe_list(self.non_goals, max_length=300),
            "target_hints": _safe_list(self.target_hints, max_length=300),
            "risk_notes": _safe_list(self.risk_notes, max_length=300),
            "user_language": _safe_text(self.user_language, max_length=40),
            "suggested_task_type": _valid_choice(
                self.suggested_task_type, SUPPORTED_TASK_TYPES, "unknown"
            ),
        }


@dataclass(slots=True)
class RequirementIntakeResult:
    status: str
    source: RequirementSource
    normalized_requirement: NormalizedRequirement | None = None
    extracted_facts: list[str] = field(default_factory=list)
    uncertain_points: list[str] = field(default_factory=list)
    clarification_questions: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    recommended_workflow: str = ""
    artifact_paths: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": _valid_choice(self.status, UNIFIED_REQUIREMENT_STATUSES, "BLOCKED"),
            "source": self.source.to_dict(),
            "normalized_requirement": (
                self.normalized_requirement.to_dict()
                if self.normalized_requirement is not None
                else {}
            ),
            "extracted_facts": _safe_list(self.extracted_facts, max_length=300),
            "uncertain_points": _safe_list(self.uncertain_points, max_length=300),
            "clarification_questions": _safe_list(
                self.clarification_questions, max_length=300
            ),
            "blockers": _safe_list(self.blockers, max_length=300),
            "recommended_workflow": _safe_text(self.recommended_workflow, max_length=200),
            "artifact_paths": _safe_list(self.artifact_paths, max_length=300),
            "metadata": _safe_mapping(self.metadata),
        }


@dataclass(slots=True)
class RequirementLinkIntake:
    raw_input: str
    requirement_link: str
    source: str = "cli"
    title: str = ""
    background: str = ""
    goals: list[str] = field(default_factory=list)
    scope: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    blocker: str = ""
    resume_point: str = ""
    default_safety_boundaries: list[str] = field(
        default_factory=lambda: list(DEFAULT_REQUIREMENT_LINK_SAFETY_BOUNDARIES)
    )
    handoff: dict[str, Any] = field(default_factory=dict)

    @property
    def intake_status(self) -> str:
        return "blocked" if self.blocker else "ready_for_readonly_handoff"

    @property
    def summary(self) -> str:
        if self.goals:
            return self.goals[0]
        if self.title:
            return self.title
        return "Requirement link captured; more detail is needed before execution."

    def to_artifact_content(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "raw_input": self.raw_input,
            "requirement_link": self.requirement_link,
            "intake_status": self.intake_status,
            "title": self.title,
            "background": self.background,
            "summary": self.summary,
            "goals": list(self.goals),
            "scope": list(self.scope),
            "acceptance_criteria": list(self.acceptance_criteria),
            "risks": list(self.risks),
            "questions": list(self.questions),
            "default_safety_boundaries": list(self.default_safety_boundaries),
            "blocker": self.blocker,
            "resume_point": self.resume_point,
            "handoff": dict(self.handoff),
        }

    def to_requirement_snapshot_content(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "summary": self.summary,
            "requirement_link": self.requirement_link,
            "title": self.title,
            "constraints": list(self.default_safety_boundaries),
            "acceptance_criteria": list(self.acceptance_criteria),
            "risks": list(self.risks),
            "questions": list(self.questions),
            "blocker": self.blocker,
            "resume_point": self.resume_point,
            "handoff": dict(self.handoff),
        }

    def to_contract_seed_content(self) -> dict[str, Any]:
        return {
            "contract_source": "requirement_link_intake",
            "requirement_link": self.requirement_link,
            "task_type": "mixed",
            "user_intent_anchor": self.summary,
            "explicit_user_constraints": list(self.default_safety_boundaries),
            "must_have": [
                "requirement link captured",
                "safe readonly handoff prepared",
                "blockers classified before execution",
            ],
            "must_not_do": [
                "do not fetch protected content without approval",
                "do not execute workspace writes before approval",
                "do not expose raw evidence",
            ],
            "acceptance_criteria": list(self.acceptance_criteria)
            or ["intake artifact and requirement snapshot are available"],
            "evidence_required": [
                "requirement_intake artifact",
                "requirement_snapshot artifact",
                "blocker or handoff status",
            ],
            "quality_rubric": (
                "The link-only entrypoint must be ergonomic, safe by default, "
                "and explicit about blockers and next handoff."
            ),
            "fail_conditions": [
                "missing requirement link",
                "unsupported link scheme",
                "protected or insufficient content without a resume point",
            ],
            "browser_validation_required": "no",
            "screenshot_required": "no",
            "frozen_ready": self.blocker == "",
        }


class RequirementProductManager:
    def intake(self, source: RequirementSource) -> RequirementIntakeResult:
        kind = _valid_choice(source.kind, REQUIREMENT_SOURCE_KINDS, "free_text")
        if kind == "linear_url":
            return self._linear_url(source)
        if kind == "url":
            return self._unsupported_url(source)
        if kind in {"free_text", "markdown_file", "stdin", "pasted_log"}:
            return self._textual(source)
        return RequirementIntakeResult(
            status="BLOCKED",
            source=source,
            blockers=["unsupported_requirement_source"],
            recommended_workflow="blocked",
            metadata={"resume_point": "provide_prompt_url_file_or_stdin"},
        )

    def _linear_url(self, source: RequirementSource) -> RequirementIntakeResult:
        link = source.url or extract_requirement_link(source.content)
        intake = build_requirement_link_intake(
            f"Requirement link: {link}",
            content=source.content,
            source="linear",
        )
        if intake.blocker:
            return RequirementIntakeResult(
                status="BLOCKED",
                source=source,
                blockers=[intake.blocker],
                clarification_questions=list(intake.questions),
                recommended_workflow="blocked",
                metadata={"resume_point": intake.resume_point},
            )
        normalized = NormalizedRequirement(
            title=intake.title or intake.summary,
            problem_statement=intake.background or intake.summary,
            expected_behavior=intake.goals[0] if intake.goals else intake.summary,
            acceptance_criteria=list(intake.acceptance_criteria),
            constraints=list(intake.default_safety_boundaries),
            target_hints=_keywords_from_intake(intake),
            risk_notes=list(intake.risks),
            user_language=_detect_language(source.content),
            suggested_task_type=_suggest_task_type(source.content),
        )
        return RequirementIntakeResult(
            status="READY_FOR_READONLY_INVESTIGATION",
            source=source,
            normalized_requirement=normalized,
            extracted_facts=[intake.summary],
            uncertain_points=list(intake.questions),
            recommended_workflow="read_only_investigation",
            metadata={
                "adapter": "linear_requirement_link",
                "human_approval_required_before_workspace_write": True,
            },
        )

    def _unsupported_url(self, source: RequirementSource) -> RequirementIntakeResult:
        return RequirementIntakeResult(
            status="BLOCKED",
            source=source,
            blockers=["unsupported_url_source"],
            recommended_workflow="blocked",
            metadata={"resume_point": "provide_supported_linear_url_or_safe_summary"},
        )

    def _textual(self, source: RequirementSource) -> RequirementIntakeResult:
        text = _safe_text(source.content, max_length=6000)
        if not text:
            return RequirementIntakeResult(
                status="BLOCKED",
                source=source,
                blockers=["empty_requirement_input"],
                recommended_workflow="blocked",
                metadata={"resume_point": "provide_requirement_text"},
            )
        normalized = _normalized_from_text(text)
        if _needs_clarification(normalized, text):
            return RequirementIntakeResult(
                status="NEEDS_CLARIFICATION",
                source=source,
                normalized_requirement=normalized,
                uncertain_points=["requirement_too_ambiguous_for_change_plan"],
                clarification_questions=[
                    "What problem should be solved?",
                    "What behavior or outcome would count as success?",
                    "Which project, module, or files are in scope?",
                ],
                recommended_workflow="clarify_before_investigation",
            )
        return RequirementIntakeResult(
            status="READY_FOR_READONLY_INVESTIGATION",
            source=source,
            normalized_requirement=normalized,
            extracted_facts=[
                normalized.problem_statement or normalized.title,
                normalized.expected_behavior,
            ],
            recommended_workflow="read_only_investigation",
            metadata={"human_approval_required_before_workspace_write": True},
        )


RequirementIntakeOrchestrator = RequirementProductManager
ProductManagerIntakeAgent = RequirementProductManager


def build_requirement_link_intake(
    raw_input: str,
    *,
    content: str = "",
    source: str = "cli",
) -> RequirementLinkIntake:
    link = extract_requirement_link(raw_input)
    intake = RequirementLinkIntake(
        raw_input=_safe_text(raw_input, max_length=500),
        requirement_link=link,
        source=source,
    )
    if not link:
        intake.blocker = "requirement_link_missing"
        intake.resume_point = "provide_requirement_link"
        _attach_handoff(intake)
        return intake
    parsed = urlparse(link)
    if parsed.scheme.lower() not in SUPPORTED_REQUIREMENT_LINK_SCHEMES:
        intake.blocker = "unsupported_link_scheme"
        intake.resume_point = "provide_http_or_https_requirement_link"
        _attach_handoff(intake)
        return intake
    if not parsed.netloc:
        intake.blocker = "unknown_link_type"
        intake.resume_point = "provide_valid_requirement_link"
        _attach_handoff(intake)
        return intake

    text = _safe_text(content, max_length=5000)
    if not text:
        intake.blocker = "link_content_unavailable"
        intake.resume_point = "provide_safe_requirement_summary_or_fetch_with_auth"
        intake.title = _title_from_url(link)
        intake.questions.append("Provide a safe summary if the link requires login.")
    elif _looks_login_required(text):
        intake.blocker = "link_requires_login"
        intake.resume_point = "provide_safe_requirement_summary_or_authorized_reader"
        intake.title = _title_from_url(link)
        intake.questions.append("Confirm an approved way to read protected content.")
    else:
        _fill_from_content(intake, text)
        if not intake.goals and not intake.acceptance_criteria:
            intake.blocker = "insufficient_requirement_content"
            intake.resume_point = "provide_goal_scope_and_acceptance_summary"
            intake.questions.append("Add goal, scope, and acceptance criteria.")

    _attach_handoff(intake)
    return intake


def build_requirement_source(
    *,
    kind: str,
    content: str = "",
    source_path: str = "",
    url: str = "",
    project_profile: str = "",
    workspace: str = "",
    metadata: dict[str, Any] | None = None,
) -> RequirementSource:
    raw = "\n".join(part for part in (kind, content, source_path, url) if part)
    return RequirementSource(
        kind=kind,
        content=content,
        source_path=source_path,
        url=url,
        project_profile=project_profile,
        workspace=workspace,
        metadata=metadata or {},
        raw_input_hash=_stable_hash(raw),
    )


def build_unified_requirement_intake(source: RequirementSource) -> RequirementIntakeResult:
    return RequirementProductManager().intake(source)


def _attach_handoff(intake: RequirementLinkIntake) -> None:
    intake.handoff = {
        "next_stage": "read_only_investigation" if not intake.blocker else "blocked",
        "context_memory": {
            "requirement_summary": intake.summary,
            "constraints": list(intake.default_safety_boundaries),
            "feature_keywords": _keywords_from_intake(intake),
            "blocker": intake.blocker,
            "resume_point": intake.resume_point,
        },
        "contract_seed_available": intake.blocker == "",
        "change_plan_ready": intake.blocker == "",
        "human_approval_required_before_workspace_write": True,
        "codex_sdk_backend_allowed_after_contract": intake.blocker == "",
    }


def extract_requirement_link(text: str) -> str:
    text = text.strip()
    label_pattern = "|".join(re.escape(label) for label in LINK_LABELS)
    labeled = re.search(
        rf"(?:{label_pattern})\s*[:\uff1a]?\s*(\w+://\S+)",
        text,
        flags=re.IGNORECASE,
    )
    if labeled:
        return _clean_url(labeled.group(1))
    generic = re.search(r"\w+://\S+", text, flags=re.IGNORECASE)
    return _clean_url(generic.group(0)) if generic else ""


def _fill_from_content(intake: RequirementLinkIntake, content: str) -> None:
    sections = _parse_sections(content)
    intake.title = _first_section(sections, "title", "\u6807\u9898") or _first_nonempty_line(
        content
    )
    intake.background = _first_section(sections, "background", "\u80cc\u666f")
    intake.goals = _list_field(
        sections,
        "goal",
        "goals",
        "objective",
        "objectives",
        "\u76ee\u6807",
        "\u9700\u6c42\u76ee\u6807",
    )
    intake.scope = _list_field(sections, "scope", "range", "\u8303\u56f4")
    intake.acceptance_criteria = _list_field(
        sections,
        "acceptance",
        "acceptance_criteria",
        "criteria",
        "expected_effect",
        "expected_results",
        "\u9a8c\u6536",
        "\u9a8c\u6536\u6807\u51c6",
        "\u671f\u671b\u6548\u679c",
        "\u9884\u671f\u6548\u679c",
    )
    intake.risks = _list_field(sections, "risk", "risks", "\u98ce\u9669")
    intake.questions = _list_field(
        sections, "question", "questions", "unknowns", "\u95ee\u9898", "\u7591\u95ee"
    )

    if not intake.acceptance_criteria:
        inferred = [
            line
            for line in _bullet_lines(content)
            if re.search(
                r"(?i)(must|should|accept|pass|\u9a8c\u6536|\u5fc5\u987b|\u9700\u8981)",
                line,
            )
        ]
        intake.acceptance_criteria = inferred[:5]


def _normalized_from_text(content: str) -> NormalizedRequirement:
    sections = _parse_sections(content)
    readonly_audit = _is_readonly_audit_request(content)
    title = _first_section(sections, "title", "\u6807\u9898") or _first_nonempty_line(
        content
    )
    problem = (
        _first_section(
            sections,
            "problem",
            "problem_statement",
            "background",
            "\u95ee\u9898",
            "\u80cc\u666f",
        )
        or title
    )
    expected = _first_section(
        sections,
        "expected_behavior",
        "expected_effect",
        "expected_results",
        "goal",
        "objective",
        "\u671f\u671b\u6548\u679c",
        "\u9884\u671f\u6548\u679c",
        "\u76ee\u6807",
    )
    acceptance = _list_field(
        sections,
        "acceptance",
        "acceptance_criteria",
        "criteria",
        "\u9a8c\u6536",
        "\u9a8c\u6536\u6807\u51c6",
    )
    if not acceptance:
        acceptance = [
            line
            for line in _bullet_lines(content)
            if re.search(
                r"(?i)(accept|pass|must|should|verify|\u9a8c\u6536|\u5fc5\u987b|\u9700\u8981|\u671f\u671b)",
                line,
            )
        ][:6]
    constraints = _list_field(sections, "constraints", "constraint", "\u7ea6\u675f")
    non_goals = _list_field(sections, "non_goals", "non-goals", "\u975e\u76ee\u6807")
    target_hints = _list_field(
        sections,
        "target",
        "targets",
        "target_hints",
        "scope",
        "\u8303\u56f4",
        "\u76ee\u6807\u6587\u4ef6",
    )
    risks = _list_field(sections, "risk", "risks", "\u98ce\u9669")
    if readonly_audit:
        title = (
            "\u53ea\u8bfb\u5ba1\u67e5\u6587\u6863\u4e0e CLI help \u4e00\u81f4\u6027"
            if _detect_language(content) == "zh"
            else "Read-only documentation and CLI help consistency review"
        )
        problem = _safe_text(
            (
                "\u9700\u8981\u786e\u8ba4\u6587\u6863\u3001CLI help\u3001"
                "\u5b89\u5168\u8fb9\u754c\u548c adapter \u53e3\u5f84\u662f\u5426\u4e00\u81f4\u3002"
            )
            if _detect_language(content) == "zh"
            else "Verify that documentation, CLI help, safety boundaries, and adapter wording are consistent.",
            max_length=500,
        )
        expected = _safe_text(
            (
                "\u8f93\u51fa\u53d1\u73b0\u548c\u6539\u9020\u8ba1\u5212\uff0c"
                "\u4e0d\u4fee\u6539\u4ee3\u7801\u3002"
            )
            if _detect_language(content) == "zh"
            else "Output findings and an improvement plan without modifying code.",
            max_length=500,
        )
        acceptance = _readonly_audit_acceptance(content)
        constraints = list(
            dict.fromkeys(
                [
                    "readonly",
                    "no code changes",
                    "no production",
                    "no credentials",
                    "no real Codex/OpenAI",
                    *constraints,
                ]
            )
        )
        target_hints = list(
            dict.fromkeys([*_readonly_audit_targets(content), *target_hints])
        )
    return NormalizedRequirement(
        title=title,
        problem_statement=problem,
        expected_behavior=expected or problem,
        acceptance_criteria=acceptance,
        constraints=constraints or list(DEFAULT_REQUIREMENT_LINK_SAFETY_BOUNDARIES),
        non_goals=non_goals,
        target_hints=target_hints,
        risk_notes=risks,
        user_language=_detect_language(content),
        suggested_task_type=_suggest_task_type(content),
    )


def _needs_clarification(requirement: NormalizedRequirement, content: str) -> bool:
    compact = re.sub(r"\s+", "", content).lower()
    vague_phrases = {
        "帮我优化一下",
        "优化一下",
        "改一下",
        "看看",
        "处理一下",
        "makeitbetter",
        "improveit",
    }
    if compact in vague_phrases:
        return True
    if len(content.strip()) < 20:
        return True
    if _is_readonly_audit_request(content):
        return False
    return not (
        requirement.problem_statement
        and requirement.expected_behavior
        and requirement.acceptance_criteria
    )


def _detect_language(content: str) -> str:
    return "zh" if re.search(r"[\u4e00-\u9fff]", content) else "en"


def _suggest_task_type(content: str) -> str:
    lowered = content.lower()
    if _is_readonly_audit_request(content):
        return "investigation"
    if re.search(r"\b(test|pytest|coverage)\b|\u6d4b\u8bd5", lowered):
        return "test"
    if re.search(r"\bbug|fix|error|fail|issue\b|\u4fee\u590d|\u95ee\u9898", lowered):
        return "bugfix"
    if re.search(r"\brefactor|cleanup\b|\u91cd\u6784", lowered):
        return "refactor"
    if re.search(r"\bdoc|readme\b|\u6587\u6863", lowered):
        return "docs"
    if re.search(r"\banaly[sz]e|investigat|review\b|\u5206\u6790|\u6392\u67e5", lowered):
        return "investigation"
    if re.search(r"\badd|support|feature\b|\u65b0\u589e|\u652f\u6301", lowered):
        return "feature"
    return "unknown"


def _is_readonly_audit_request(content: str) -> bool:
    lowered = content.lower()
    action = bool(
        re.search(
            r"\b(audit|review|verify|compare|check)\b|"
            r"\u5ba1\u67e5|\u68c0\u67e5|\u6838\u5bf9|\u5bf9\u7167",
            lowered,
        )
    )
    target = bool(
        re.search(
            r"\b(docs?|documentation|readme|cli help|help output|status|artifacts|approve|resume)\b|"
            r"\u6587\u6863|\u5e2e\u52a9|\u547d\u4ee4|\u5b89\u5168\u8fb9\u754c|\u53e3\u5f84|\u4e00\u81f4",
            lowered,
        )
    )
    boundary = bool(
        re.search(
            r"\b(read[- ]?only|readonly|do not modify|no code changes?)\b|"
            r"\u53ea\u8bfb|\u4e0d\u4fee\u6539|\u4e0d\u6539\u4ee3\u7801",
            lowered,
        )
    )
    output = bool(
        re.search(
            r"\b(findings?|plan|change plan)\b|"
            r"\u53d1\u73b0|\u8ba1\u5212|\u6539\u9020\u8ba1\u5212|\u53ea\u8f93\u51fa",
            lowered,
        )
    )
    consistency = bool(
        re.search(
            r"\b(consistency|matches?|docs? vs|against .+help)\b|"
            r"\u662f\u5426\u4e00\u81f4|\u4fdd\u6301\u4e00\u81f4|\u4e0e.+\u4e00\u81f4",
            lowered,
        )
    )
    return action and target and boundary and (output or consistency)


def _readonly_audit_acceptance(content: str) -> list[str]:
    checks = [
        "compare start/status/artifacts/approve/resume help",
        "compare python -m agent_workflow_sdk behavior",
        "check common-park/fake safety boundary wording",
        "check Linear URL adapter wording",
        "do not execute workspace_write",
        "do not modify code",
    ]
    lowered = content.lower()
    if "linear" not in lowered:
        checks.remove("check Linear URL adapter wording")
    return checks


def _readonly_audit_targets(content: str) -> list[str]:
    lowered = content.lower()
    targets: list[str] = []
    if "readme" in lowered:
        targets.append("README.md")
    if "pm intake" in lowered or "quickstart" in lowered:
        targets.append("docs/pm-intake-lifecycle.md")
    if "release" in lowered or "packaging" in lowered:
        targets.append("docs/release-packaging.md")
    if "handoff" in lowered:
        targets.append("docs/handoff-20260703.md")
    if re.search(r"\bcli help\b|help output|\u5e2e\u52a9", lowered):
        targets.append("CLI help surfaces")
    if not targets and re.search(r"\bdocs?\b|\u6587\u6863", lowered):
        targets.extend(["README.md", "docs"])
    return targets


def _parse_sections(content: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    current = ""
    for raw_line in _section_lines(content):
        line = raw_line.strip()
        if not line:
            continue
        markdown_match = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if markdown_match:
            current = _normalize_section_name(markdown_match.group(1))
            sections.setdefault(current, "")
            continue
        header_match = re.match(
            r"^([A-Za-z_ ]+|[\u4e00-\u9fff]+)\s*[:\uff1a]\s*(.*)$", line
        )
        if header_match:
            current = _normalize_section_name(header_match.group(1))
            sections[current] = header_match.group(2).strip()
            continue
        if current:
            sections[current] = (sections[current] + "\n" + line).strip()
    return sections


def _section_lines(content: str) -> list[str]:
    lines: list[str] = []
    label_pattern = (
        r"(?:Title|Problem|Goal|Expected(?:\s+effect)?|Acceptance|Criteria|"
        r"Constraint|Constraints|Non[- ]?goal|Non[- ]?goals|Target|Targets|Risk|Risks|"
        r"\u6807\u9898|\u95ee\u9898|\u80cc\u666f|\u76ee\u6807|\u671f\u671b|\u9a8c\u6536|"
        r"\u7ea6\u675f|\u8303\u56f4|\u98ce\u9669)\s*[:\uff1a]"
    )
    for raw_line in content.splitlines():
        parts = re.split(rf"\s*;\s*(?={label_pattern})", raw_line.strip())
        lines.extend(part for part in parts if part)
    return lines


def _normalize_section_name(value: str) -> str:
    return re.sub(r"\s+", "_", value.strip().lower())


def _list_field(sections: dict[str, str], *names: str) -> list[str]:
    for name in names:
        value = sections.get(name.lower())
        if value:
            return _split_items(value)
    return []


def _first_section(sections: dict[str, str], *names: str) -> str:
    for name in names:
        value = sections.get(name.lower())
        if value:
            return _safe_text(value, max_length=500)
    return ""


def _split_items(value: str) -> list[str]:
    items: list[str] = []
    for line in value.splitlines():
        cleaned = re.sub(r"^\s*[-*0-9.)]+\s*", "", line).strip()
        if cleaned:
            items.append(_safe_text(cleaned, max_length=240))
    if not items and value.strip():
        items.append(_safe_text(value.strip(), max_length=240))
    return list(dict.fromkeys(items))


def _bullet_lines(content: str) -> list[str]:
    return [
        re.sub(r"^\s*[-*0-9.)]+\s*", "", line).strip()
        for line in content.splitlines()
        if re.match(r"^\s*[-*0-9.)]+\s+", line)
    ]


def _first_nonempty_line(content: str) -> str:
    for line in content.splitlines():
        cleaned = line.strip()
        if cleaned:
            markdown_match = re.match(r"^#{1,6}\s+(.+?)\s*$", cleaned)
            if markdown_match:
                cleaned = markdown_match.group(1)
            return _safe_text(cleaned, max_length=120)
    return ""


def _looks_login_required(content: str) -> bool:
    return bool(
        re.search(
            r"(?i)(login required|sign in|unauthorized|forbidden|\u9700\u8981\u767b\u5f55|\u65e0\u6743\u9650|\u672a\u6388\u6743)",
            content,
        )
    )


def _keywords_from_intake(intake: RequirementLinkIntake) -> list[str]:
    values = [intake.title, *intake.goals, *intake.scope]
    words: list[str] = []
    for value in values:
        words.extend(re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", value))
    return list(dict.fromkeys(words))[:10]


def _title_from_url(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.strip("/").split("/")[-1] if parsed.path else ""
    return path.replace("-", " ").replace("_", " ") or parsed.netloc


def _clean_url(url: str) -> str:
    return url.strip().rstrip(".,;\uff0c\u3002\uff1b)")


def _safe_text(value: str, *, max_length: int) -> str:
    text = str(value).strip()
    text = re.sub(
        r"(?i)(api[_-]?key|token|cookie|authorization|password)\s*[:=]\s*\S+",
        r"\1=<redacted>",
        text,
    )
    text = re.sub(r"[A-Za-z]:[\\/][^\s,;]+", "<redacted-path>", text)
    if len(text) > max_length:
        return text[:max_length].rstrip() + "..."
    return text


def _safe_list(value: Any, *, max_length: int) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        _safe_text(item, max_length=max_length)
        for item in value
        if isinstance(item, str) and item.strip()
    ]


def _safe_mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    safe: dict[str, Any] = {}
    for key, item in value.items():
        safe_key = re.sub(r"[^A-Za-z0-9_.:-]", "", str(key).strip())[:80]
        if not safe_key:
            continue
        if isinstance(item, str):
            safe[safe_key] = _safe_text(item, max_length=500)
        elif isinstance(item, (int, float, bool)) or item is None:
            safe[safe_key] = item
        elif isinstance(item, list):
            safe[safe_key] = _safe_list(item, max_length=200)
    return safe


def _stable_hash(value: str) -> str:
    import hashlib

    return hashlib.sha256(_safe_text(value, max_length=10000).encode("utf-8")).hexdigest()


def _valid_choice(value: Any, choices: set[str], default: str) -> str:
    text = str(value or "").strip()
    return text if text in choices else default
