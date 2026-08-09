from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


MEMORY_TYPES = {
    "working",
    "task",
    "episodic",
    "project",
    "semantic",
    "procedural",
    "graph",
}
MEMORY_STATUSES = {"candidate", "approved", "rejected", "deprecated"}
SAFE_MEMORY_BOUNDARIES = [
    "safe_to_load must be true before model context inclusion",
    "do not include raw source, full logs, or local absolute paths",
    "do not include authentication or secret material",
    "prefer compact summaries over raw evidence",
    "human approval is required before write-stage memory promotion when configured",
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(slots=True)
class MemoryLink:
    source_id: str
    target_id: str
    relation: str = "related"
    weight: float = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "target_id": self.target_id,
            "relation": self.relation,
            "weight": float(self.weight),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryLink":
        return cls(
            source_id=str(data["source_id"]),
            target_id=str(data["target_id"]),
            relation=str(data.get("relation", "related")),
            weight=float(data.get("weight", 1.0)),
            metadata=_safe_mapping(data.get("metadata", {})),
        )


GraphEdge = MemoryLink


@dataclass(slots=True)
class MemoryItem:
    memory_id: str
    text: str
    memory_type: str
    scope: str = "global"
    status: str = "approved"
    safety: str = "safe"
    confidence: float = 0.5
    keywords: list[str] = field(default_factory=list)
    source_ref: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    expires_at: str | None = None
    safe_to_load: bool = True
    links: list[MemoryLink] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "text": self.text,
            "memory_type": self.memory_type,
            "scope": self.scope,
            "status": self.status,
            "safety": self.safety,
            "confidence": float(self.confidence),
            "keywords": list(self.keywords),
            "source_ref": self.source_ref,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "safe_to_load": bool(self.safe_to_load),
            "links": [link.to_dict() for link in self.links],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryItem":
        return cls(
            memory_id=str(data["memory_id"]),
            text=_safe_text(data.get("text", ""), max_length=4000),
            memory_type=_valid_type(data.get("memory_type", "semantic")),
            scope=_safe_label(data.get("scope", "global")),
            status=_valid_status(data.get("status", "approved")),
            safety=_safe_label(data.get("safety", "safe")),
            confidence=_bounded_float(data.get("confidence", 0.5)),
            keywords=_safe_list(data.get("keywords", []), max_length=80),
            source_ref=_safe_text(data.get("source_ref", ""), max_length=200),
            created_at=str(data.get("created_at") or _now()),
            updated_at=str(data.get("updated_at") or _now()),
            expires_at=data.get("expires_at"),
            safe_to_load=bool(data.get("safe_to_load", True)),
            links=[
                MemoryLink.from_dict(item)
                for item in data.get("links", [])
                if isinstance(item, dict)
            ],
            metadata=_safe_mapping(data.get("metadata", {})),
        )

    def decayed_confidence(self, *, now: str | None = None) -> float:
        if self.status == "deprecated":
            return min(self.confidence, 0.2)
        if self.expires_at and self.expires_at <= (now or _now()):
            return min(self.confidence, 0.1)
        return self.confidence


@dataclass(slots=True)
class MemoryCandidate:
    candidate_id: str
    text: str
    memory_type: str = "semantic"
    scope: str = "global"
    source_ref: str = ""
    confidence: float = 0.5
    safety: str = "safe"
    keywords: list[str] = field(default_factory=list)
    status: str = "candidate"
    review_notes: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "text": self.text,
            "memory_type": self.memory_type,
            "scope": self.scope,
            "source_ref": self.source_ref,
            "confidence": float(self.confidence),
            "safety": self.safety,
            "keywords": list(self.keywords),
            "status": self.status,
            "review_notes": self.review_notes,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryCandidate":
        return cls(
            candidate_id=str(data["candidate_id"]),
            text=_safe_text(data.get("text", ""), max_length=4000),
            memory_type=_valid_type(data.get("memory_type", "semantic")),
            scope=_safe_label(data.get("scope", "global")),
            source_ref=_safe_text(data.get("source_ref", ""), max_length=200),
            confidence=_bounded_float(data.get("confidence", 0.5)),
            safety=_safe_label(data.get("safety", "safe")),
            keywords=_safe_list(data.get("keywords", []), max_length=80),
            status=_safe_label(data.get("status", "candidate")),
            review_notes=_safe_text(data.get("review_notes", ""), max_length=500),
            metadata=_safe_mapping(data.get("metadata", {})),
        )

    def promote(self, *, memory_id: str | None = None) -> MemoryItem:
        return MemoryItem(
            memory_id=memory_id or f"mem-{self.candidate_id}",
            text=self.text,
            memory_type=self.memory_type,
            scope=self.scope,
            status="approved",
            safety=self.safety,
            confidence=self.confidence,
            keywords=list(self.keywords),
            source_ref=self.source_ref,
            safe_to_load=self.safety == "safe",
            metadata={"promoted_from": self.candidate_id, **self.metadata},
        )


@dataclass(slots=True)
class MemoryUsageEvent:
    event_id: str
    memory_id: str
    query_id: str
    stage_id: str = ""
    used_at: str = field(default_factory=_now)
    outcome: str = "loaded"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "memory_id": self.memory_id,
            "query_id": self.query_id,
            "stage_id": self.stage_id,
            "used_at": self.used_at,
            "outcome": self.outcome,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryUsageEvent":
        return cls(
            event_id=str(data["event_id"]),
            memory_id=str(data["memory_id"]),
            query_id=str(data.get("query_id", "")),
            stage_id=_safe_label(data.get("stage_id", "")),
            used_at=str(data.get("used_at") or _now()),
            outcome=_safe_label(data.get("outcome", "loaded")),
            metadata=_safe_mapping(data.get("metadata", {})),
        )


@dataclass(slots=True)
class MemoryQuery:
    text: str = ""
    scopes: list[str] = field(default_factory=list)
    memory_types: list[str] = field(default_factory=list)
    statuses: list[str] = field(default_factory=lambda: ["approved"])
    safety: list[str] = field(default_factory=lambda: ["safe"])
    min_confidence: float = 0.0
    top_k: int = 5
    token_budget: int = 800
    include_graph: bool = True
    require_safe_to_load: bool = True
    use_vector_fallback: bool = True
    query_id: str = field(default_factory=lambda: f"mq-{uuid4().hex[:12]}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "scopes": list(self.scopes),
            "memory_types": list(self.memory_types),
            "statuses": list(self.statuses),
            "safety": list(self.safety),
            "min_confidence": float(self.min_confidence),
            "top_k": int(self.top_k),
            "token_budget": int(self.token_budget),
            "include_graph": bool(self.include_graph),
            "require_safe_to_load": bool(self.require_safe_to_load),
            "use_vector_fallback": bool(self.use_vector_fallback),
            "query_id": self.query_id,
        }


@dataclass(slots=True)
class MemoryRetrievalResult:
    query: MemoryQuery
    items: list[MemoryItem]
    scores: dict[str, float] = field(default_factory=dict)
    graph_edges: list[MemoryLink] = field(default_factory=list)
    omitted: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query.to_dict(),
            "items": [item.to_dict() for item in self.items],
            "scores": dict(self.scores),
            "graph_edges": [edge.to_dict() for edge in self.graph_edges],
            "omitted": [dict(item) for item in self.omitted],
        }


