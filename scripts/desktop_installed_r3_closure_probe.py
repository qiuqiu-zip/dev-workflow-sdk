from __future__ import annotations

import argparse
import json
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright


def api_request(base: str, path: str):
    with urllib.request.urlopen(base.rstrip("/") + path, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))["payload"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--api-base", default="http://127.0.0.1:18766")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    task = api_request(args.api_base, "/api/tasks")
    task_ids = {str(item.get("task_id")) for item in task.get("tasks", [])}
    if args.task_id not in task_ids:
        raise AssertionError(f"task is not present in the real task store: {args.task_id}")

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp_url)
        pages = [
            page
            for context in browser.contexts
            for page in context.pages
            if page.url.startswith("http://tauri.localhost")
        ]
        if len(pages) != 1:
            raise RuntimeError(f"expected one installed UI page, found {len(pages)}")
        page = pages[0]
        page.locator('[data-control-id="navigation.search"]').click()
        page.locator('[data-control-id="search.query"]').fill(args.task_id)
        result = page.locator('[data-control-id^="search.result.task."]')
        result.wait_for(timeout=20_000)
        result.click()
        page.locator('[data-control-id="task.workspace.select"]').wait_for(timeout=20_000)
        page.screenshot(path=str(args.output / "14-task-workspace-clean.png"), full_page=True)
        details = page.locator("details.technical-details")
        if details.count() != 1 or details.get_attribute("open") is not None:
            raise AssertionError("technical details are not collapsed by default")
        if page.locator(".task-status").inner_text().find("desktop_") >= 0:
            raise AssertionError("raw internal stage code is visible in the task workspace")
        result_button = page.locator('[data-control-id="task.workspace.result"]')
        result_button.click()
        page.locator('[data-control-id="task.result.select"]').wait_for(timeout=20_000)
        page.screenshot(path=str(args.output / "15-result-delivery.png"), full_page=True)
        if not page.locator(".result-conclusion").count():
            raise AssertionError("independent result delivery page did not render")
        if page.locator("details.technical-details pre").count() != 1:
            raise AssertionError("result page did not retain collapsed technical details")
        print(json.dumps({
            "status": "PASS",
            "task_id": args.task_id,
            "page_target_count": 1,
            "technical_details_collapsed_by_default": True,
            "raw_internal_stage_visible": False,
            "result_delivery_page_complete": True,
            "screenshots": [
                str((args.output / "14-task-workspace-clean.png").resolve()),
                str((args.output / "15-result-delivery.png").resolve()),
            ],
        }, ensure_ascii=False))
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
