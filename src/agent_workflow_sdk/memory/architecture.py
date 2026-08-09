from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


FACT_STATUSES = {
    "candidate",
    "observed",
    "verified",
    "user_confirmed",
    "approved",
    "superseded",
    "rejected",
    "conflicted",
}

ACTIVE_FACT_STATUSES = {"observed", "verified", "user_confirmed", "approved"}
CONTEXT_MAX_BYTES = 48000

ROLE_CONTEXT_POLICY: dict[str, set[str]] = {
    "pm": {"pm", "user", "source_adapter"},
    "developer_consultant": {"developer_consultant", "source_adapter", "user"},
    "developer_executor": {"developer_executor", "source_adapter", "user"},
    "validator": {"validator", "source_adapter"},
    "reviewer": {"reviewer", "validator", "source_adapter", "user"},
}

REVIEWER_EXCLUDED_PRIVATE_ROLES = {"pm", "developer_consultant", "developer_executor"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _json_hash(value: Any) -> str:
    return _hash(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _safe_text(value: Any, *, max_length: int = 4000) -> str:
    text = str(value or "")
    return text[:max_length]


def _safe_label(value: Any, *, fallback: str = "") -> str:
    text = str(value or fallback).strip().lower().replace(" ", "_")
    return "".join(ch for ch in text if ch.isalnum() or ch in {"_", "-", "."}) or fallback


@dataclass(slots=True)
class TaskMemoryFact:
    fact_id: str
    task_id: str
    key: str
    value: Any
    category: str = "requirement"
    status: str = "observed"
    source_type: str = "user_message"
    source_ref: str = ""
    source_content_hash: str = ""
    author_role: str = "user"
    confidence: float = 0.8
    confirmed_by: str = ""
    version: int = 1
    supersedes: str = ""
    superseded_by: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.status = self.status if self.status in FACT_STATUSES else "observed"
        self.category = _safe_label(self.category, fallback="requirement")
        self.author_role = _safe_label(self.author_role, fallback="user")
        self.source_type = _safe_label(self.source_type, fallback="user_message")
        if not self.source_content_hash:
            self.source_content_hash = _json_hash(self.value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "task_id": self.task_id,
            "key": self.key,
            "value": self.value,
            "category": self.category,
            "status": self.status,
            "source_type": self.source_type,
            "source_ref": self.source_ref,
            "source_content_hash": self.source_content_hash,
            "author_role": self.author_role,
            "confidence": float(self.confidence),
            "confirmed_by": self.confirmed_by,
            "version": int(self.version),
            "supersedes": self.supersedes,
            "superseded_by": self.superseded_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskMemoryFact":
        return cls(
            fact_id=str(data["fact_id"]),
            task_id=str(data["task_id"]),
            key=str(data["key"]),
            value=data.get("value"),
            category=str(data.get("category", "requirement")),
            status=str(data.get("status", "observed")),
            source_type=str(data.get("source_type", "user_message")),
            source_ref=str(data.get("source_ref", "")),
            source_content_hash=str(data.get("source_content_hash", "")),
            author_role=str(data.get("author_role", "user")),
            confidence=float(data.get("confidence", 0.8)),
            confirmed_by=str(data.get("confirmed_by", "")),
            version=int(data.get("version", 1)),
            supersedes=str(data.get("supersedes", "")),
            superseded_by=str(data.get("superseded_by", "")),
            created_at=str(data.get("created_at") or _now()),
            updated_at=str(data.get("updated_at") or _now()),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class RolePrivateMemoryEntry:
    entry_id: str
    task_id: str
    role: str
    text: str
    visibility: str = "private"
    source_ref: str = ""
    created_at: str = field(default_factory=_now)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "task_id": self.task_id,
            "role": self.role,
            "text": self.text,
            "visibility": self.visibility,
            "source_ref": self.source_ref,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RolePrivateMemoryEntry":
        return cls(
            entry_id=str(data["entry_id"]),
            task_id=str(data["task_id"]),
            role=str(data["role"]),
            text=_safe_text(data.get("text", "")),
            visibility=str(data.get("visibility", "private")),
            source_ref=str(data.get("source_ref", "")),
            created_at=str(data.get("created_at") or _now()),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class MemoryAuditEvent:
    event_id: str
    task_id: str
    event_type: str
    actor_role: str
    target_ref: str = ""
    created_at: str = field(default_factory=_now)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "task_id": self.task_id,
            "event_type": self.event_type,
            "actor_role": self.actor_role,
            "target_ref": self.target_ref,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryAuditEvent":
        return cls(
            event_id=str(data["event_id"]),
            task_id=str(data["task_id"]),
            event_type=str(data["event_type"]),
            actor_role=str(data.get("actor_role", "")),
            target_ref=str(data.get("target_ref", "")),
            created_at=str(data.get("created_at") or _now()),
            metadata=dict(data.get("metadata", {})),
        )


class TaskMemoryArchitectureStore:
    """Task-scoped memory with explicit role visibility and append-only audit."""

    def __init__(self, root: str | Path, task_id: str) -> None:
        self.root = Path(root)
        self.task_id = task_id
        self.memory_dir = self.root / task_id / "memory_architecture"
        self.role_dir = self.memory_dir / "role_private"
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.role_dir.mkdir(parents=True, exist_ok=True)
        self.shared_facts_path = self.memory_dir / "shared_facts.jsonl"
        self.audit_path = self.memory_dir / "audit.jsonl"
        self.context_builds_path = self.memory_dir / "context_builds.jsonl"

    def add_fact(
        self,
        *,
        key: str,
        value: Any,
        category: str = "requirement",
        status: str = "observed",
        source_type: str = "user_message",
        source_ref: str = "",
        author_role: str = "user",
        confidence: float = 0.8,
        confirmed_by: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> TaskMemoryFact:
        fact = TaskMemoryFact(
            fact_id=f"fact-{uuid4().hex[:12]}",
            task_id=self.task_id,
            key=key,
            value=value,
            category=category,
            status=status,
            source_type=source_type,
            source_ref=source_ref,
            author_role=author_role,
            confidence=confidence,
            confirmed_by=confirmed_by,
            metadata=dict(metadata or {}),
        )
        facts = self.list_facts(include_inactive=True)
        facts.append(fact)
        self._write_jsonl(self.shared_facts_path, [item.to_dict() for item in facts])
        self.record_audit("fact_added", author_role, fact.fact_id, fact.to_dict())
        return fact

    def supersede_fact(
        self,
        old_fact_id: str,
        *,
        value: Any,
        actor_role: str,
        status: str = "observed",
        confirmed_by: str = "",
    ) -> TaskMemoryFact:
        facts = self.list_facts(include_inactive=True)
        old = next((fact for fact in facts if fact.fact_id == old_fact_id), None)
        if old is None:
            raise KeyError(old_fact_id)
        new_fact = TaskMemoryFact(
            fact_id=f"fact-{uuid4().hex[:12]}",
            task_id=self.task_id,
            key=old.key,
            value=value,
            category=old.category,
            status=status,
            source_type=old.source_type,
            source_ref=old.source_ref,
            author_role=actor_role,
            confidence=old.confidence,
            confirmed_by=confirmed_by,
            version=old.version + 1,
            supersedes=old.fact_id,
            metadata=dict(old.metadata),
        )
        old.status = "superseded"
        old.superseded_by = new_fact.fact_id
        old.updated_at = _now()
        facts.append(new_fact)
        self._write_jsonl(self.shared_facts_path, [item.to_dict() for item in facts])
        self.record_audit(
            "fact_superseded",
            actor_role,
            new_fact.fact_id,
            {"old_fact_id": old.fact_id, "new_fact_id": new_fact.fact_id},
        )
        return new_fact

    def list_facts(self, *, include_inactive: bool = False) -> list[TaskMemoryFact]:
        facts = [
            TaskMemoryFact.from_dict(row)
            for row in self._read_jsonl(self.shared_facts_path)
            if isinstance(row, dict) and row.get("task_id") == self.task_id
        ]
        if include_inactive:
            return facts
        return [
            fact
            for fact in facts
            if fact.status in ACTIVE_FACT_STATUSES and not fact.superseded_by
        ]

    def add_role_note(
        self,
        role: str,
        text: str,
        *,
        actor_role: str | None = None,
        source_ref: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> RolePrivateMemoryEntry:
        role = _safe_label(role, fallback="role")
        actor = _safe_label(actor_role or role, fallback=role)
        if actor != role:
            self.record_audit(
                "role_private_write_denied",
                actor,
                role,
                {"target_role": role, "reason": "actor may write only its own private memory"},
            )
            raise PermissionError(f"{actor} cannot write {role} private memory")
        entry = RolePrivateMemoryEntry(
            entry_id=f"rpm-{uuid4().hex[:12]}",
            task_id=self.task_id,
            role=role,
            text=_safe_text(text),
            source_ref=source_ref,
            metadata=dict(metadata or {}),
        )
        entries = self.list_role_notes(role)
        entries.append(entry)
        self._write_jsonl(self._role_path(role), [item.to_dict() for item in entries])
        self.record_audit("role_private_note_added", actor, entry.entry_id, entry.to_dict())
        return entry

    def list_role_notes(self, role: str) -> list[RolePrivateMemoryEntry]:
        role = _safe_label(role, fallback="role")
        return [
            RolePrivateMemoryEntry.from_dict(row)
            for row in self._read_jsonl(self._role_path(role))
            if isinstance(row, dict) and row.get("task_id") == self.task_id
        ]

    def build_context(
        self,
        role: str,
        *,
        include_private: bool = True,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        role = _safe_label(role, fallback="role")
        visible_authors = ROLE_CONTEXT_POLICY.get(role, {role, "source_adapter", "user"})
        all_facts = self.list_facts(include_inactive=True)
        active_facts = self.list_facts()
        superseded_filtered_count = len(all_facts) - len(active_facts)
        shared_facts = []
        seen_fact_ids: set[str] = set()
        duplicate_removed_count = 0
        for fact in active_facts:
            if not (
                fact.author_role in visible_authors
                or fact.status in {"user_confirmed", "approved", "verified"}
            ):
                continue
            if fact.fact_id in seen_fact_ids:
                duplicate_removed_count += 1
                continue
            seen_fact_ids.add(fact.fact_id)
            shared_facts.append(fact.to_dict())
        private_roles = {role}
        if role == "reviewer":
            private_roles = {"reviewer", "validator"}
        if role == "reviewer":
            private_roles -= REVIEWER_EXCLUDED_PRIVATE_ROLES
        private_notes: list[dict[str, Any]] = []
        seen_private_ids: set[str] = set()
        if include_private:
            for private_role in sorted(private_roles):
                for item in self.list_role_notes(private_role):
                    if item.entry_id in seen_private_ids:
                        duplicate_removed_count += 1
                        continue
                    seen_private_ids.add(item.entry_id)
                    private_notes.append(item.to_dict())
        included_private_roles = sorted({entry["role"] for entry in private_notes})
        excluded_private_roles = sorted(
            role_path.stem
            for role_path in self.role_dir.glob("*.jsonl")
            if role_path.stem not in included_private_roles
        )
        metadata = dict(extra or {})
        included_artifact_refs = [
            value
            for key, value in metadata.items()
            if key.endswith("_ref") or key.endswith("_refs")
        ]
        context_body = {
            "shared_facts": shared_facts,
            "role_private_memory": private_notes,
            "metadata": metadata,
        }
        estimated_bytes = len(json.dumps(context_body, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        truncated = estimated_bytes > CONTEXT_MAX_BYTES
        if truncated:
            private_notes = private_notes[: max(0, len(private_notes) // 2)]
            shared_facts = shared_facts[: max(1, len(shared_facts))]
        context = {
            "context_id": f"ctx-{uuid4().hex[:12]}",
            "task_id": self.task_id,
            "role": role,
            "shared_facts": shared_facts,
            "role_private_memory": private_notes,
            "included_fact_refs": [fact["fact_id"] for fact in shared_facts],
            "included_artifact_refs": included_artifact_refs,
            "included_private_roles": included_private_roles,
            "excluded_private_roles": excluded_private_roles,
            "superseded_filtered_count": superseded_filtered_count,
            "duplicate_removed_count": duplicate_removed_count,
            "estimated_bytes": estimated_bytes,
            "maximum_limit": CONTEXT_MAX_BYTES,
            "truncated": truncated,
            "cross_task_ref_count": sum(1 for fact in shared_facts if fact.get("task_id") != self.task_id)
            + sum(1 for entry in private_notes if entry.get("task_id") != self.task_id),
            "fact_version_hash": _json_hash(shared_facts),
            "built_at": _now(),
            "metadata": metadata,
        }
        self._append_jsonl(self.context_builds_path, context)
        self.record_audit(
            "context_built",
            role,
            context["context_id"],
            {
                "fact_count": len(shared_facts),
                "private_note_count": len(private_notes),
                "fact_version_hash": context["fact_version_hash"],
            },
        )
        return context

    def bind_approval_versions(self, approval_id: str, actor_role: str = "pm") -> dict[str, Any]:
        active = [fact.to_dict() for fact in self.list_facts()]
        record = {
            "approval_id": approval_id,
            "task_id": self.task_id,
            "bound_fact_ids": [fact["fact_id"] for fact in active],
            "fact_version_hash": _json_hash(active),
            "bound_at": _now(),
        }
        self.record_audit("approval_version_bound", actor_role, approval_id, record)
        return record

    def approval_invalidated(self, approval_record: dict[str, Any]) -> bool:
        active = [fact.to_dict() for fact in self.list_facts()]
        return approval_record.get("fact_version_hash") != _json_hash(active)

    def record_audit(
        self,
        event_type: str,
        actor_role: str,
        target_ref: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> MemoryAuditEvent:
        event = MemoryAuditEvent(
            event_id=f"mae-{uuid4().hex[:12]}",
            task_id=self.task_id,
            event_type=event_type,
            actor_role=actor_role,
            target_ref=target_ref,
            metadata=dict(metadata or {}),
        )
        self._append_jsonl(self.audit_path, event.to_dict())
        return event

    def list_audit_events(self) -> list[MemoryAuditEvent]:
        return [
            MemoryAuditEvent.from_dict(row)
            for row in self._read_jsonl(self.audit_path)
            if isinstance(row, dict) and row.get("task_id") == self.task_id
        ]

    def summary(self) -> dict[str, Any]:
        all_facts = self.list_facts(include_inactive=True)
        return {
            "task_id": self.task_id,
            "shared_fact_count": len(all_facts),
            "active_fact_count": len(self.list_facts()),
            "role_private_roles": sorted(path.stem for path in self.role_dir.glob("*.jsonl")),
            "audit_event_count": len(self.list_audit_events()),
            "context_build_count": len(self._read_jsonl(self.context_builds_path)),
        }

    def _role_path(self, role: str) -> Path:
        return self.role_dir / f"{_safe_label(role, fallback='role')}.jsonl"

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rows.append(json.loads(line))
        return rows

    @staticmethod
    def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
        path.write_text(text, encoding="utf-8")

    @classmethod
    def _append_jsonl(cls, path: Path, row: dict[str, Any]) -> None:
        rows = cls._read_jsonl(path)
        rows.append(row)
        cls._write_jsonl(path, rows)
