from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright


def api_get(base: str, path: str) -> Any:
    with urllib.request.urlopen(base.rstrip("/") + path, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))["payload"]


def wait_task(
    api_base: str,
    conversation_id: str,
    previous_task_id: str,
    timeout: float = 240.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        detail = api_get(
            api_base,
            f"/api/conversations/{urllib.parse.quote(conversation_id)}",
        )
        task_id = str(detail.get("task_id") or "")
        if task_id and task_id != previous_task_id:
            task = api_get(
                api_base, f"/api/tasks/{urllib.parse.quote(task_id)}"
            )["task"]
            if task["status"] in {"completed", "failed"}:
                return task
        time.sleep(0.5)
    raise TimeoutError("continuation task did not finish")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--api-base", default="http://127.0.0.1:18766")
    parser.add_argument(
        "--conversation-id", default="conversation-20260723202517"
    )
    parser.add_argument(
        "--write-task-id", default="conversation-20260723202517-turn-003"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("docs/evidence/desktop-p0-full-closure/installed-ui"),
    )
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    steps: list[dict[str, Any]] = []

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp_url)
        pages = [
            page
            for context in browser.contexts
            for page in context.pages
            if page.url.startswith("http://tauri.localhost")
        ]
        if len(pages) != 1:
            raise RuntimeError(f"expected one installed Tauri page, found {len(pages)}")
        page = pages[0]
        page.locator('[data-control-id="navigation.files"]').click()
        page.wait_for_selector('[data-control-id="files.task.select"]')
        page.locator('[data-control-id="files.task.select"]').select_option(
            args.write_task_id
        )
        diff_button = page.locator(
            '[data-control-id^="files.file."]', has_text="workspace-change.diff"
        )
        diff_button.wait_for(timeout=20_000)
        diff_button.click()
        page.locator('[data-control-id="files.preview.unified"]').click()
        unified = output / "10-diff-unified.png"
        page.screenshot(path=str(unified), full_page=True)
        page.locator('[data-control-id="files.preview.split"]').click()
        split = output / "11-diff-split.png"
        page.screenshot(path=str(split), full_page=True)
        if page.locator('[data-diff-side="before"]').count() != 1:
            raise AssertionError("split diff before pane missing")
        artifact = page.locator('[data-control-id^="files.artifact."]').first
        artifact_control = artifact.get_attribute("data-control-id")
        artifact.click()
        steps.append(
            {
                "control_id": "files.preview.unified/split",
                "result": "PASS",
                "task_id": args.write_task_id,
                "artifact_control": artifact_control,
                "screenshots": [str(unified), str(split)],
            }
        )

        page.locator('[data-control-id="navigation.search"]').click()
        page.locator('[data-control-id="search.query"]').fill(
            "installed-ui-dogfood"
        )
        result = page.locator('[data-control-id^="search.result."]').first
        result.wait_for(timeout=20_000)
        result_control = result.get_attribute("data-control-id")
        search_image = output / "12-search-result.png"
        page.screenshot(path=str(search_image), full_page=True)
        steps.append(
            {
                "control_id": "search.query",
                "result": "PASS",
                "query": "installed-ui-dogfood",
                "result_control": result_control,
                "screenshot": str(search_image),
            }
        )

        page.locator('[data-control-id="navigation.conversations"]').click()
        conversation_control = (
            f"conversation.{args.conversation_id}.select"
        )
        page.locator(f'[data-control-id="{conversation_control}"]').click()
        composer = page.locator('[data-control-id="conversation.composer"]')
        composer.fill(
            "Confirm the approved file exists and reply with one short sentence. "
            "Do not change any files."
        )
        page.locator('[data-control-id="conversation.send"]').click()
        continuation = wait_task(
            args.api_base, args.conversation_id, args.write_task_id
        )
        if continuation["status"] != "completed":
            raise AssertionError(f"continuation failed: {continuation}")
        continuation_image = output / "13-conversation-continued.png"
        page.screenshot(path=str(continuation_image), full_page=True)
        steps.append(
            {
                "control_id": "conversation.continue",
                "result": "PASS",
                "task_id": continuation["task_id"],
                "backend_used": continuation["metadata"].get("backend_used"),
                "sdk_call_succeeded": continuation["metadata"].get(
                    "sdk_call_succeeded"
                ),
                "fake_backend_used": continuation["metadata"].get(
                    "fake_backend_used"
                ),
                "screenshot": str(continuation_image),
            }
        )
        browser.close()

    payload = {
        "schema_version": "1.0",
        "conversation_id": args.conversation_id,
        "write_task_id": args.write_task_id,
        "steps": steps,
        "failed_steps": [
            item["control_id"] for item in steps if item["result"] != "PASS"
        ],
    }
    result_path = output / "installed-ui-resume-dogfood.json"
    result_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "result": str(result_path),
                "steps": len(steps),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
