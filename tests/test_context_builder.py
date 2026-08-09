from agent_workflow_sdk import Artifact, ContextBuilder, FileArtifactStore, TaskSession
from tests.helpers import workspace_temp_dir


def test_context_builder_loads_only_declared_inputs():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        allowed = Artifact(
            task_id="task-a",
            artifact_id="input-one",
            stage_id="plan",
            name="input",
            kind="json",
            content={"value": 1},
        )
        extra = Artifact(
            task_id="task-a",
            artifact_id="input-two",
            stage_id="plan",
            name="extra",
            kind="json",
            content={"value": 2},
        )
        store.write_artifact(allowed)
        store.write_artifact(extra)
        task = TaskSession(task_id="task-a", current_stage="execute")

        context = ContextBuilder(store).build(
            task,
            "execute",
            {
                "role": "executor",
                "runner": "mock",
                "sandbox": "workspace_write",
                "inputs": ["input-one"],
                "outputs": ["result"],
                "allowed_artifact_schemas": ["implementation_result"],
                "requires_approval": True,
                "requires_browser": False,
                "requires_external_api": False,
            },
        )

        assert context.task_id == "task-a"
        assert context.stage_id == "execute"
        assert context.runner == "mock"
        assert context.sandbox == "workspace_write"
        assert context.requires_approval is True
        assert context.requires_browser is False
        assert context.requires_external_api is False
        assert context.allowed_artifact_schemas == ["implementation_result"]
        assert "write_declared_outputs" in context.role_allowed_actions
        assert "call_external_api" in context.role_forbidden_actions
        assert [artifact.artifact_id for artifact in context.input_artifacts] == [
            "input-one"
        ]
        assert context.expected_outputs == ["result"]


def test_context_builder_builds_safe_task_local_context_memory():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        requirement = Artifact(
            task_id="task-a",
            artifact_id="requirement_snapshot",
            stage_id="input",
            name="requirement_snapshot",
            kind="requirement_snapshot",
            schema="requirement_snapshot",
            content={
                "summary": "Inspect common-park flow",
                "constraints": [
                    "read-only",
                    r"token=super-secret",
                    r"avoid C:\Users\admin\secret.txt",
                ],
                "target_files": [
                    "src/crawler_platform/flow_closure.py",
                    r"C:\Users\admin\private.js",
                ],
                "feature_keywords": ["plan_lock"],
                "must_inspect_paths": ["examples/local_html_list.json"],
                "target_manifest": [
                    {
                        "path": "examples/local_html_list.json",
                        "required": True,
                        "exists": True,
                        "readable": True,
                        "line_count": 20,
                        "preview": ["raw source should not be copied"],
                        "feature_keyword_hits": {"plan_lock": True},
                    }
                ],
            },
        )
        blocker = Artifact(
            task_id="task-a",
            artifact_id="investigate-incomplete_report",
            stage_id="investigate",
            name="incomplete_report",
            kind="incomplete_report",
            schema="incomplete_report",
            content={
                "reason": "Need resume",
                "resume_point": "PlaywrightOnlyReadbackResume",
                "log": "full logs should not be copied",
            },
        )
        store.write_artifact(requirement)
        store.write_artifact(blocker)
        task = TaskSession(
            task_id="task-a",
            current_stage="plan",
            metadata={"context_memory": {"blocker": "old blocker"}},
        )

        context = ContextBuilder(store).build(
            task,
            "plan",
            {
                "role": "planner",
                "runner": "deterministic_planner",
                "inputs": ["requirement_snapshot", "investigate-incomplete_report"],
                "outputs": ["investigation_plan"],
            },
        )

        memory = context.context_memory
        assert memory is not None
        assert memory.requirement_summary == "Inspect common-park flow"
        assert memory.constraints == [
            "read-only",
            "token=<redacted>",
            "avoid <redacted-path>",
        ]
        assert memory.target_files == ["src/crawler_platform/flow_closure.py", "<redacted-path>"]
        assert memory.feature_keywords == ["plan_lock"]
        assert memory.must_inspect_paths == ["examples/local_html_list.json"]
        assert memory.blocker == "old blocker"
        assert memory.resume_point == "PlaywrightOnlyReadbackResume"
        assert memory.target_manifest == [
            {
                "path": "examples/local_html_list.json",
                "required": True,
                "exists": True,
                "readable": True,
                "line_count": 20,
                "feature_keyword_hits": {"plan_lock": True},
            }
        ]
        assert "preview" not in memory.target_manifest[0]
        assert "log" not in memory.to_dict()
        assert context.metadata["context_memory"] == memory.to_dict()