@dataclass(slots=True)
class MemoryPack:
    pack_id: str
    query: MemoryQuery
    items: list[MemoryItem]
    token_budget: int
    estimated_tokens: int
    safety_boundaries: list[str] = field(default_factory=lambda: list(SAFE_MEMORY_BOUNDARIES))
    graph_edges: list[MemoryLink] = field(default_factory=list)
    skill_candidates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "query": self.query.to_dict(),
            "items": [
                {
                    "memory_id": item.memory_id,
                    "memory_type": item.memory_type,
                    "scope": item.scope,
                    "summary": _safe_text(item.text, max_length=1000),
                    "keywords": list(item.keywords),
                    "confidence": item.decayed_confidence(),
                    "source_ref": _safe_text(item.source_ref, max_length=200),
                }
                for item in self.items
            ],
            "token_budget": self.token_budget,
            "estimated_tokens": self.estimated_tokens,
            "safety_boundaries": list(self.safety_boundaries),
            "graph_edges": [edge.to_dict() for edge in self.graph_edges],
            "skill_candidates": [dict(item) for item in self.skill_candidates],
        }


class FileMemoryStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.memory_dir = self.root / "memory"
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.items_path = self.memory_dir / "items.jsonl"
        self.candidates_path = self.memory_dir / "candidates.jsonl"
        self.links_path = self.memory_dir / "links.jsonl"
        self.usage_path = self.memory_dir / "usage.jsonl"

    def upsert_item(self, item: MemoryItem) -> MemoryItem:
        self._validate_id(item.memory_id, "memory_id")
        existing = {existing.memory_id: existing for existing in self.list_items()}
        item.updated_at = _now()
        existing[item.memory_id] = item
        self._write_jsonl(self.items_path, [value.to_dict() for value in existing.values()])
        for link in item.links:
            self.add_link(link)
        return item

    def list_items(self) -> list[MemoryItem]:
        return [
            MemoryItem.from_dict(row)
            for row in self._read_jsonl(self.items_path)
            if isinstance(row, dict)
        ]

    def get_item(self, memory_id: str) -> MemoryItem | None:
        self._validate_id(memory_id, "memory_id")
        return next((item for item in self.list_items() if item.memory_id == memory_id), None)

    def deprecate_item(self, memory_id: str, *, reason: str = "") -> MemoryItem:
        item = self.get_item(memory_id)
        if item is None:
            raise KeyError(memory_id)
        item.status = "deprecated"
        item.safe_to_load = False
        item.metadata["deprecation_reason"] = _safe_text(reason, max_length=500)
        return self.upsert_item(item)

    def decay_item(self, memory_id: str, *, factor: float = 0.5, reason: str = "") -> MemoryItem:
        item = self.get_item(memory_id)
        if item is None:
            raise KeyError(memory_id)
        item.confidence = _bounded_float(item.confidence * _bounded_float(factor))
        if reason:
            item.metadata["decay_reason"] = _safe_text(reason, max_length=500)
        return self.upsert_item(item)

    def supersede_item(self, old_memory_id: str, new_item: MemoryItem) -> MemoryItem:
        promoted = self.upsert_item(new_item)
        old = self.deprecate_item(old_memory_id, reason=f"superseded by {promoted.memory_id}")
        self.add_link(MemoryLink(old.memory_id, promoted.memory_id, relation="superseded_by"))
        return promoted

    def add_candidate(self, candidate: MemoryCandidate) -> MemoryCandidate:
        self._validate_id(candidate.candidate_id, "candidate_id")
        candidates = {
            existing.candidate_id: existing for existing in self.list_candidates()
        }
        candidates[candidate.candidate_id] = candidate
        self._write_jsonl(
            self.candidates_path, [value.to_dict() for value in candidates.values()]
        )
        return candidate

    def list_candidates(self) -> list[MemoryCandidate]:
        return [
            MemoryCandidate.from_dict(row)
            for row in self._read_jsonl(self.candidates_path)
            if isinstance(row, dict)
        ]

    def review_candidate(
        self,
        candidate_id: str,
        decision: str,
        *,
        notes: str = "",
    ) -> MemoryItem | MemoryCandidate:
        self._validate_id(candidate_id, "candidate_id")
        candidates = {
            candidate.candidate_id: candidate for candidate in self.list_candidates()
        }
        candidate = candidates.get(candidate_id)
        if candidate is None:
            raise KeyError(candidate_id)
        decision = decision.lower().strip()
        candidate.review_notes = _safe_text(notes, max_length=500)
        if decision == "promote":
            candidate.status = "approved"
            candidates[candidate_id] = candidate
            self._write_jsonl(
                self.candidates_path, [value.to_dict() for value in candidates.values()]
            )
            return self.upsert_item(candidate.promote())
        if decision in {"reject", "rejected"}:
            candidate.status = "rejected"
            candidates[candidate_id] = candidate
            self._write_jsonl(
                self.candidates_path, [value.to_dict() for value in candidates.values()]
            )
            return candidate
        raise ValueError("decision must be promote or reject")

    def add_link(self, link: MemoryLink) -> MemoryLink:
        self._validate_id(link.source_id, "source_id")
        self._validate_id(link.target_id, "target_id")
        links = self.list_links()
        key = (link.source_id, link.target_id, link.relation)
        if not any((item.source_id, item.target_id, item.relation) == key for item in links):
            links.append(link)
            self._write_jsonl(self.links_path, [item.to_dict() for item in links])
        return link

    def list_links(self) -> list[MemoryLink]:
        return [
            MemoryLink.from_dict(row)
            for row in self._read_jsonl(self.links_path)
            if isinstance(row, dict)
        ]

    def record_usage(self, event: MemoryUsageEvent) -> MemoryUsageEvent:
        self._append_jsonl(self.usage_path, event.to_dict())
        return event

    def list_usage(self) -> list[MemoryUsageEvent]:
        return [
            MemoryUsageEvent.from_dict(row)
            for row in self._read_jsonl(self.usage_path)
            if isinstance(row, dict)
        ]

    @staticmethod
    def _validate_id(value: str, field_name: str) -> None:
        if not re.match(r"^[A-Za-z0-9_.:-]+$", value):
            raise ValueError(f"{field_name} contains unsupported characters")

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    @staticmethod
    def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows),
            encoding="utf-8",
        )

    @staticmethod
    def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


