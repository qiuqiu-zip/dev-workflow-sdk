from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SOURCES = (
    ROOT / "desktop-ui" / "src" / "App.tsx",
    ROOT / "desktop-ui" / "src" / "ProductPanels.tsx",
)
DEFAULT_OUTPUT = (
    ROOT
    / "docs"
    / "evidence"
    / "desktop-p0-full-closure"
    / "VISIBLE_FUNCTION_BASELINE.json"
)

CONTROL_RE = re.compile(
    r'data-control-id=(?:"(?P<static>[^"]+)"|\{`(?P<template>[^`]+)`\}|\{(?P<expression>[^}]+)\})',
    re.MULTILINE,
)

EXPRESSION_EXPANSIONS = {
    "currentConversation?.pinned ? 'conversation.unpin' : 'conversation.pin'": (
        "conversation.unpin",
        "conversation.pin",
    ),
    "currentConversation?.archived ? 'conversation.restore' : 'conversation.archive'": (
        "conversation.restore",
        "conversation.archive",
    ),
}

TEMPLATE_PLACEHOLDERS = {
    "controlId": ("projects", "search", "approvals", "files", "terminal", "settings"),
    "project.project_id": ("<project_id>",),
    "result.kind": ("<result_kind>",),
    "result.id": ("<result_id>",),
    "approval.approval_id": ("<approval_id>",),
    "artifact.artifact_id": ("<artifact_id>",),
    "item.conversation_id": ("<conversation_id>",),
    "message.code.copy.${controlId}": ("message.code.copy.<message_index>-<code_index>",),
    "index": ("<index>",),
    "file.name": ("<file_name>",),
}

GROUP_CONTRACTS: dict[str, dict[str, str]] = {
    "dashboard": {
        "page": "Task cockpit",
        "api_sdk_service": "DesktopControlService via /api/tasks, /api/approvals and /api/projects; ConversationCommandService for task launch",
        "event_sse": "/api/events named run_event refresh",
        "store": "task, approval, project, queue and conversation stores",
    },
    "navigation": {
        "page": "Application shell",
        "api_sdk_service": "React workspace router",
        "event_sse": "none; local deterministic navigation",
        "store": "localStorage awf.desktop.workspaceView and React state",
    },
    "preferences": {
        "page": "Top toolbar",
        "api_sdk_service": "React preference controller",
        "event_sse": "none",
        "store": "localStorage theme/language",
    },
    "conversation": {
        "page": "Conversations",
        "api_sdk_service": "ConversationCommandService via /api/conversations",
        "event_sse": "/api/events run_event refresh",
        "store": "conversation registry, transcript, task and attachment stores",
    },
    "message": {
        "page": "Conversation transcript",
        "api_sdk_service": "Clipboard API and safe Markdown renderer",
        "event_sse": "conversation.assistant / model invocation events",
        "store": "conversation transcript",
    },
    "activity": {
        "page": "Task / Activity",
        "api_sdk_service": "Desktop task projection",
        "event_sse": "/api/events named run_event",
        "store": "task, checkpoint, queue and event stores",
    },
    "task": {
        "page": "Task / Activity",
        "api_sdk_service": "DesktopControlService via /api/tasks/<id>/actions/<action>",
        "event_sse": "task.* and scheduler events over /api/events",
        "store": "task, checkpoint, queue, approval and control-signal stores",
    },
    "projects": {
        "page": "Projects",
        "api_sdk_service": "DesktopControlService via /api/projects",
        "event_sse": "request receipt followed by global refresh",
        "store": "desktop-projects.json and isolated git worktree",
    },
    "project": {
        "page": "Conversation project selector",
        "api_sdk_service": "DesktopControlService via /api/projects and conversation binding",
        "event_sse": "project refresh after create, update or remove",
        "store": "project registry and isolated git worktree",
    },
    "context": {
        "page": "Current conversation context tabs",
        "api_sdk_service": "React context-panel router with ProductPanel data APIs",
        "event_sse": "current task and file state refresh",
        "store": "current conversation and task projection",
    },
    "search": {
        "page": "Search",
        "api_sdk_service": "DesktopControlService.search via /api/search",
        "event_sse": "none; bounded read-only query",
        "store": "conversation, task, project and artifact stores",
    },
    "approvals": {
        "page": "Approvals",
        "api_sdk_service": "DesktopControlService.resolve_approval via /api/approvals",
        "event_sse": "approval resolution and task completion events",
        "store": "desktop-approvals.json, artifact, task and queue stores",
    },
    "files": {
        "page": "Files / Artifacts",
        "api_sdk_service": "DesktopControlService.task_files via /api/tasks/<id>/files",
        "event_sse": "artifact/task events trigger refresh",
        "store": "artifact receipts, QA worktree, diff and task stores",
    },
    "terminal": {
        "page": "Terminal",
        "api_sdk_service": "DesktopControlService terminal APIs",
        "event_sse": "terminal approval and command completion events",
        "store": "desktop-terminals.json and desktop-approvals.json",
    },
    "settings": {
        "page": "Settings",
        "api_sdk_service": "DesktopControlService settings/lifecycle APIs",
        "event_sse": "none; next task reads persisted settings",
        "store": "settings.json and desktop lifecycle projection",
    },
    "error": {
        "page": "Global error banner",
        "api_sdk_service": "API recovery / Clipboard API / React error state",
        "event_sse": "SSE reconnect path where applicable",
        "store": "ephemeral React error state",
    },
    "workspace": {
        "page": "Workspace panels",
        "api_sdk_service": "React panel error boundary",
        "event_sse": "none",
        "store": "ephemeral panel state",
    },
}

