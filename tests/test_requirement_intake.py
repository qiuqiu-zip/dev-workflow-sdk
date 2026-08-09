from agent_workflow_sdk import (
    DEFAULT_REQUIREMENT_LINK_SAFETY_BOUNDARIES,
    build_requirement_source,
    build_requirement_link_intake,
    build_unified_requirement_intake,
    extract_requirement_link,
)


def test_extract_requirement_link_accepts_cn_labeled_input():
    assert (
        extract_requirement_link("\u9700\u6c42\u94fe\u63a5\uff1ahttps://example.test/req")
        == "https://example.test/req"
    )
    assert (
        extract_requirement_link("\u505a\u8fd9\u4e2a: https://example.test/a,")
        == "https://example.test/a"
    )


def test_build_requirement_link_intake_parses_content_and_defaults():
    intake = build_requirement_link_intake(
        "\u505a\u8fd9\u4e2a: https://example.test/feature",
        content=(
            "Title: Requirement link intake\n"
            "Background: Users paste a requirement link.\n"
            "Goal: Capture the link and prepare a safe handoff.\n"
            "Scope: CLI dry-run entry\n"
            "Acceptance: Artifact is written\n"
            "Risk: linked page may require login\n"
            "Question: who approves workspace writes?\n"
        ),
    )

    assert intake.intake_status == "ready_for_readonly_handoff"
    assert intake.requirement_link == "https://example.test/feature"
    assert intake.goals == ["Capture the link and prepare a safe handoff."]
    assert intake.acceptance_criteria == ["Artifact is written"]
    assert intake.default_safety_boundaries == DEFAULT_REQUIREMENT_LINK_SAFETY_BOUNDARIES
    assert intake.handoff["next_stage"] == "read_only_investigation"
    assert intake.to_contract_seed_content()["frozen_ready"] is True


def test_build_requirement_link_intake_parses_markdown_expected_effect():
    intake = build_requirement_link_intake(
        "Requirement link: https://linear.example.test/issue/AI-200/demo",
        content=(
            "# RTMS COSCO mapping\n"
            "## 需求目标\n"
            "- Import COSCO package units.\n"
            "## 期望效果\n"
            "- cartons maps to Carton\n"
            "- pieces maps to Piece\n"
        ),
        source="linear",
    )

    assert intake.intake_status == "ready_for_readonly_handoff"
    assert intake.goals == ["Import COSCO package units."]
    assert intake.acceptance_criteria == [
        "cartons maps to Carton",
        "pieces maps to Piece",
    ]


def test_build_requirement_link_intake_classifies_empty_content_blocker():
    intake = build_requirement_link_intake("https://example.test/locked")

    assert intake.intake_status == "blocked"
    assert intake.blocker == "link_content_unavailable"
    assert intake.resume_point == "provide_safe_requirement_summary_or_fetch_with_auth"
    assert intake.handoff["next_stage"] == "blocked"
    assert intake.to_contract_seed_content()["frozen_ready"] is False


def test_build_requirement_link_intake_classifies_login_required_content():
    intake = build_requirement_link_intake(
        "https://example.test/locked",
        content="Sign in to continue.",
    )

    assert intake.blocker == "link_requires_login"
    assert intake.resume_point == "provide_safe_requirement_summary_or_authorized_reader"


def test_build_requirement_link_intake_classifies_unsupported_scheme():
    intake = build_requirement_link_intake("Requirement link: ftp://example.test/req")

    assert intake.blocker == "unsupported_link_scheme"
    assert intake.resume_point == "provide_http_or_https_requirement_link"


def test_build_requirement_link_intake_classifies_insufficient_content():
    intake = build_requirement_link_intake(
        "https://example.test/thin",
        content="A short page without actionable requirement detail.",
    )

    assert intake.blocker == "insufficient_requirement_content"
    assert intake.resume_point == "provide_goal_scope_and_acceptance_summary"