class MemoryRetriever:
    def __init__(self, store: FileMemoryStore, vector_adapter: "DeterministicVectorAdapter | None" = None) -> None:
        self.store = store
        self.vector_adapter = vector_adapter or DeterministicVectorAdapter()

    def retrieve(self, query: MemoryQuery) -> MemoryRetrievalResult:
        candidates = self._filtered_items(query)
        query_terms = _terms(query.text)
        scored = [
            (item, self._score(item, query_terms, query))
            for item in candidates
        ]
        scored.sort(key=lambda pair: pair[1], reverse=True)
        selected: list[MemoryItem] = []
        omitted: list[dict[str, Any]] = []
        token_count = 0
        token_budget = max(1, int(query.token_budget))
        for item, score in scored:
            if score <= 0 and query.text:
                omitted.append({"memory_id": item.memory_id, "reason": "score_below_query"})
                continue
            item_tokens = estimate_tokens(item.text)
            if item_tokens > token_budget:
                omitted.append({"memory_id": item.memory_id, "reason": "token_budget"})
                continue
            if token_count + item_tokens > token_budget:
                omitted.append({"memory_id": item.memory_id, "reason": "token_budget"})
                continue
            selected.append(item)
            token_count += item_tokens
            if len(selected) >= query.top_k:
                break

        edges = self._graph_edges_for(selected) if query.include_graph else []
        if query.include_graph and len(selected) < query.top_k:
            selected_ids = {item.memory_id for item in selected}
            for edge in edges:
                neighbor_id = edge.target_id if edge.source_id in selected_ids else edge.source_id
                if neighbor_id in selected_ids:
                    continue
                neighbor = self.store.get_item(neighbor_id)
                if neighbor and self._matches_filters(neighbor, query):
                    neighbor_tokens = estimate_tokens(neighbor.text)
                    if (
                        neighbor_tokens > token_budget
                        or token_count + neighbor_tokens > token_budget
                    ):
                        omitted.append({"memory_id": neighbor.memory_id, "reason": "token_budget"})
                        continue
                    selected.append(neighbor)
                    selected_ids.add(neighbor.memory_id)
                    token_count += neighbor_tokens
                    if len(selected) >= query.top_k:
                        break

        result = MemoryRetrievalResult(
            query=query,
            items=selected,
            scores={item.memory_id: score for item, score in scored},
            graph_edges=edges,
            omitted=omitted,
        )
        for item in selected:
            self.store.record_usage(
                MemoryUsageEvent(
                    event_id=f"mu-{uuid4().hex[:12]}",
                    memory_id=item.memory_id,
                    query_id=query.query_id,
                    outcome="loaded",
                )
            )
        return result

    def build_pack(self, query: MemoryQuery, *, pack_id: str | None = None) -> MemoryPack:
        result = self.retrieve(query)
        estimated = sum(estimate_tokens(item.text) for item in result.items)
        return MemoryPack(
            pack_id=pack_id or f"mp-{uuid4().hex[:12]}",
            query=query,
            items=result.items,
            token_budget=query.token_budget,
            estimated_tokens=estimated,
            graph_edges=result.graph_edges,
            skill_candidates=skill_candidate_seeds(result.items),
        )

    def _filtered_items(self, query: MemoryQuery) -> list[MemoryItem]:
        return [
            item for item in self.store.list_items()
            if self._matches_filters(item, query)
        ]

    def _matches_filters(self, item: MemoryItem, query: MemoryQuery) -> bool:
        if query.require_safe_to_load and not item.safe_to_load:
            return False
        if query.scopes and item.scope not in query.scopes:
            return False
        if query.memory_types and item.memory_type not in query.memory_types:
            return False
        if query.statuses and item.status not in query.statuses:
            return False
        if query.safety and item.safety not in query.safety:
            return False
        return item.decayed_confidence() >= query.min_confidence

    def _score(self, item: MemoryItem, query_terms: set[str], query: MemoryQuery) -> float:
        if not query_terms:
            return item.decayed_confidence()
        haystack = _terms(" ".join([item.text, *item.keywords, item.scope, item.memory_type]))
        overlap = len(query_terms & haystack)
        bm25_like = overlap / math.sqrt(max(len(haystack), 1))
        keyword_boost = len(query_terms & set(item.keywords)) * 0.25
        vector_score = (
            self.vector_adapter.similarity(query.text, item.text)
            if query.use_vector_fallback
            else 0.0
        )
        return bm25_like + keyword_boost + vector_score * 0.2 + item.decayed_confidence() * 0.1

    def _graph_edges_for(self, selected: list[MemoryItem]) -> list[MemoryLink]:
        ids = {item.memory_id for item in selected}
        return [
            edge for edge in self.store.list_links()
            if edge.source_id in ids or edge.target_id in ids
        ]


