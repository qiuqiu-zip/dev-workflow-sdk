from agent_workflow_sdk import (
    Artifact,
    ContextBuilder,
    DeterministicVectorAdapter,
    FileMemoryStore,
    FileArtifactStore,
    GraphMemory,
    MemoryCandidate,
    MemoryItem,
    MemoryLink,
    MemoryQuery,
    MemoryRetriever,
    MemoryUsageEvent,
    TaskSession,
    build_requirement_link_intake,
    extract_memory_candidates,
)
from tests.helpers import workspace_temp_dir


def test_file_memory_store_round_trips_items_and_filters_safe_query():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        store.upsert_item(
            MemoryItem(
                memory_id="mem-safe",
                text="Requirement links should become safe intake artifacts.",
                memory_type="semantic",
                scope="sdk",
                keywords=["requirement", "intake"],
                confidence=0.9,
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-unsafe",
                text="Unsafe material should not load.",
                memory_type="semantic",
                scope="sdk",
                safety="unsafe",
                safe_to_load=False,
            )
        )

        result = MemoryRetriever(store).retrieve(
            MemoryQuery(text="requirement intake", scopes=["sdk"])
        )

        assert [item.memory_id for item in result.items] == ["mem-safe"]
        assert store.list_usage()[0].memory_id == "mem-safe"


def test_memory_pack_respects_token_budget_and_creates_skill_seeds():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        store.upsert_item(
            MemoryItem(
                memory_id="mem-proc",
                text="When a route is repeated, capture it as procedural memory.",
                memory_type="procedural",
                scope="sdk",
                keywords=["route", "procedural"],
                confidence=1.0,
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-long",
                text=" ".join(["large"] * 100),
                memory_type="semantic",
                scope="sdk",
                confidence=1.0,
            )
        )

        pack = MemoryRetriever(store).build_pack(
            MemoryQuery(text="route procedural", token_budget=20, top_k=5)
        )

        assert [item.memory_id for item in pack.items] == ["mem-proc"]
        assert pack.estimated_tokens <= 20
        assert pack.skill_candidates[0]["source_memory_id"] == "mem-proc"
        assert "raw source" in " ".join(pack.safety_boundaries)


def test_memory_pack_omits_first_item_that_exceeds_token_budget():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        store.upsert_item(
            MemoryItem(
                memory_id="mem-huge",
                text=" ".join(["budget"] * 50),
                memory_type="semantic",
                scope="sdk",
                keywords=["budget"],
                confidence=1.0,
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-small",
                text="budget guard",
                memory_type="semantic",
                scope="sdk",
                keywords=["budget"],
                confidence=0.9,
            )
        )

        result = MemoryRetriever(store).retrieve(
            MemoryQuery(text="budget", scopes=["sdk"], token_budget=5, top_k=5)
        )
        pack = MemoryRetriever(store).build_pack(
            MemoryQuery(text="budget", scopes=["sdk"], token_budget=5, top_k=5)
        )

        assert [item.memory_id for item in result.items] == ["mem-small"]
        assert {"memory_id": "mem-huge", "reason": "token_budget"} in result.omitted
        assert pack.estimated_tokens <= pack.token_budget


def test_skill_candidate_seed_sanitizes_direct_memory_text():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        store.upsert_item(
            MemoryItem(
                memory_id="mem-secret-route",
                text=r"Repeat route with token=abc C:\Users\admin\secret.py localStorage=xyz",
                memory_type="procedural",
                scope="sdk",
                keywords=["route"],
                confidence=1.0,
            )
        )

        pack = MemoryRetriever(store).build_pack(
            MemoryQuery(text="route", scopes=["sdk"], token_budget=50)
        )
        seed_summary = pack.to_dict()["skill_candidates"][0]["summary"]

        assert "token=<redacted>" in seed_summary
        assert "localStorage=<redacted>" in seed_summary
        assert "<redacted-path>" in seed_summary
        assert "secret.py" not in seed_summary