def test_context_builder_uses_requirement_link_intake_snapshot():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-link",
                artifact_id="requirement_snapshot",
                stage_id="requirement_intake",
                name="requirement_snapshot",
                kind="requirement_snapshot",
                schema="requirement_snapshot",
                content={
                    "source": "cli",
                    "summary": "Build a safe requirement link entry.",
                    "constraints": [
                        "start in read_only mode",
                        "require human approval before workspace_write",
                    ],
                    "blocker": "link_content_unavailable",
                    "resume_point": "provide_safe_requirement_summary_or_fetch_with_auth",
                    "handoff": {"next_stage": "blocked"},
                },
            )
        )
        task = TaskSession(task_id="task-link", current_stage="blocked")

        context = ContextBuilder(store).build(
            task,
            "blocked",
            {
                "role": "planner",
                "runner": "deterministic_planner",
                "inputs": ["requirement_snapshot"],
                "outputs": ["resume_state"],
            },
        )

        assert context.context_memory is not None
        assert (
            context.context_memory.requirement_summary
            == "Build a safe requirement link entry."
        )
        assert "start in read_only mode" in context.context_memory.constraints
        assert context.context_memory.blocker == "link_content_unavailable"
        assert (
            context.context_memory.resume_point
            == "provide_safe_requirement_summary_or_fetch_with_auth"
        )


def test_context_builder_carries_safe_memory_pack():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-memory",
                artifact_id="memory_pack",
                stage_id="memory",
                name="memory_pack",
                kind="memory_pack",
                schema="memory_pack",
                content={
                    "memory_pack": {
                        "pack_id": "pack-a",
                        "token_budget": 80,
                        "estimated_tokens": 12,
                        "safety_boundaries": ["Do not include raw source content."],
                        "items": [
                            {
                                "memory_id": "mem-a",
                                "memory_type": "semantic",
                                "scope": "sdk",
                                "summary": "Use bounded memory retrieval.",
                                "keywords": ["memory", "retrieval"],
                            }
                        ],
                        "graph_edges": [
                            {
                                "source_id": "mem-a",
                                "target_id": "mem-b",
                                "relation": "supports",
                            }
                        ],
                        "skill_candidates": [
                            {
                                "source_memory_id": "mem-a",
                                "title": "Memory route",
                                "summary": r"Use token=abc C:\secret\file.py",
                                "status": "candidate_material",
                            }
                        ],
                    }
                },
            )
        )
        task = TaskSession(task_id="task-memory", current_stage="plan")

        context = ContextBuilder(store).build(
            task,
            "plan",
            {
                "role": "planner",
                "runner": "deterministic_planner",
                "inputs": ["memory_pack"],
                "outputs": ["investigation_plan"],
            },
        )

        assert context.context_memory is not None
        assert context.context_memory.memory_pack["pack_id"] == "pack-a"
        assert context.context_memory.memory_pack["items"][0]["memory_id"] == "mem-a"
        assert (
            context.context_memory.memory_pack["graph_edges"][0]["relation"]
            == "supports"
        )
        skill_summary = context.context_memory.memory_pack["skill_candidates"][0][
            "summary"
        ]
        assert "token=<redacted>" in skill_summary
        assert "<redacted-path>" in skill_summary