class GraphMemory:
    def __init__(self, store: FileMemoryStore) -> None:
        self.store = store

    def add_edge(self, source_id: str, target_id: str, relation: str = "related") -> MemoryLink:
        return self.store.add_link(MemoryLink(source_id, target_id, relation=relation))

    def one_hop(self, memory_id: str) -> list[MemoryItem]:
        neighbors: list[MemoryItem] = []
        for edge in self.store.list_links():
            if edge.source_id == memory_id:
                item = self.store.get_item(edge.target_id)
            elif edge.target_id == memory_id:
                item = self.store.get_item(edge.source_id)
            else:
                item = None
            if item is not None:
                neighbors.append(item)
        return neighbors


class DeterministicVectorAdapter:
    """Small deterministic stand-in for embedding similarity in local tests."""

    def embed(self, text: str) -> dict[str, float]:
        terms = _terms(_safe_text(text, max_length=4000))
        if not terms:
            return {}
        weight = 1.0 / math.sqrt(len(terms))
        return {term: weight for term in terms}

    def similarity(self, left: str, right: str) -> float:
        left_vec = self.embed(left)
        right_vec = self.embed(right)
        if not left_vec or not right_vec:
            return 0.0
        return sum(left_vec.get(term, 0.0) * right_vec.get(term, 0.0) for term in left_vec)


