from pathlib import Path

from tools.generate_desktop_visible_function_baseline import ROOT, build_baseline


REQUIRED_FIELDS = {
    "page_control",
    "page",
    "visible_when",
    "enabled_when",
    "formal_api_sdk_service",
    "event_sse",
    "store",
    "positive_case",
    "illegal_state_negative",
    "ui_before_after",
    "restart_recovery",
    "positive_evidence",
    "negative_evidence",
    "restart_evidence",
    "result",
}


def test_visible_function_baseline_covers_every_source_control_expression():
    baseline = build_baseline()
    rows = baseline["controls"]

    assert baseline["source_expression_count"] > 0
    assert baseline["expanded_control_count"] == len(rows)
    assert len({row["page_control"] for row in rows}) == len(rows)
    assert all(REQUIRED_FIELDS <= row.keys() for row in rows)
    assert all(row["positive_evidence"] for row in rows)
    assert all(row["negative_evidence"] for row in rows)
    assert all(row["restart_evidence"] for row in rows)
    assert all(row["result"] == "PASS" for row in rows)
    assert baseline["unimplemented_count"] == 0
    assert baseline["inert_count"] == 0
    assert baseline["unverified_count"] == 0


def test_visible_function_evidence_references_exist():
    baseline = build_baseline()
    for row in baseline["controls"]:
        for field in (
            "positive_evidence",
            "negative_evidence",
            "restart_evidence",
        ):
            for reference in row[field]:
                relative_path = reference.split("::", 1)[0]
                assert (ROOT / Path(relative_path)).exists(), (
                    row["page_control"],
                    field,
                    reference,
                )


def test_visible_function_baseline_includes_required_p0_control_families():
    control_ids = {
        row["page_control"] for row in build_baseline()["controls"]
    }
    required = {
        "navigation.projects",
        "navigation.projects.manage",
        "conversation.composer",
        "conversation.project.select",
        "conversation.mode.<mode>",
        "conversation.attachment.open",
        "conversation.send",
        "conversation.stop",
        "activity.toggle",
        "context.task",
        "context.files",
        "context.terminal",
        "context.approvals",
        "context.projects",
        "task.pause",
        "task.resume",
        "task.stop",
        "task.cancel",
        "task.retry",
        "task.repair",
        "task.approve",
        "task.reject",
        "files.preview.unified",
        "files.preview.split",
        "terminal.command.submit",
        "settings.save",
    }
    assert required <= control_ids