def test_graph_memory_one_hop_expands_related_memory():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        store.upsert_item(
            MemoryItem(
                memory_id="mem-a",
                text="Memory pack entrypoint",
                memory_type="semantic",
                scope="sdk",
                keywords=["memory"],
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-b",
                text="Graph neighbor expands context.",
                memory_type="semantic",
                scope="sdk",
                keywords=["neighbor"],
            )
        )
        graph = GraphMemory(store)
        graph.add_edge("mem-a", "mem-b", relation="supports")

        neighbors = graph.one_hop("mem-a")
        result = MemoryRetriever(store).retrieve(
            MemoryQuery(text="memory", top_k=2, include_graph=True)
        )

        assert [item.memory_id for item in neighbors] == ["mem-b"]
        assert {item.memory_id for item in result.items} == {"mem-a", "mem-b"}


def test_candidate_extract_review_promote_reject_and_deprecate():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        candidates = extract_memory_candidates(
            "Use read-only investigation before workspace write. Promote stable routes.",
            source_ref="local-summary",
            scope="sdk",
            memory_type="procedural",
        )
        candidate = store.add_candidate(candidates[0])

        promoted = store.review_candidate(candidate.candidate_id, "promote")
        assert isinstance(promoted, MemoryItem)
        assert promoted.status == "approved"
        assert promoted.safe_to_load is True

        rejected = store.add_candidate(
            MemoryCandidate(
                candidate_id="candidate-reject",
                text="Reject this candidate after review.",
                memory_type="semantic",
            )
        )
        rejected = store.review_candidate(rejected.candidate_id, "reject")
        assert isinstance(rejected, MemoryCandidate)
        assert rejected.status == "rejected"

        deprecated = store.deprecate_item(promoted.memory_id, reason="superseded")
        assert deprecated.status == "deprecated"
        assert deprecated.safe_to_load is False


def test_memory_models_round_trip_with_safe_redaction():
    item = MemoryItem.from_dict(
        {
            "memory_id": "mem-model",
            "text": r"Use token=abc C:\secret\file.py localStorage=abc Bearer xyz",
            "memory_type": "working",
            "scope": "sdk",
            "confidence": 2,
            "links": [
                {"source_id": "mem-model", "target_id": "mem-other", "relation": "supports"}
            ],
            "metadata": {"raw_path": r"C:\private\a.py", "count": 2},
        }
    )
    candidate = MemoryCandidate.from_dict(
        {
            "candidate_id": "candidate-model",
            "text": "Candidate memory survives round trip.",
            "memory_type": "task",
        }
    )
    usage = MemoryUsageEvent.from_dict(
        {"event_id": "usage-a", "memory_id": "mem-model", "query_id": "query-a"}
    )

    item_dict = item.to_dict()

    assert item.memory_type == "working"
    assert item.confidence == 1.0
    assert "<redacted-path>" in item.text
    assert "token=<redacted>" in item.text
    assert "localStorage=<redacted>" in item.text
    assert "Bearer <redacted>" in item.text
    assert item_dict["links"][0]["relation"] == "supports"
    assert candidate.to_dict()["memory_type"] == "task"
    assert usage.to_dict()["query_id"] == "query-a"


def test_retrieval_filters_ranking_vector_fallback_expiry_and_low_confidence():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        store.upsert_item(
            MemoryItem(
                memory_id="mem-exact",
                text="Requirement intake memory pack handoff",
                memory_type="semantic",
                scope="sdk",
                keywords=["intake", "handoff"],
                confidence=0.9,
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-low",
                text="Requirement intake weak memory",
                memory_type="semantic",
                scope="sdk",
                confidence=0.1,
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-expired",
                text="Expired requirement intake memory",
                memory_type="semantic",
                scope="sdk",
                confidence=0.9,
                expires_at="2000-01-01T00:00:00+00:00",
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-other-project",
                text="Other project memory",
                memory_type="semantic",
                scope="other",
                confidence=1.0,
            )
        )

        result = MemoryRetriever(store).retrieve(
                MemoryQuery(
                    text="requirement intake handoff",
                    scopes=["sdk"],
                    min_confidence=0.0,
                    top_k=5,
                )
            )

        assert [item.memory_id for item in result.items][:2] == ["mem-exact", "mem-low"]
        assert result.scores["mem-exact"] > result.scores["mem-low"]
        assert DeterministicVectorAdapter().similarity("intake handoff", "intake") > 0