def extract_memory_candidates(
    text: str,
    *,
    source_ref: str = "",
    scope: str = "global",
    memory_type: str = "semantic",
) -> list[MemoryCandidate]:
    safe_text = _safe_text(text, max_length=6000)
    chunks = [
        chunk.strip(" -\t")
        for chunk in re.split(r"[\n.;]+", safe_text)
        if len(chunk.strip()) >= 24
    ]
    candidates: list[MemoryCandidate] = []
    for chunk in chunks[:20]:
        candidates.append(
            MemoryCandidate(
                candidate_id=f"mc-{uuid4().hex[:12]}",
                text=chunk[:500],
                memory_type=_valid_type(memory_type),
                scope=_safe_label(scope),
                source_ref=_safe_text(source_ref, max_length=200),
                confidence=0.6,
                safety="safe",
                keywords=sorted(_terms(chunk))[:12],
            )
        )
    return candidates


def skill_candidate_seeds(items: list[MemoryItem]) -> list[dict[str, Any]]:
    seeds: list[dict[str, Any]] = []
    for item in items:
        if item.memory_type in {"procedural", "semantic"} and item.safe_to_load:
            seeds.append(
                {
                    "source_memory_id": item.memory_id,
                    "title": "Skill candidate from memory",
                    "summary": _safe_text(item.text, max_length=240),
                    "keywords": list(item.keywords[:8]),
                    "status": "candidate_material",
                }
            )
    return seeds


def estimate_tokens(text: str) -> int:
    return max(1, len(re.findall(r"\w+|[\u4e00-\u9fff]", text)))


def _terms(text: str) -> set[str]:
    return {
        term.lower()
        for term in re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,}|[\u4e00-\u9fff]{2,}", text)
    }


def _valid_type(value: Any) -> str:
    text = _safe_label(value or "semantic")
    return text if text in MEMORY_TYPES else "semantic"


def _valid_status(value: Any) -> str:
    text = _safe_label(value or "approved")
    return text if text in MEMORY_STATUSES else "approved"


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
    if len(text) > max_length:
        return text[:max_length].rstrip() + "..."
    return text