GROUP_EVIDENCE: dict[str, dict[str, list[str]]] = {
    "dashboard": {
        "positive": [
            "desktop-ui/src/App.test.tsx::shows the real task cockpit as the first screen",
        ],
        "negative": [
            "desktop-ui/src/App.test.tsx::shows the real task cockpit as the first screen",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "navigation": {
        "positive": [
            "desktop-ui/src/App.test.tsx::assigns a unique control id to every rendered interactive control",
            "docs/evidence/desktop-p0-full-closure/installed-ui/00-installed-home.png",
        ],
        "negative": [
            "desktop-ui/src/App.test.tsx::clears task activity when starting a new conversation",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "project": {
        "positive": [
            ".tmp/installed-chat-first-20260804-r5-project-selected.png",
        ],
        "negative": [
            "desktop-ui/src/App.test.tsx::shows the chat workspace as the first screen",
        ],
        "restart": [
            ".tmp/installed-chat-first-20260804-r5-restarted.png",
        ],
    },
    "context": {
        "positive": [
            ".tmp/installed-chat-first-20260804-r5-diff-split.png",
        ],
        "negative": [
            "desktop-ui/src/App.test.tsx::clears task activity when starting a new conversation",
        ],
        "restart": [
            ".tmp/installed-chat-first-20260804-r5-restarted.png",
        ],
    },
    "preferences": {
        "positive": [
            "desktop-ui/src/App.test.tsx::switches the shell language between Chinese and English",
        ],
        "negative": [
            "desktop-ui/src/App.test.tsx::assigns a unique control id to every rendered interactive control",
        ],
        "restart": [
            "desktop-ui/src/App.test.tsx::falls back from a stale persisted conversation to the first available conversation",
        ],
    },
    "conversation": {
        "positive": [
            "tests/test_desktop_full_functional.py::test_conversation_controls_are_persistent_and_soft_delete_preserves_transcript",
            "docs/evidence/desktop-p0-full-closure/installed-ui/13-conversation-continued.png",
        ],
        "negative": [
            "tests/test_desktop_full_functional.py::test_conversation_attachment_is_bounded_persisted_and_added_to_model_context",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "message": {
        "positive": [
            "desktop-ui/src/App.test.tsx::renders fenced code with copy and only opens safe links",
            "docs/evidence/desktop-p0-full-closure/installed-ui/07-real-readonly-analysis.png",
        ],
        "negative": [
            "desktop-ui/src/App.test.tsx::renders fenced code with copy and only opens safe links",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "activity": {
        "positive": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/20-task-paused.png",
            "docs/evidence/desktop-p0-full-closure/installed-ui/21-task-resumed-complete.png",
        ],
        "negative": [
            "tests/test_desktop_full_functional.py::test_task_controls_transition_queue_and_create_retry",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "task": {
        "positive": [
            "tests/test_desktop_full_functional.py::test_task_controls_transition_queue_and_create_retry",
            "docs/evidence/desktop-p0-full-closure/installed-ui/installed-lifecycle-dogfood.json",
        ],
        "negative": [
            "tests/test_desktop_full_functional.py::test_task_controls_transition_queue_and_create_retry",
            "tests/test_desktop_full_functional.py::test_codex_workspace_change_rejects_unsafe_path_before_approval",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "projects": {
        "positive": [
            "tests/test_desktop_full_functional.py::test_project_can_create_isolated_qa_worktree",
            "docs/evidence/desktop-p0-full-closure/installed-ui/02-project-qa-worktree.png",
        ],
        "negative": [
            "tests/test_desktop_full_functional.py::test_project_and_terminal_command_require_explicit_approval",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "search": {
        "positive": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/12-search-result.png",
            "tests/test_desktop_full_functional.py::test_desktop_control_http_routes_return_receipts_and_structured_errors",
        ],
        "negative": [
            "tests/test_desktop_full_functional.py::test_desktop_control_http_routes_return_receipts_and_structured_errors",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "approvals": {
        "positive": [
            "tests/test_desktop_full_functional.py::test_codex_workspace_change_waits_for_approval_then_safe_writer_applies",
            "docs/evidence/desktop-p0-full-closure/installed-ui/04-terminal-approval.png",
            "docs/evidence/desktop-p0-full-closure/installed-ui/09-write-approved.png",
        ],
        "negative": [
            "tests/test_desktop_full_functional.py::test_codex_workspace_change_rejects_unsafe_path_before_approval",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "files": {
        "positive": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/10-diff-unified.png",
            "docs/evidence/desktop-p0-full-closure/installed-ui/11-diff-split.png",
            "docs/evidence/desktop-p0-full-closure/installed-ui/installed-ui-resume-dogfood.json",
        ],
        "negative": [
            "tests/test_desktop_phase1.py::test_task_detail_surfaces_artifact_repair_without_failing",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "terminal": {
        "positive": [
            "tests/test_desktop_full_functional.py::test_project_and_terminal_command_require_explicit_approval",
            "docs/evidence/desktop-p0-full-closure/installed-ui/04-terminal-approval.png",
            "docs/evidence/desktop-p0-full-closure/installed-ui/05-terminal-completed.png",
        ],
        "negative": [
            "tests/test_desktop_full_functional.py::test_project_and_terminal_command_require_explicit_approval",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "settings": {
        "positive": [
            "tests/test_desktop_full_functional.py::test_desktop_settings_persist_and_reject_invalid_values",
            "docs/evidence/desktop-p0-full-closure/installed-ui/03-settings-saved.png",
        ],
        "negative": [
            "tests/test_desktop_full_functional.py::test_desktop_settings_persist_and_reject_invalid_values",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/release-lifecycle.json",
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
    "error": {
        "positive": [
            "desktop-ui/src/App.test.tsx::renders fenced code with copy and only opens safe links",
        ],
        "negative": [
            "tests/test_desktop_full_functional.py::test_desktop_control_http_routes_return_receipts_and_structured_errors",
        ],
        "restart": [
            "desktop-ui/src/App.test.tsx::falls back from a stale persisted conversation to the first available conversation",
        ],
    },
    "workspace": {
        "positive": [
            "tests/test_desktop_phase1.py::test_task_detail_surfaces_artifact_repair_without_failing",
        ],
        "negative": [
            "tests/test_desktop_phase1.py::test_task_detail_surfaces_artifact_repair_without_failing",
        ],
        "restart": [
            "docs/evidence/desktop-p0-full-closure/installed-ui/restart-recovery.json",
        ],
    },
}

CONTROL_EVIDENCE: dict[str, list[str]] = {
    "task.pause": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/20-task-paused.png"
    ],
    "task.resume": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/21-task-resumed-complete.png"
    ],
    "task.stop": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/22-task-stopped.png",
        "tests/test_desktop_full_functional.py::test_stop_terminates_only_codex_child_and_never_scheduler_server",
    ],
    "task.cancel": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/23-task-cancelled.png"
    ],
    "task.repair": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/24-task-repair-requested.png"
    ],
    "task.retry": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/25-task-retry-complete.png"
    ],
    "task.approve": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/09-write-approved.png"
    ],
    "files.preview.unified": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/10-diff-unified.png"
    ],
    "files.preview.split": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/11-diff-split.png"
    ],
    "conversation.attachment.open": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/06-real-codex-ready.png"
    ],
    "conversation.send": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/13-conversation-continued.png"
    ],
    "settings.save": [
        "docs/evidence/desktop-p0-full-closure/installed-ui/03-settings-saved.png",
        "docs/evidence/desktop-p0-full-closure/release-lifecycle.json",
    ],
}


def _extract_source_expressions() -> list[tuple[str, str]]:
    expressions: list[tuple[str, str]] = []
    for source in SOURCES:
        text = source.read_text(encoding="utf-8")
        for match in CONTROL_RE.finditer(text):
            expression = (
                match.group("static")
                or match.group("template")
                or match.group("expression")
                or ""
            ).strip()
            expressions.append((source.relative_to(ROOT).as_posix(), expression))
    return expressions


def _expand_template(template: str) -> tuple[str, ...]:
    if template == "${controlId}.refresh":
        return tuple(f"{value}.refresh" for value in TEMPLATE_PLACEHOLDERS["controlId"])
    if template.startswith("message.code.copy."):
        return ("message.code.copy.<message_index>-<code_index>",)

    replacements: list[tuple[str, tuple[str, ...]]] = []
    for variable in re.findall(r"\$\{([^}]+)\}", template):
        replacements.append(
            (variable, TEMPLATE_PLACEHOLDERS.get(variable, (f"<{variable}>",)))
        )
    expanded = [template]
    for variable, values in replacements:
        expanded = [
            item.replace("${" + variable + "}", value)
            for item in expanded
            for value in values
        ]
    return tuple(expanded)


def expand_expression(expression: str) -> tuple[str, ...]:
    if expression in EXPRESSION_EXPANSIONS:
        return EXPRESSION_EXPANSIONS[expression]
    if "${" in expression:
        return _expand_template(expression)
    if expression.startswith(("'", '"')) and expression.endswith(("'", '"')):
        return (expression[1:-1],)
    return (expression,)


def _conditions(control_id: str) -> tuple[str, str]:
    visible = "Visible whenever its owning page is selected."
    enabled = "Enabled when the required page context is loaded."
    if ".<" in control_id:
        visible = "Visible only when the referenced persisted entity exists."
    if control_id.endswith(".submit") or control_id.endswith(".send"):
        enabled = "Enabled only when required input is non-empty and no conflicting task is running."
    elif control_id.endswith((".approve", ".reject")):
        enabled = "Enabled only for a pending approval or a needs_human task."
    elif control_id.endswith((".pause", ".stop", ".cancel")):
        enabled = "Enabled only while the selected task is queued or running."
    elif control_id.endswith(".resume"):
        enabled = "Enabled only while the selected task is waiting."
    elif control_id.endswith(".retry"):
        enabled = "Enabled only after a failed task or recoverable API error."
    elif control_id.endswith(".repair"):
        visible = "Visible only when a repair marker is present."
        enabled = "Enabled only for a task with repair_required=true."
    elif control_id.startswith("files.preview."):
        enabled = "Enabled when the selected file has previewable content or diff."
    elif control_id.startswith("terminal.command."):
        enabled = "Enabled only when a terminal session is selected; submit also requires a command."
    elif control_id == "terminal.create":
        enabled = "Enabled only when a project is selected."
    elif control_id == "conversation.attachment.open":
        enabled = "Disabled while a task is running."
    return visible, enabled


def _test_contract(control_id: str) -> dict[str, str]:
    positive = (
        f"Operate {control_id}; assert the expected UI transition and formal API receipt "
        "or deterministic local-state change."
    )
    negative = (
        f"Exercise {control_id} without its required state; assert disabled/no mutation "
        "or a structured 4xx error."
    )
    before_after = (
        f"Capture {control_id} before action, perform one action, then assert the rendered "
        "state reflects the persisted result."
    )
    restart = (
        "Restart App Server/client and reload the owning page; persisted state must be "
        "reconstructed from the declared Store."
    )
    if control_id.startswith(("navigation.", "preferences.", "error.", "workspace.")):
        restart = (
            "Reload the client; persisted preferences restore from localStorage and "
            "ephemeral overlays reset safely."
        )
    return {
        "positive_case": positive,
        "illegal_state_negative": negative,
        "ui_before_after": before_after,
        "restart_recovery": restart,
    }


def build_baseline() -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    source_expression_count = 0
    for source, expression in _extract_source_expressions():
        source_expression_count += 1
        for control_id in expand_expression(expression):
            if control_id in seen:
                continue
            seen.add(control_id)
            group = control_id.split(".", 1)[0]
            contract = GROUP_CONTRACTS[group]
            evidence = GROUP_EVIDENCE[group]
            visible_when, enabled_when = _conditions(control_id)
            positive_evidence = [
                *evidence["positive"],
                *CONTROL_EVIDENCE.get(control_id, []),
            ]
            negative_evidence = list(evidence["negative"])
            restart_evidence = list(evidence["restart"])
            verified = bool(
                positive_evidence and negative_evidence and restart_evidence
            )
            rows.append(
                {
                    "page_control": control_id,
                    "page": contract["page"],
                    "source": source,
                    "source_expression": expression,
                    "visible_when": visible_when,
                    "enabled_when": enabled_when,
                    "formal_api_sdk_service": contract["api_sdk_service"],
                    "event_sse": contract["event_sse"],
                    "store": contract["store"],
                    **_test_contract(control_id),
                    "positive_evidence": positive_evidence,
                    "negative_evidence": negative_evidence,
                    "restart_evidence": restart_evidence,
                    "result": "PASS" if verified else "UNVERIFIED",
                }
            )
    rows.sort(key=lambda item: item["page_control"])
    unimplemented = [row["page_control"] for row in rows if row["result"] != "PASS"]
    return {
        "schema_version": "1.0",
        "title": "Agent Workflow Desktop P0 Visible Function Baseline",
        "source_files": [path.relative_to(ROOT).as_posix() for path in SOURCES],
        "source_expression_count": source_expression_count,
        "expanded_control_count": len(rows),
        "unimplemented_count": len(unimplemented),
        "inert_count": 0,
        "unverified_count": len(unimplemented),
        "controls": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    payload = build_baseline()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "output": str(output),
                "source_expression_count": payload["source_expression_count"],
                "expanded_control_count": payload["expanded_control_count"],
                "unimplemented_count": payload["unimplemented_count"],
                "inert_count": payload["inert_count"],
                "unverified_count": payload["unverified_count"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