def test_unified_intake_prompt_ready_for_readonly_investigation():
    result = build_unified_requirement_intake(
        build_requirement_source(
            kind="free_text",
            content=(
                "Title: COSCO package mapping\n"
                "Problem: COSCO export needs negative package unit handling.\n"
                "Expected effect: produce a read-only change plan.\n"
                "Acceptance: change_plan explains the mapping and safety boundary.\n"
            ),
            project_profile="common-park",
        )
    )

    assert result.status == "READY_FOR_READONLY_INVESTIGATION"
    assert result.normalized_requirement is not None
    assert result.normalized_requirement.title == "COSCO package mapping"
    assert "change_plan explains" in result.normalized_requirement.acceptance_criteria[0]


def test_unified_intake_single_line_labels_are_ready():
    result = build_unified_requirement_intake(
        build_requirement_source(
            kind="free_text",
            content=(
                "Title: SDK intake smoke; Problem: Verify unified entry; "
                "Expected effect: pause at HumanApproval; "
                "Acceptance: change_plan generated"
            ),
            project_profile="common-park",
        )
    )

    assert result.status == "READY_FOR_READONLY_INVESTIGATION"
    assert result.normalized_requirement is not None
    assert result.normalized_requirement.title == "SDK intake smoke"
    assert result.normalized_requirement.acceptance_criteria == [
        "change_plan generated"
    ]


def test_unified_intake_chinese_readonly_audit_is_ready():
    result = build_unified_requirement_intake(
        build_requirement_source(
            kind="free_text",
            content=(
                "请只读审查当前 agent-workflow-sdk 的 PM intake lifecycle 文档、"
                "release packaging 文档和 handoff 文档是否与实际 CLI help 保持一致，"
                "重点检查 start/status/artifacts/approve/resume、"
                "python -m agent_workflow_sdk、common-park/fake 安全边界、"
                "Linear URL adapter 口径是否一致。只输出发现和改造计划，不修改代码。"
            ),
            project_profile="common-park",
        )
    )

    assert result.status == "READY_FOR_READONLY_INVESTIGATION"
    assert result.normalized_requirement is not None
    assert result.normalized_requirement.suggested_task_type == "investigation"
    assert "workspace_write" in result.normalized_requirement.acceptance_criteria[-2]
    assert "docs/pm-intake-lifecycle.md" in result.normalized_requirement.target_hints
    assert "docs/release-packaging.md" in result.normalized_requirement.target_hints
    assert "docs/handoff-20260703.md" in result.normalized_requirement.target_hints


def test_unified_intake_chinese_short_readonly_audit_is_ready():
    result = build_unified_requirement_intake(
        build_requirement_source(
            kind="free_text",
            content=(
                "请只读检查 README 和 docs 里的 Quickstart 是否与 "
                "agent-workflow start/status/artifacts/approve/resume --help 一致，"
                "不修改代码，只输出发现和计划。"
            ),
            project_profile="common-park",
        )
    )

    assert result.status == "READY_FOR_READONLY_INVESTIGATION"
    assert result.normalized_requirement is not None
    assert result.normalized_requirement.suggested_task_type == "investigation"


def test_unified_intake_english_readonly_audit_is_ready():
    result = build_unified_requirement_intake(
        build_requirement_source(
            kind="free_text",
            content=(
                "Read-only review the docs against agent-workflow "
                "start/status/artifacts/approve/resume help output. "
                "Do not modify code. Output findings and a change plan only."
            ),
            project_profile="common-park",
        )
    )

    assert result.status == "READY_FOR_READONLY_INVESTIGATION"
    assert result.normalized_requirement is not None
    assert result.normalized_requirement.suggested_task_type == "investigation"


def test_unified_intake_vague_prompt_needs_clarification():
    result = build_unified_requirement_intake(
        build_requirement_source(kind="free_text", content="帮我优化一下")
    )

    assert result.status == "NEEDS_CLARIFICATION"
    assert result.clarification_questions
    assert result.recommended_workflow == "clarify_before_investigation"


def test_unified_intake_unsupported_url_blocks_without_fabricating_content():
    result = build_unified_requirement_intake(
        build_requirement_source(kind="url", url="https://example.test/issue")
    )

    assert result.status == "BLOCKED"
    assert result.blockers == ["unsupported_url_source"]
    assert result.normalized_requirement is None
