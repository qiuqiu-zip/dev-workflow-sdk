from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


SKILL_STATUSES = {"candidate", "validated", "enabled", "deprecated", "rejected", "disabled"}
SAFE_SKILL_BOUNDARIES = [
    "load only matched enabled skills",
    "do not include raw workspace content or full diagnostics",
    "do not include credential or browser-storage material",
    "enable only after tests and reviewer gate pass",
    "downgrade or disable skills with poor usage feedback",
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(slots=True)
class ExperienceRecord:
    experience_id: str
    summary: str
    source_type: str = "final_safe_conclusion"
    project: str = "global"
    task_type: str = "workflow"
    trigger_terms: list[str] = field(default_factory=list)
    outcome: str = "pass"
    evidence_strength: float = 0.5
    safety_level: str = "safe"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experience_id": self.experience_id,
            "summary": _safe_text(self.summary, max_length=1000),
            "source_type": _safe_label(self.source_type),
            "project": _safe_label(self.project),
            "task_type": _safe_label(self.task_type),
            "trigger_terms": _safe_list(self.trigger_terms, max_length=80),
            "outcome": _safe_label(self.outcome),
            "evidence_strength": _bounded_float(self.evidence_strength),
            "safety_level": _safe_label(self.safety_level),
            "metadata": _safe_mapping(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExperienceRecord":
        return cls(
            experience_id=str(data["experience_id"]),
            summary=_safe_text(data.get("summary", ""), max_length=1000),
            source_type=_safe_label(data.get("source_type", "final_safe_conclusion")),
            project=_safe_label(data.get("project", "global")),
            task_type=_safe_label(data.get("task_type", "workflow")),
            trigger_terms=_safe_list(data.get("trigger_terms", []), max_length=80),
            outcome=_safe_label(data.get("outcome", "pass")),
            evidence_strength=_bounded_float(data.get("evidence_strength", 0.5)),
            safety_level=_safe_label(data.get("safety_level", "safe")),
            metadata=_safe_mapping(data.get("metadata", {})),
        )


@dataclass(slots=True)
class SkillCandidate:
    candidate_id: str
    title: str
    summary: str
    project: str = "global"
    task_type: str = "workflow"
    trigger_terms: list[str] = field(default_factory=list)
    safety_level: str = "safe"
    status: str = "candidate"
    source_experience_ids: list[str] = field(default_factory=list)
    test_suggestions: list[str] = field(default_factory=list)
    reviewer_gate: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.5
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "title": _safe_text(self.title, max_length=120),
            "summary": _safe_text(self.summary, max_length=1000),
            "project": _safe_label(self.project),
            "task_type": _safe_label(self.task_type),
            "trigger_terms": _safe_list(self.trigger_terms, max_length=80),
            "safety_level": _safe_label(self.safety_level),
            "status": _valid_status(self.status),
            "source_experience_ids": _safe_list(self.source_experience_ids, max_length=120),
            "test_suggestions": _safe_list(self.test_suggestions, max_length=240),
            "reviewer_gate": _safe_mapping(self.reviewer_gate),
            "confidence": _bounded_float(self.confidence),
            "metadata": _safe_mapping(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SkillCandidate":
        return cls(
            candidate_id=str(data["candidate_id"]),
            title=_safe_text(data.get("title", ""), max_length=120),
            summary=_safe_text(data.get("summary", ""), max_length=1000),
            project=_safe_label(data.get("project", "global")),
            task_type=_safe_label(data.get("task_type", "workflow")),
            trigger_terms=_safe_list(data.get("trigger_terms", []), max_length=80),
            safety_level=_safe_label(data.get("safety_level", "safe")),
            status=_valid_status(data.get("status", "candidate")),
            source_experience_ids=_safe_list(data.get("source_experience_ids", []), max_length=120),
            test_suggestions=_safe_list(data.get("test_suggestions", []), max_length=240),
            reviewer_gate=_safe_mapping(data.get("reviewer_gate", {})),
            confidence=_bounded_float(data.get("confidence", 0.5)),
            metadata=_safe_mapping(data.get("metadata", {})),
        )


@dataclass(slots=True)
class SkillPackage:
    skill_id: str
    version: str
    title: str
    summary: str
    project: str = "global"
    task_type: str = "workflow"
    trigger_terms: list[str] = field(default_factory=list)
    safety_level: str = "safe"
    status: str = "validated"
    skill_md: str = ""
    tests: list[str] = field(default_factory=list)
    source_candidate_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "version": self.version,
            "title": _safe_text(self.title, max_length=120),
            "summary": _safe_text(self.summary, max_length=1000),
            "project": _safe_label(self.project),
            "task_type": _safe_label(self.task_type),
            "trigger_terms": _safe_list(self.trigger_terms, max_length=80),
            "safety_level": _safe_label(self.safety_level),
            "status": _valid_status(self.status),
            "skill_md": _safe_text(self.skill_md, max_length=4000),
            "tests": _safe_list(self.tests, max_length=240),
            "source_candidate_id": _safe_text(self.source_candidate_id, max_length=120),
        }


@dataclass(slots=True)
class SkillRegistryRecord:
    skill_id: str
    version: str
    status: str = "validated"
    enabled_at: str | None = None
    disabled_reason: str = ""
    usage_score: float = 0.5
    package_ref: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "version": self.version,
            "status": _valid_status(self.status),
            "enabled_at": self.enabled_at,
            "disabled_reason": _safe_text(self.disabled_reason, max_length=500),
            "usage_score": _bounded_float(self.usage_score),
            "package_ref": _safe_text(self.package_ref, max_length=240),
            "metadata": _safe_mapping(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SkillRegistryRecord":
        return cls(
            skill_id=str(data["skill_id"]),
            version=str(data.get("version", "0.1.0")),
            status=_valid_status(data.get("status", "validated")),
            enabled_at=data.get("enabled_at"),
            disabled_reason=_safe_text(data.get("disabled_reason", ""), max_length=500),
            usage_score=_bounded_float(data.get("usage_score", 0.5)),
            package_ref=_safe_text(data.get("package_ref", ""), max_length=240),
            metadata=_safe_mapping(data.get("metadata", {})),
        )


@dataclass(slots=True)
class SkillUsageEvent:
    event_id: str
    skill_id: str
    matched_correctly: bool
    saved_context_budget: bool
    caused_rework: bool = False
    reviewer_rejected: bool = False
    notes: str = ""
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "skill_id": self.skill_id,
            "matched_correctly": bool(self.matched_correctly),
            "saved_context_budget": bool(self.saved_context_budget),
            "caused_rework": bool(self.caused_rework),
            "reviewer_rejected": bool(self.reviewer_rejected),
            "notes": _safe_text(self.notes, max_length=500),
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class SkillQuery:
    text: str = ""
    project: str = "global"
    task_type: str = "workflow"
    trigger_terms: list[str] = field(default_factory=list)
    safety_level: str = "safe"
    top_k: int = 3
    context_budget: int = 800


@dataclass(slots=True)
class SkillPack:
    pack_id: str
    query: SkillQuery
    skills: list[SkillPackage]
    estimated_context: int
    context_budget: int
    safety_boundaries: list[str] = field(default_factory=lambda: list(SAFE_SKILL_BOUNDARIES))

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "query": {
                "project": _safe_label(self.query.project),
                "task_type": _safe_label(self.query.task_type),
                "trigger_terms": _safe_list(self.query.trigger_terms, max_length=80),
                "top_k": self.query.top_k,
                "context_budget": self.query.context_budget,
            },
            "skills": [
                {
                    "skill_id": item.skill_id,
                    "version": item.version,
                    "title": _safe_text(item.title, max_length=120),
                    "summary": _safe_text(item.summary, max_length=500),
                    "trigger_terms": _safe_list(item.trigger_terms, max_length=80),
                    "safety_level": _safe_label(item.safety_level),
                }
                for item in self.skills
            ],
            "estimated_context": self.estimated_context,
            "context_budget": self.context_budget,
            "safety_boundaries": list(self.safety_boundaries),
        }


class FileSkillStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.skill_dir = self.root / "skills"
        self.package_dir = self.skill_dir / "packages"
        self.skill_dir.mkdir(parents=True, exist_ok=True)
        self.package_dir.mkdir(parents=True, exist_ok=True)
        self.experiences_path = self.skill_dir / "experiences.jsonl"
        self.candidates_path = self.skill_dir / "candidates.jsonl"
        self.registry_path = self.skill_dir / "registry.jsonl"
        self.usage_path = self.skill_dir / "usage.jsonl"

    def add_experience(self, item: ExperienceRecord) -> ExperienceRecord:
        rows = {row.experience_id: row for row in self.list_experiences()}
        rows[item.experience_id] = item
        self._write_jsonl(self.experiences_path, [row.to_dict() for row in rows.values()])
        return item

    def list_experiences(self) -> list[ExperienceRecord]:
        return [ExperienceRecord.from_dict(row) for row in self._read_jsonl(self.experiences_path)]

    def add_candidate(self, item: SkillCandidate) -> SkillCandidate:
        rows = {row.candidate_id: row for row in self.list_candidates()}
        rows[item.candidate_id] = item
        self._write_jsonl(self.candidates_path, [row.to_dict() for row in rows.values()])
        return item

    def list_candidates(self) -> list[SkillCandidate]:
        return [SkillCandidate.from_dict(row) for row in self._read_jsonl(self.candidates_path)]

    def get_candidate(self, candidate_id: str) -> SkillCandidate | None:
        return next((item for item in self.list_candidates() if item.candidate_id == candidate_id), None)

    def write_package(self, package: SkillPackage) -> SkillPackage:
        package_path = self.package_dir / package.skill_id / package.version
        package_path.mkdir(parents=True, exist_ok=True)
        (package_path / "SKILL.md").write_text(package.skill_md, encoding="utf-8")
        (package_path / "package.json").write_text(
            json.dumps(package.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return package

    def read_package(self, skill_id: str, version: str) -> SkillPackage:
        data = json.loads((self.package_dir / skill_id / version / "package.json").read_text(encoding="utf-8"))
        return SkillPackage(**{k: data[k] for k in SkillPackage.__dataclass_fields__ if k in data})

    def register_package(self, package: SkillPackage) -> SkillRegistryRecord:
        self.write_package(package)
        record = SkillRegistryRecord(
            skill_id=package.skill_id,
            version=package.version,
            status=package.status,
            package_ref=f"{package.skill_id}/{package.version}",
        )
        records = {(item.skill_id, item.version): item for item in self.list_registry()}
        records[(record.skill_id, record.version)] = record
        self._write_jsonl(self.registry_path, [item.to_dict() for item in records.values()])
        return record

    def version_package(
        self,
        skill_id: str,
        from_version: str,
        to_version: str,
        *,
        summary: str | None = None,
        trigger_terms: list[str] | None = None,
    ) -> SkillPackage:
        source = self.read_package(skill_id, from_version)
        package = SkillPackage(
            skill_id=source.skill_id,
            version=to_version,
            title=source.title,
            summary=summary if summary is not None else source.summary,
            project=source.project,
            task_type=source.task_type,
            trigger_terms=trigger_terms if trigger_terms is not None else source.trigger_terms,
            safety_level=source.safety_level,
            status="validated",
            skill_md=source.skill_md.replace(f"version: {source.version}", f"version: {to_version}"),
            tests=list(source.tests),
            source_candidate_id=source.source_candidate_id,
        )
        self.register_package(package)
        return package

    def list_registry(self) -> list[SkillRegistryRecord]:
        return [SkillRegistryRecord.from_dict(row) for row in self._read_jsonl(self.registry_path)]

    def update_status(self, skill_id: str, version: str, status: str, *, reason: str = "") -> SkillRegistryRecord:
        records = {(item.skill_id, item.version): item for item in self.list_registry()}
        key = (skill_id, version)
        if key not in records:
            raise KeyError(skill_id)
        record = records[key]
        next_status = _valid_status(status)
        if next_status == "enabled" and record.status not in {"validated", "enabled"}:
            raise ValueError("skill must be validated before enable")
        record.status = next_status
        if record.status == "enabled":
            record.enabled_at = _now()
        if reason:
            record.disabled_reason = _safe_text(reason, max_length=500)
        records[key] = record
        self._write_jsonl(self.registry_path, [item.to_dict() for item in records.values()])
        return record

    def record_usage(self, event: SkillUsageEvent) -> SkillUsageEvent:
        self._append_jsonl(self.usage_path, event.to_dict())
        records = {(item.skill_id, item.version): item for item in self.list_registry()}
        for key, record in list(records.items()):
            if record.skill_id != event.skill_id:
                continue
            delta = 0.15 if event.matched_correctly and event.saved_context_budget else -0.25
            if event.caused_rework or event.reviewer_rejected:
                delta -= 0.35
            record.usage_score = _bounded_float(record.usage_score + delta)
            if record.usage_score < 0.2 and record.status == "enabled":
                record.status = "disabled"
                record.disabled_reason = "poor_usage_feedback"
            records[key] = record
        self._write_jsonl(self.registry_path, [item.to_dict() for item in records.values()])
        return event

    def list_usage(self) -> list[SkillUsageEvent]:
        rows = []
        for row in self._read_jsonl(self.usage_path):
            rows.append(
                SkillUsageEvent(
                    event_id=str(row["event_id"]),
                    skill_id=str(row["skill_id"]),
                    matched_correctly=bool(row.get("matched_correctly")),
                    saved_context_budget=bool(row.get("saved_context_budget")),
                    caused_rework=bool(row.get("caused_rework")),
                    reviewer_rejected=bool(row.get("reviewer_rejected")),
                    notes=_safe_text(row.get("notes", ""), max_length=500),
                    created_at=str(row.get("created_at") or _now()),
                )
            )
        return rows

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    @staticmethod
    def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows), encoding="utf-8")

    @staticmethod
    def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


class ExperienceToSkillCompiler:
    def __init__(self, store: FileSkillStore) -> None:
        self.store = store

    def extract_experience(self, source: dict[str, Any]) -> ExperienceRecord:
        summary = _safe_text(
            source.get("summary")
            or source.get("what_was_done")
            or source.get("findings")
            or source.get("text")
            or "",
            max_length=1000,
        )
        experience = ExperienceRecord(
            experience_id=f"exp-{uuid4().hex[:12]}",
            summary=summary,
            source_type=_safe_label(source.get("source_type", "final_safe_conclusion")),
            project=_safe_label(source.get("project", "global")),
            task_type=_safe_label(source.get("task_type", "workflow")),
            trigger_terms=sorted(_terms(" ".join([summary, str(source.get("trigger_terms", ""))])))[:12],
            evidence_strength=_bounded_float(source.get("evidence_strength", 0.7)),
            metadata={"safe_summary_only": True},
        )
        return self.store.add_experience(experience)

    def candidate_from_experiences(self, experiences: list[ExperienceRecord], *, title: str) -> SkillCandidate:
        safe_experiences = [item for item in experiences if item.evidence_strength >= 0.5 and item.safety_level == "safe"]
        if not safe_experiences:
            raise ValueError("insufficient safe experience evidence")
        summary = " ".join(item.summary for item in safe_experiences)[:1000]
        trigger_terms = sorted({term for item in safe_experiences for term in item.trigger_terms})[:16]
        candidate = SkillCandidate(
            candidate_id=f"sc-{uuid4().hex[:12]}",
            title=title,
            summary=summary,
            project=safe_experiences[0].project,
            task_type=safe_experiences[0].task_type,
            trigger_terms=trigger_terms,
            source_experience_ids=[item.experience_id for item in safe_experiences],
            test_suggestions=[
                "verify trigger matching",
                "verify safe input and output boundaries",
                "verify failure classification",
            ],
            reviewer_gate={"required": True, "status": "pending"},
            confidence=sum(item.evidence_strength for item in safe_experiences) / len(safe_experiences),
        )
        return self.store.add_candidate(candidate)

    def package_from_candidate(self, candidate: SkillCandidate, *, version: str = "0.1.0") -> SkillPackage:
        if candidate.status != "validated":
            raise ValueError("candidate must pass tests and reviewer gate before packaging")
        skill_id = _safe_label(candidate.title).replace("_", "-")[:60]
        skill_md = "\n".join(
            [
                "---",
                f"name: {skill_id}",
                f"description: {_safe_text(candidate.summary, max_length=200)}",
                "---",
                "",
                f"# {_safe_text(candidate.title, max_length=120)}",
                "",
                "## Trigger",
                ", ".join(candidate.trigger_terms) or "manual review",
                "",
                "## Steps",
                "1. Confirm the task matches the trigger and safety boundary.",
                "2. Load only the bounded SkillContext for the matched skill.",
                "3. Execute the documented workflow and record usage feedback.",
                "",
                "## Safety",
                "\n".join(f"- {item}" for item in SAFE_SKILL_BOUNDARIES),
                "",
                "## Validation",
                "\n".join(f"- {item}" for item in candidate.test_suggestions),
            ]
        )
        return SkillPackage(
            skill_id=skill_id,
            version=version,
            title=candidate.title,
            summary=candidate.summary,
            project=candidate.project,
            task_type=candidate.task_type,
            trigger_terms=candidate.trigger_terms,
            safety_level=candidate.safety_level,
            status="validated",
            skill_md=skill_md,
            tests=list(candidate.test_suggestions),
            source_candidate_id=candidate.candidate_id,
        )

    def review_candidate(self, candidate_id: str, *, tests_passed: bool, reviewer_passed: bool) -> SkillCandidate:
        candidate = self.store.get_candidate(candidate_id)
        if candidate is None:
            raise KeyError(candidate_id)
        candidate.status = "validated" if tests_passed and reviewer_passed else "rejected"
        candidate.reviewer_gate = {
            "required": True,
            "tests_passed": bool(tests_passed),
            "reviewer_passed": bool(reviewer_passed),
            "status": candidate.status,
        }
        return self.store.add_candidate(candidate)


class SkillMatcher:
    def __init__(self, store: FileSkillStore) -> None:
        self.store = store

    def match(self, query: SkillQuery) -> list[SkillPackage]:
        query_terms = _terms(" ".join([query.text, *query.trigger_terms]))
        matches: list[tuple[SkillPackage, float]] = []
        for record in self.store.list_registry():
            if record.status != "enabled":
                continue
            package = self.store.read_package(record.skill_id, record.version)
            if package.safety_level != query.safety_level:
                continue
            if package.project not in {query.project, "global"}:
                continue
            if package.task_type not in {query.task_type, "mixed", "workflow"}:
                continue
            package_terms = _terms(" ".join([package.summary, *package.trigger_terms, package.title]))
            explicit_terms = set(term.lower() for term in query.trigger_terms)
            score = len(query_terms & package_terms) + (2 * len(explicit_terms & package_terms)) + record.usage_score
            if score > 0:
                matches.append((package, score))
        matches.sort(key=lambda item: item[1], reverse=True)
        return [item for item, _ in matches[: query.top_k]]

    def build_pack(self, query: SkillQuery, *, pack_id: str | None = None) -> SkillPack:
        selected: list[SkillPackage] = []
        total = 0
        for package in self.match(query):
            size = estimate_context(package.summary)
            if selected and total + size > query.context_budget:
                continue
            selected.append(package)
            total += size
        return SkillPack(
            pack_id=pack_id or f"sp-{uuid4().hex[:12]}",
            query=query,
            skills=selected,
            estimated_context=total,
            context_budget=query.context_budget,
        )


def estimate_context(text: str) -> int:
    return max(1, len(re.findall(r"\w+|[\u4e00-\u9fff]", text)))


def _terms(text: str) -> set[str]:
    return {term.lower() for term in re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,}|[\u4e00-\u9fff]{2,}", text)}


def _valid_status(value: Any) -> str:
    status = _safe_label(value or "candidate")
    return status if status in SKILL_STATUSES else "candidate"


def _bounded_float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.5
    return min(max(number, 0.0), 1.0)


def _safe_label(value: Any) -> str:
    text = str(value).strip().lower().replace(" ", "_")
    text = re.sub(r"[^a-z0-9_.:-]", "", text)
    return text[:80] or "default"


def _safe_list(value: Any, *, max_length: int) -> list[str]:
    if not isinstance(value, list):
        return []
    return [_safe_text(item, max_length=max_length) for item in value if isinstance(item, str) and item.strip()]


def _safe_mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    safe: dict[str, Any] = {}
    for key, item in value.items():
        safe_key = _safe_label(key)
        if isinstance(item, str):
            safe[safe_key] = _safe_text(item, max_length=500)
        elif isinstance(item, (int, float, bool)) or item is None:
            safe[safe_key] = item
        elif isinstance(item, list):
            safe[safe_key] = _safe_list(item, max_length=200)
    return safe


def _safe_text(value: Any, *, max_length: int) -> str:
    text = str(value).strip()
    text = re.sub(r"[A-Za-z]:[\\/][^\s,;]+", "<redacted-path>", text)
    text = re.sub(
        r"(?i)(api[_-]?key|token|cookie|authorization|password|secret|localstorage)\s*[:=]\s*\S+",
        r"\1=<redacted>",
        text,
    )
    text = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer <redacted>", text)
    text = re.sub(r"```.*?```", "<redacted-source>", text, flags=re.DOTALL)
    if len(text) > max_length:
        return text[:max_length].rstrip() + "..."
    return text
