from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


LONG_TERM_SCOPES = {"user", "project"}
LONG_TERM_TYPES = {"stable_preference", "safety_rule", "project_profile"}
LONG_TERM_STATUSES = {"candidate", "approved", "rejected", "superseded", "revoked"}
PROMOTER_ROLES = {"system", "memory_maintainer", "human"}
SAFETY_RULE_WRITERS = {"system", "human"}
SENSITIVE_RE = re.compile(
    r"(api[_-]?key|token|secret|password|bearer\s+[a-z0-9._-]+|lin_api_[a-z0-9]+)",
    re.I,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _safe_label(value: str, fallback: str = "") -> str:
    text = str(value or fallback).strip().lower().replace(" ", "_")
    return "".join(ch for ch in text if ch.isalnum() or ch in {"_", "-", "."}) or fallback


@dataclass(slots=True)
class LongTermMemoryRecord:
    memory_id: str
    scope: str
    memory_type: str
    text: str
    status: str = "candidate"
    project_profile: str = ""
    provenance: dict[str, Any] = field(default_factory=dict)
    schema_version: int = 1
    version: int = 1
    promoted_by: str = ""
    supersedes: str = ""
    superseded_by: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "scope": self.scope,
            "memory_type": self.memory_type,
            "text": self.text,
            "status": self.status,
            "project_profile": self.project_profile,
            "provenance": dict(self.provenance),
            "schema_version": self.schema_version,
            "version": self.version,
            "promoted_by": self.promoted_by,
            "supersedes": self.supersedes,
            "superseded_by": self.superseded_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LongTermMemoryRecord":
        return cls(
            memory_id=str(data["memory_id"]),
            scope=_safe_label(str(data.get("scope", "user")), "user"),
            memory_type=_safe_label(str(data.get("memory_type", "stable_preference")), "stable_preference"),
            text=str(data.get("text", ""))[:4000],
            status=_safe_label(str(data.get("status", "candidate")), "candidate"),
            project_profile=_safe_label(str(data.get("project_profile", ""))),
            provenance=dict(data.get("provenance", {})),
            schema_version=int(data.get("schema_version", 1)),
            version=int(data.get("version", 1)),
            promoted_by=str(data.get("promoted_by", "")),
            supersedes=str(data.get("supersedes", "")),
            superseded_by=str(data.get("superseded_by", "")),
            created_at=str(data.get("created_at") or _now()),
            updated_at=str(data.get("updated_at") or _now()),
        )


class LongTermMemoryPermissionError(PermissionError):
    pass


class LongTermMemorySafetyError(ValueError):
    pass


class LongTermMemoryStore:
    """Explicit long-term user/project memory independent from task memory."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.memory_dir = self.root / "long_term_memory"
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.records_path = self.memory_dir / "records.jsonl"
        self.audit_path = self.memory_dir / "audit.jsonl"

    def propose(
        self,
        *,
        scope: str,
        memory_type: str,
        text: str,
        actor_role: str,
        project_profile: str = "",
        provenance: dict[str, Any] | None = None,
    ) -> LongTermMemoryRecord:
        self._validate_scope_and_type(scope, memory_type)
        self._reject_sensitive(text)
        record = LongTermMemoryRecord(
            memory_id=f"ltm-{uuid4().hex[:12]}",
            scope=_safe_label(scope, "user"),
            memory_type=_safe_label(memory_type, "stable_preference"),
            text=text[:4000],
            status="candidate",
            project_profile=_safe_label(project_profile),
            provenance=dict(provenance or {}),
        )
        records = self.list_records(include_inactive=True)
        records.append(record)
        self._write_records(records)
        self._audit("candidate_created", actor_role, record.memory_id, record.to_dict())
        return record

    def promote(self, memory_id: str, *, actor_role: str) -> LongTermMemoryRecord:
        if actor_role not in PROMOTER_ROLES:
            self._audit("promotion_rejected_permission", actor_role, memory_id, {})
            raise LongTermMemoryPermissionError("only explicit memory promotion roles may promote long-term memory")
        records = self.list_records(include_inactive=True)
        record = self._find(records, memory_id)
        if record.memory_type == "safety_rule" and actor_role not in SAFETY_RULE_WRITERS:
            self._audit("promotion_rejected_safety_rule_permission", actor_role, memory_id, {})
            raise LongTermMemoryPermissionError("PM/Consultant/Executor/Reviewer cannot directly promote safety rules")
        if record.status != "candidate":
            raise ValueError("only candidate memories can be promoted")
        record.status = "approved"
        record.promoted_by = actor_role
        record.updated_at = _now()
        self._write_records(records)
        self._audit("candidate_promoted", actor_role, memory_id, record.to_dict())
        return record

    def reject(self, memory_id: str, *, actor_role: str, reason: str = "") -> LongTermMemoryRecord:
        records = self.list_records(include_inactive=True)
        record = self._find(records, memory_id)
        record.status = "rejected"
        record.updated_at = _now()
        record.provenance["rejection_reason"] = reason[:500]
        self._write_records(records)
        self._audit("candidate_rejected", actor_role, memory_id, {"reason": reason[:500]})
        return record

    def supersede(
        self,
        old_memory_id: str,
        *,
        text: str,
        actor_role: str,
        provenance: dict[str, Any] | None = None,
    ) -> LongTermMemoryRecord:
        if actor_role not in PROMOTER_ROLES:
            raise LongTermMemoryPermissionError("only promotion roles may supersede long-term memory")
        self._reject_sensitive(text)
        records = self.list_records(include_inactive=True)
        old = self._find(records, old_memory_id)
        new_record = LongTermMemoryRecord(
            memory_id=f"ltm-{uuid4().hex[:12]}",
            scope=old.scope,
            memory_type=old.memory_type,
            text=text[:4000],
            status="approved",
            project_profile=old.project_profile,
            provenance={**old.provenance, **dict(provenance or {})},
            version=old.version + 1,
            promoted_by=actor_role,
            supersedes=old.memory_id,
        )
        old.status = "superseded"
        old.superseded_by = new_record.memory_id
        old.updated_at = _now()
        records.append(new_record)
        self._write_records(records)
        self._audit("memory_superseded", actor_role, new_record.memory_id, {"old_memory_id": old.memory_id})
        return new_record

    def revoke(self, memory_id: str, *, actor_role: str, reason: str = "") -> LongTermMemoryRecord:
        if actor_role not in PROMOTER_ROLES:
            raise LongTermMemoryPermissionError("only promotion roles may revoke long-term memory")
        records = self.list_records(include_inactive=True)
        record = self._find(records, memory_id)
        record.status = "revoked"
        record.updated_at = _now()
        record.provenance["revoke_reason"] = reason[:500]
        self._write_records(records)
        self._audit("memory_revoked", actor_role, memory_id, {"reason": reason[:500]})
        return record

    def active_context(self, *, scopes: list[str], project_profile: str = "") -> dict[str, Any]:
        normalized_scopes = {_safe_label(scope, "user") for scope in scopes}
        profile = _safe_label(project_profile)
        active = [
            item
            for item in self.list_records()
            if item.scope in normalized_scopes
            and not item.superseded_by
            and (not item.project_profile or not profile or item.project_profile == profile)
        ]
        return {
            "long_term_memory_dir": str(self.memory_dir),
            "schema_version": 1,
            "records": [item.to_dict() for item in active],
            "record_refs": [item.memory_id for item in active],
            "audit_path": str(self.audit_path),
        }

    def list_records(self, *, include_inactive: bool = False) -> list[LongTermMemoryRecord]:
        records = [LongTermMemoryRecord.from_dict(row) for row in self._read_jsonl(self.records_path)]
        if include_inactive:
            return records
        return [record for record in records if record.status == "approved" and not record.superseded_by]

    def list_audit(self) -> list[dict[str, Any]]:
        return self._read_jsonl(self.audit_path)

    def _validate_scope_and_type(self, scope: str, memory_type: str) -> None:
        if _safe_label(scope, "user") not in LONG_TERM_SCOPES:
            raise ValueError("scope must be user or project")
        if _safe_label(memory_type, "stable_preference") not in LONG_TERM_TYPES:
            raise ValueError("memory_type must be stable_preference, safety_rule, or project_profile")

    @staticmethod
    def _reject_sensitive(text: str) -> None:
        if SENSITIVE_RE.search(text):
            raise LongTermMemorySafetyError("sensitive credential-like content cannot be stored in long-term memory")

    @staticmethod
    def _find(records: list[LongTermMemoryRecord], memory_id: str) -> LongTermMemoryRecord:
        for record in records:
            if record.memory_id == memory_id:
                return record
        raise KeyError(memory_id)

    def _audit(self, event_type: str, actor_role: str, target_ref: str, metadata: dict[str, Any]) -> None:
        self._append_jsonl(
            self.audit_path,
            {
                "event_id": f"ltma-{uuid4().hex[:12]}",
                "event_type": event_type,
                "actor_role": actor_role,
                "target_ref": target_ref,
                "created_at": _now(),
                "metadata": metadata,
            },
        )

    def _write_records(self, records: list[LongTermMemoryRecord]) -> None:
        self._write_jsonl(self.records_path, [record.to_dict() for record in records])

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    @staticmethod
    def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows), encoding="utf-8")

    @classmethod
    def _append_jsonl(cls, path: Path, row: dict[str, Any]) -> None:
        rows = cls._read_jsonl(path)
        rows.append(row)
        cls._write_jsonl(path, rows)


def file_sha256(path: str | Path) -> str:
    target = Path(path)
    if not target.exists():
        return ""
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
