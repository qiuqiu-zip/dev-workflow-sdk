import pytest

from agent_workflow_sdk import (
    Artifact,
    ContextBuilder,
    ExperienceToSkillCompiler,
    FileArtifactStore,
    FileSkillStore,
    SkillMatcher,
    SkillQuery,
    SkillUsageEvent,
    TaskSession,
)
from tests.helpers import workspace_temp_dir


def _validated_package(store, *, title, summary, project="global", task_type="workflow"):
    compiler = ExperienceToSkillCompiler(store)
    experience = compiler.extract_experience(
        {
            "source_type": "final_safe_conclusion",
            "summary": summary,
            "project": project,
            "task_type": task_type,
            "trigger_terms": [title],
            "evidence_strength": 0.9,
        }
    )
    candidate = compiler.candidate_from_experiences([experience], title=title)
    reviewed = compiler.review_candidate(
        candidate.candidate_id,
        tests_passed=True,
        reviewer_passed=True,
    )
    package = compiler.package_from_candidate(reviewed)
    store.register_package(package)
    store.update_status(package.skill_id, package.version, "enabled")
    return package


def test_compiler_extracts_safe_experience_and_requires_reviewer_gate():
    with workspace_temp_dir() as temp_dir:
        store = FileSkillStore(temp_dir)
        compiler = ExperienceToSkillCompiler(store)
        experience = compiler.extract_experience(
            {
                "source_type": "review_findings",
                "summary": (
                    r"Use bounded readback. token=secret and C:\Users\admin\secret.py "
                    "must not enter generated skills. ```python\nprint('raw')\n```"
                ),
                "project": "sdk",
                "task_type": "workflow",
                "evidence_strength": 0.8,
            }
        )
        candidate = compiler.candidate_from_experiences(
            [experience],
            title="Playwright supervision readback",
        )

        assert "token=<redacted>" in experience.summary
        assert "<redacted-path>" in candidate.summary
        assert "<redacted-source>" in candidate.summary
        assert candidate.status == "candidate"
        assert "verify trigger matching" in candidate.test_suggestions
        with pytest.raises(ValueError, match="reviewer gate"):
            compiler.package_from_candidate(candidate)

        rejected = compiler.review_candidate(
            candidate.candidate_id,
            tests_passed=True,
            reviewer_passed=False,
        )
        assert rejected.status == "rejected"
        with pytest.raises(ValueError, match="reviewer gate"):
            compiler.package_from_candidate(rejected)


def test_registry_lifecycle_enable_disable_deprecate_and_version_upgrade():
    with workspace_temp_dir() as temp_dir:
        store = FileSkillStore(temp_dir)
        package = _validated_package(
            store,
            title="Requirement Link Skill Matcher",
            summary=(
                "Requirement link intake should call the skill matcher and avoid "
                "forcing a complex template when a safe snapshot is enough."
            ),
            project="sdk",
            task_type="workflow",
        )

        assert (temp_dir / "skills" / "packages" / package.skill_id / package.version / "SKILL.md").exists()
        enabled = next(item for item in store.list_registry() if item.skill_id == package.skill_id)
        assert enabled.status == "enabled"
        assert enabled.enabled_at is not None

        disabled = store.update_status(
            package.skill_id,
            package.version,
            "disabled",
            reason="manual_test_disable",
        )
        assert disabled.status == "disabled"
        assert disabled.disabled_reason == "manual_test_disable"

        deprecated = store.update_status(package.skill_id, package.version, "deprecated")
        assert deprecated.status == "deprecated"

        upgraded = store.version_package(
            package.skill_id,
            package.version,
            "0.2.0",
            summary="Requirement link entrypoint invokes only matched skills.",
        )
        assert upgraded.version == "0.2.0"
        assert upgraded.summary == "Requirement link entrypoint invokes only matched skills."
        assert store.update_status(upgraded.skill_id, upgraded.version, "enabled").status == "enabled"


def test_registry_refuses_enable_before_validated():
    with workspace_temp_dir() as temp_dir:
        store = FileSkillStore(temp_dir)
        compiler = ExperienceToSkillCompiler(store)
        experience = compiler.extract_experience(
            {"summary": "Local artifact unavailable cannot be treated as pass."}
        )
        candidate = compiler.candidate_from_experiences([experience], title="Artifact unavailable rule")
        candidate.status = "candidate"
        store.add_candidate(candidate)
        reviewed = compiler.review_candidate(
            candidate.candidate_id,
            tests_passed=True,
            reviewer_passed=True,
        )
        package = compiler.package_from_candidate(reviewed)
        record = store.register_package(package)
        record.status = "candidate"
        store._write_jsonl(store.registry_path, [record.to_dict()])

        with pytest.raises(ValueError, match="validated"):
            store.update_status(package.skill_id, package.version, "enabled")