def test_pack_blocks_unsafe_deprecated_expired_raw_evidence_and_graph_budget():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        store.upsert_item(
            MemoryItem(
                memory_id="mem-safe",
                text=r"Safe summary token=abc C:\workspace\secret.py localStorage=abc",
                memory_type="procedural",
                scope="sdk",
                keywords=["safe"],
                confidence=1.0,
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-neighbor-long",
                text=" ".join(["neighbor"] * 100),
                memory_type="semantic",
                scope="sdk",
                keywords=["neighbor"],
                confidence=1.0,
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-deprecated",
                text="Deprecated memory must not load.",
                memory_type="semantic",
                scope="sdk",
                status="deprecated",
                safe_to_load=False,
            )
        )
        store.add_link(MemoryLink("mem-safe", "mem-neighbor-long", "related"))

        pack = MemoryRetriever(store).build_pack(
            MemoryQuery(text="safe", scopes=["sdk"], top_k=3, token_budget=20)
        )
        pack_dict = pack.to_dict()
        packed_text = str(pack_dict)

        assert [item["memory_id"] for item in pack_dict["items"]] == ["mem-safe"]
        assert pack_dict["estimated_tokens"] <= pack_dict["token_budget"]
        assert "<redacted-path>" in packed_text
        assert "token=<redacted>" in packed_text
        assert "localStorage=<redacted>" in packed_text
        assert "mem-deprecated" not in packed_text
        assert "mem-neighbor-long" not in [item["memory_id"] for item in pack_dict["items"]]


def test_supersede_decay_usage_and_cli_safe_statuses():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        store.upsert_item(
            MemoryItem(
                memory_id="mem-old",
                text="Old guidance",
                memory_type="semantic",
                scope="sdk",
                confidence=0.8,
            )
        )
        store.supersede_item(
            "mem-old",
            MemoryItem(
                memory_id="mem-new",
                text="New guidance",
                memory_type="semantic",
                scope="sdk",
                confidence=1.0,
            ),
        )
        decayed = store.decay_item("mem-new", factor=0.25, reason="stale evidence")
        result = MemoryRetriever(store).retrieve(MemoryQuery(text="guidance", scopes=["sdk"]))

        assert store.get_item("mem-old").status == "deprecated"  # type: ignore[union-attr]
        assert decayed.confidence == 0.25
        assert [edge.relation for edge in store.list_links()] == ["superseded_by"]
        assert [item.memory_id for item in result.items] == ["mem-new"]
        assert store.list_usage()


def test_requirement_link_intake_to_bounded_memory_pack_context_dogfood():
    with workspace_temp_dir() as temp_dir:
        store = FileMemoryStore(temp_dir)
        artifact_store = FileArtifactStore(temp_dir)
        intake = build_requirement_link_intake(
            raw_input="需求链接：https://example.test/feature",
            content=(
                "Goal: Add requirement link memory handoff.\n"
                "Acceptance: bounded pack enters read-only investigation."
            ),
            source="test",
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-req-link",
                text="Requirement link intake should create a bounded memory pack for read-only investigation.",
                memory_type="semantic",
                scope="sdk",
                keywords=["requirement", "link", "memory", "handoff"],
                confidence=0.95,
            )
        )
        store.upsert_item(
            MemoryItem(
                memory_id="mem-unrelated",
                text="Unrelated project deployment note.",
                memory_type="semantic",
                scope="other",
                confidence=1.0,
            )
        )
        pack = MemoryRetriever(store).build_pack(
                MemoryQuery(
                    text=intake.summary,
                    scopes=["sdk"],
                top_k=2,
                token_budget=40,
            ),
            pack_id="pack-dogfood",
        )
        artifact_store.write_artifact(
            Artifact(
                task_id="task-dogfood",
                artifact_id="memory_pack",
                stage_id="memory",
                name="memory_pack",
                kind="memory_pack",
                schema="memory_pack",
                content={"memory_pack": pack.to_dict()},
            )
        )

        context = ContextBuilder(artifact_store).build(
            TaskSession(task_id="task-dogfood", current_stage="investigate"),
            "investigate",
            {
                "role": "investigator",
                "runner": "codex_readonly",
                "inputs": ["memory_pack"],
                "outputs": ["code_investigation"],
            },
        )

        memory_pack = context.context_memory.memory_pack
        assert memory_pack["pack_id"] == "pack-dogfood"
        assert memory_pack["estimated_tokens"] <= memory_pack["token_budget"]
        assert [item["memory_id"] for item in memory_pack["items"]] == ["mem-req-link"]
        assert "mem-unrelated" not in str(memory_pack)
        assert len(store.list_items()) == 2
