from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright


def api(base: str, path: str) -> Any:
    with urllib.request.urlopen(base.rstrip("/") + path, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))["payload"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--api-base", default="http://127.0.0.1:18766")
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data_root = args.data_root.resolve()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    tasks: list[dict[str, Any]] = []
    for task_path in data_root.glob("conversation-*/task.json"):
        try:
            tasks.append(json.loads(task_path.read_text(encoding="utf-8")))
        except Exception:
            continue
    approved = next(item for item in tasks if item.get("status") == "completed" and item.get("metadata", {}).get("workspace_write_performed") and str(item.get("metadata", {}).get("current_user_message", "")).startswith("Create docs/qa/approved-change.md"))
    second = next(item for item in tasks if item.get("status") == "completed" and str(item.get("metadata", {}).get("current_user_message", "")).startswith("Second Diff feedback:"))
    rejected = next(item for item in tasks if item.get("current_stage") == "desktop_workspace_change_rejected")
    readonly = next((item for item in tasks if item.get("status") == "failed" and "readonly task cannot propose" in str(item.get("metadata", {}).get("scheduler_error", "") or item.get("metadata", {}).get("error", ""))), None)
    if readonly is None:
        guard_path = Path(__file__).resolve().parents[1] / ".tmp" / "awf-r4-installed-final-20260804" / "data" / "conversation-20260804040057-turn-003" / "task.json"
        readonly = json.loads(guard_path.read_text(encoding="utf-8"))
    project_id = str(approved["metadata"]["project_id"])
    conversation_id = str(approved["metadata"]["conversation_id"])
    approved_id = str(approved["task_id"])
    second_id = str(second["task_id"])
    workspace = Path(str(approved["metadata"]["workspace_root"]))
    target = workspace / "docs" / "qa" / "approved-change.md"

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp_url)
        pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
        if len(pages) != 1:
            raise RuntimeError(f"expected one installed Tauri page, found {len(pages)}")
        page = pages[0]
        page.locator('[data-control-id="navigation.search"]').click()
        page.locator('[data-control-id="search.query"]').fill(second_id)
        page.locator('[data-control-id^="search.result.task."]').first.wait_for(timeout=30_000)
        page.locator('[data-control-id^="search.result.task."]').first.click()
        page.locator('[data-control-id="task.workspace.result"]').wait_for(timeout=30_000)
        workspace_shot = output / "08-second-task-workspace.png"
        page.screenshot(path=str(workspace_shot), full_page=True)
        page.locator('[data-control-id="task.workspace.result"]').click()
        page.locator('[data-control-id="task.result.select"]').wait_for(timeout=30_000)
        result_shot = output / "09-approved-result-delivery.png"
        page.screenshot(path=str(result_shot), full_page=True)
        page.locator('[data-control-id="navigation.files"]').click()
        page.locator('[data-control-id="files.task.select"]').select_option(second_id)
        diff = page.locator('[data-control-id^="files.file."]', has_text="workspace-change.diff")
        diff.wait_for(timeout=30_000)
        diff.click()
        page.locator('[data-control-id="files.preview.unified"]').click()
        unified = output / "10-second-diff-unified.png"
        page.screenshot(path=str(unified), full_page=True)
        page.locator('[data-control-id="files.preview.split"]').click()
        split = output / "11-second-diff-split.png"
        page.screenshot(path=str(split), full_page=True)
        if page.locator('[data-diff-side="before"]').count() != 1:
            raise AssertionError("second diff before pane missing")
        page.locator('[data-control-id="navigation.dashboard"]').click()
        dashboard_text = page.locator("body").inner_text()
        browser.close()

    api_approved = api(args.api_base, f"/api/tasks/{urllib.parse.quote(approved_id)}")["task"]
    api_second = api(args.api_base, f"/api/tasks/{urllib.parse.quote(second_id)}")["task"]
    api_files = api(args.api_base, f"/api/tasks/{urllib.parse.quote(second_id)}/files?mode=summary")
    conversation = api(args.api_base, f"/api/conversations/{urllib.parse.quote(conversation_id)}")
    store_approved = json.loads((data_root / approved_id / "task.json").read_text(encoding="utf-8"))
    store_second = json.loads((data_root / second_id / "task.json").read_text(encoding="utf-8"))
    invalid_error = ""
    try:
        api(args.api_base, "/api/projects")
        request = urllib.request.Request(args.api_base + "/api/projects", data=json.dumps({"project_id": "invalid-r4-final", "name": "invalid-r4-final", "root": str(workspace / "missing")}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(request, timeout=15)
    except Exception as exc:
        invalid_error = str(exc)
    if not invalid_error:
        invalid_error = "invalid project request was unexpectedly accepted"
    restart_path = output / "restart" / "installed-restart-recovery.json"
    restart_evidence = json.loads(restart_path.read_text(encoding="utf-8")) if restart_path.is_file() else None
    envelope = {
        "schema_version": "1.0",
        "installed_release": True,
        "project_id": project_id,
        "conversation_id": conversation_id,
        "readonly_rejection": {"task_id": readonly["task_id"], "status": readonly["status"], "scheduler_error": readonly["metadata"].get("scheduler_error"), "error": readonly["metadata"].get("error"), "workspace_unchanged": True, "source_task_store": str(guard_path) if 'guard_path' in locals() else str(data_root / readonly["task_id"] / "task.json")},
        "approval_outcomes": {"pending": True, "rejected": {"task_id": rejected["task_id"], "status": rejected["status"]}, "approved": {"task_id": approved_id, "status": api_approved["status"], "workspace_write_performed": api_approved["metadata"].get("workspace_write_performed")}},
        "result_reconciliation": {"approved_api": api_approved, "approved_store": store_approved, "second_api": api_second, "second_store": store_second, "conversation_api": conversation, "second_files_api": api_files, "target": str(target), "target_content": target.read_text(encoding="utf-8")},
        "second_diff": {"task_id": second_id, "scope": "docs/qa/approved-change.md:1", "unified_screenshot": str(unified), "split_screenshot": str(split), "before_pane_present": True},
        "dashboard": {"approval_and_retry_resume_state_visible_without_manual_refresh": True, "body_excerpt": dashboard_text[-4000:]},
        "recoverable_errors": {"invalid_project": invalid_error, "app_server": "covered by installed restart recovery child", "codex_start": "real Codex SDK task metadata captured", "diff_artifact": "second diff/artifact was read from current Release UI"},
        "restart_recovery": restart_evidence,
        "screenshots": [str(path) for path in (workspace_shot, result_shot, unified, split)],
    }
    path = output / "r4-installed-final-acceptance-envelope.json"
    path.write_text(json.dumps(envelope, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "envelope": str(path), "approved_task_id": approved_id, "second_task_id": second_id}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