def test_matcher_loads_only_enabled_matched_skills_and_builds_bounded_pack():
    with workspace_temp_dir() as temp_dir:
        store = FileSkillStore(temp_dir)
        _validated_package(
            store,
            title="Model id rule",
            summary="Use exact codex spark model support checks for GPT-5.3-Codex-Spark.",
            project="sdk",
            task_type="workflow",
        )
        l3_package = _validated_package(
            store,
            title="L3 summary cannot pass",
            summary="A L3 category summary alone cannot produce final PASS for supervision.",
            project="sdk",
            task_type="workflow",
        )
        unavailable = _validated_package(
            store,
            title="Local artifact unavailable cannot pass",
            summary="local_artifact_unavailable must remain non-terminal until evidence exists.",
            project="sdk",
            task_type="workflow",
        )
        store.update_status(unavailable.skill_id, unavailable.version, "disabled")

        matcher = SkillMatcher(store)
        query = SkillQuery(
            text="Need supervision result; L3 category summary cannot pass.",
            project="sdk",
            task_type="workflow",
            trigger_terms=["L3", "PASS"],
            top_k=1,
            context_budget=12,
        )
        matches = matcher.match(query)
        assert [item.skill_id for item in matches] == [l3_package.skill_id]

        pack = matcher.build_pack(query, pack_id="pack-l3")
        assert pack.pack_id == "pack-l3"
        assert [item.skill_id for item in pack.skills] == [l3_package.skill_id]
        assert pack.estimated_context <= pack.context_budget
        assert unavailable.skill_id not in [item.skill_id for item in pack.skills]


def test_usage_feedback_downgrades_bad_enabled_skill():
    with workspace_temp_dir() as temp_dir:
        store = FileSkillStore(temp_dir)
        package = _validated_package(
            store,
            title="Memory pack bounded injection",
            summary="Memory Pack must inject only matched summaries, never a whole store.",
        )

        store.record_usage(
            SkillUsageEvent(
                event_id="usage-bad",
                skill_id=package.skill_id,
                matched_correctly=False,
                saved_context_budget=False,
                caused_rework=True,
                reviewer_rejected=True,
            )
        )

        record = next(item for item in store.list_registry() if item.skill_id == package.skill_id)
        assert record.status == "disabled"
        assert record.disabled_reason == "poor_usage_feedback"


def test_skill_pack_enters_context_package_without_raw_skill_body():
    with workspace_temp_dir() as temp_dir:
        skill_store = FileSkillStore(temp_dir / "skill-store")
        package = _validated_package(
            skill_store,
            title="Local artifact unavailable cannot pass",
            summary=r"Do not pass on unavailable artifact. password=secret C:\secret\file.py",
            project="sdk",
            task_type="workflow",
        )
        pack = SkillMatcher(skill_store).build_pack(
            SkillQuery(
                text="unavailable artifact cannot pass",
                project="sdk",
                task_type="workflow",
            )
        )
        assert package.skill_id in [item.skill_id for item in pack.skills]

        artifact_store = FileArtifactStore(temp_dir / "artifacts")
        artifact_store.write_artifact(
            Artifact(
                task_id="task-skill",
                artifact_id="skill_pack",
                stage_id="skill_matcher",
                name="skill_pack",
                kind="skill_pack",
                schema="skill_pack",
                content={"skill_pack": pack.to_dict(), "raw_skill_body": package.skill_md},
            )
        )
        task = TaskSession(task_id="task-skill", current_stage="plan")

        context = ContextBuilder(artifact_store).build(
            task,
            "plan",
            {
                "role": "planner",
                "runner": "deterministic_planner",
                "inputs": ["skill_pack"],
                "outputs": ["plan"],
            },
        )

        memory = context.context_memory
        assert memory is not None
        skill_pack = memory.skill_pack
        assert skill_pack["skills"][0]["skill_id"] == package.skill_id
        assert "skill_md" not in skill_pack["skills"][0]
        summary = skill_pack["skills"][0]["summary"]
        assert "password=<redacted>" in summary
        assert "<redacted-path>" in summary
