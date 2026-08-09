from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright


def api_request(base: str, path: str, *, method: str = "GET", body: Any = None) -> Any:
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        base.rstrip("/") + path, data=data, headers=headers, method=method
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))["payload"]


def create_real_task(base: str, conversation_id: str, message: str) -> tuple[str, str]:
    detail = api_request(
        base,
        "/api/conversations",
        method="POST",
        body={
            "conversation_id": conversation_id,
            "message": message,
            "idempotency_key": str(uuid.uuid4()),
        },
    )
    return str(detail["conversation_id"]), str(detail["task_id"])


def task(base: str, task_id: str) -> dict[str, Any]:
    return api_request(
        base, f"/api/tasks/{urllib.parse.quote(task_id)}"
    )["task"]


def wait_status(
    base: str, task_id: str, statuses: set[str], timeout: float = 240.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = task(base, task_id)
        if str(last.get("status")) in statuses:
            return last
        time.sleep(0.5)
    raise TimeoutError(f"{task_id} did not reach {statuses}: {last}")


def wait_lifecycle_state(
    base: str, task_id: str, expected: str, timeout: float = 30.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = task(base, task_id)
        if str(last.get("metadata", {}).get("desktop_lifecycle_state") or "") == expected:
            return last
        time.sleep(0.25)
    raise TimeoutError(f"{task_id} did not reach lifecycle {expected!r}: {last}")


def wait_new_retry(base: str, original_task_id: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        tasks = api_request(base, "/api/tasks")["tasks"]
        retries = [
            item
            for item in tasks
            if str(item.get("task_id") or "").startswith(
                f"{original_task_id}-retry-"
            )
        ]
        if retries:
            return retries[-1]
        time.sleep(0.25)
    raise TimeoutError("retry task was not created")


class LifecycleDogfood:
    def __init__(self, page: Page, api_base: str, output: Path):
        self.page = page
        self.api_base = api_base
        self.output = output
        self.steps: list[dict[str, Any]] = []

    def shot(self, name: str) -> str:
        path = self.output / f"{name}.png"
        self.page.screenshot(path=str(path), full_page=True)
        return str(path)

    def select_conversation(self, conversation_id: str) -> None:
        self.page.reload(wait_until="domcontentloaded")
        self.page.wait_for_selector('[data-control-id="navigation.conversations"]')
        self.page.locator('[data-control-id="navigation.conversations"]').click()
        selector = f'[data-control-id="conversation.{conversation_id}.select"]'
        self.page.locator(selector).wait_for(timeout=20_000)
        self.page.locator(selector).click()
        if self.page.locator('[data-control-id="activity.close"]').count() == 0:
            self.page.locator('[data-control-id="activity.toggle"]').click()

    def click_control(self, control_id: str, *, accept_dialog: bool = False) -> None:
        if accept_dialog:
            self.page.once("dialog", lambda dialog: dialog.accept())
        self.page.locator(f'[data-control-id="{control_id}"]').click()

    def wait_ui_settled(
        self, conversation_id: str, task_id: str, expected_status: str, timeout: float = 45.0
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self.page.evaluate(
                """
({ conversationId, taskId, expectedStatus }) => {
  const selected = document.querySelector(
    `[data-control-id="conversation.${conversationId}.select"]`
  );
  const topStatus = document.querySelector('.topbar [data-task-state]');
  const activityStatus = document.querySelector(
    '.activity-panel .task-status[data-task-state]'
  );
  const runningControls = [
    'conversation.stop',
    'task.pause',
    'task.stop',
    'task.cancel',
  ].filter((controlId) => document.querySelector(`[data-control-id="${controlId}"]`));
  const root = document.querySelector('.app-shell');
  return {
    conversation_id: conversationId,
    task_id: taskId,
    selected_conversation: Boolean(selected?.classList.contains('active')),
    title: document.querySelector('.topbar h1')?.textContent?.trim() || '',
    top_status: topStatus?.textContent?.trim() || '',
    top_task_state: topStatus?.getAttribute('data-task-state') || '',
    activity_status: activityStatus?.textContent?.trim() || '',
    activity_task_state: activityStatus?.getAttribute('data-task-state') || '',
    root_task_state: root?.getAttribute('data-current-task-state') || '',
    running: root?.getAttribute('data-running') || '',
    thinking_count: document.querySelectorAll('.thinking').length,
    running_controls: runningControls,
    stream_status: document.querySelector('.stream-status')?.textContent?.trim() || '',
    settled:
      Boolean(selected?.classList.contains('active')) &&
      topStatus?.getAttribute('data-task-state') === expectedStatus &&
      activityStatus?.getAttribute('data-task-state') === expectedStatus &&
      root?.getAttribute('data-current-task-state') === expectedStatus &&
      root?.getAttribute('data-running') === 'false' &&
      document.querySelectorAll('.thinking').length === 0 &&
      runningControls.length === 0,
  };
}
""",
                {
                    "conversationId": conversation_id,
                    "taskId": task_id,
                    "expectedStatus": expected_status,
                },
            )
            if last.get("settled"):
                return last
            time.sleep(0.25)
        raise TimeoutError(
            f"installed UI did not settle {task_id} to {expected_status!r}: {last}"
        )

    def run(self) -> dict[str, Any]:
        self.output.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time())

        blocker_conversation, blocker_task = create_real_task(
            self.api_base,
            f"lifecycle-blocker-{stamp}",
            "Reply with exactly LIFECYCLE_QUEUE_BLOCKER_OK. Do not use tools and do not "
            "change files.",
        )
        pause_conversation, pause_task = create_real_task(
            self.api_base,
            f"lifecycle-pause-{stamp}",
            "Reply with exactly PAUSE_RESUME_REAL_CODEX_OK. Do not change files.",
        )
        self.select_conversation(pause_conversation)
        self.page.locator('[data-control-id="task.pause"]').wait_for(timeout=20_000)
        self.click_control("task.pause")
        paused = wait_status(self.api_base, pause_task, {"needs_human"}, timeout=20)
        self.steps.append(
            {
                "control_id": "task.pause",
                "result": "PASS",
                "task_id": pause_task,
                "status": paused["status"],
                "queue_was_blocked_by": blocker_task,
                "screenshot": self.shot("20-task-paused"),
            }
        )
        self.page.locator('[data-control-id="task.resume"]').wait_for(timeout=20_000)
        self.click_control("task.resume")
        resumed = wait_status(
            self.api_base, pause_task, {"completed", "failed"}, timeout=300
        )
        if resumed["status"] != "completed":
            raise AssertionError(f"resumed task failed: {resumed}")
        resumed_ui = self.wait_ui_settled(
            pause_conversation, pause_task, "completed"
        )
        self.steps.append(
            {
                "control_id": "task.resume",
                "result": "PASS",
                "task_id": pause_task,
                "status": resumed["status"],
                "backend_used": resumed["metadata"].get("backend_used"),
                "sdk_call_succeeded": resumed["metadata"].get("sdk_call_succeeded"),
                "fake_backend_used": resumed["metadata"].get("fake_backend_used"),
                "api_snapshot": resumed,
                "ui_snapshot": resumed_ui,
                "screenshot": self.shot("21-task-resumed-complete"),
            }
        )
        blocker = wait_status(
            self.api_base, blocker_task, {"completed", "failed"}, timeout=20
        )
        if blocker["status"] != "completed":
            raise AssertionError(f"blocker task failed: {blocker}")

        stop_conversation, stop_task = create_real_task(
            self.api_base,
            f"lifecycle-stop-{stamp}",
            "Inspect all desktop modules read-only and produce a detailed report with "
            "file citations. Do not change files.",
        )
        self.select_conversation(stop_conversation)
        self.page.locator('[data-control-id="task.stop"]').wait_for(timeout=20_000)
        self.click_control("task.stop", accept_dialog=True)
        stopped = wait_status(self.api_base, stop_task, {"failed"}, timeout=30)
        if stopped["metadata"].get("desktop_lifecycle_state") != "stopped":
            raise AssertionError(f"stop lifecycle mismatch: {stopped}")
        stopped_ui = self.wait_ui_settled(
            stop_conversation, stop_task, "stopped"
        )
        self.steps.append(
            {
                "control_id": "task.stop",
                "result": "PASS",
                "task_id": stop_task,
                "status": stopped["status"],
                "lifecycle": stopped["metadata"].get("desktop_lifecycle_state"),
                "terminated_worker_pids": stopped["metadata"].get(
                    "terminated_worker_pids"
                ),
                "api_snapshot": stopped,
                "ui_snapshot": stopped_ui,
                "screenshot": self.shot("22-task-stopped"),
            }
        )

        cancel_conversation, cancel_task = create_real_task(
            self.api_base,
            f"lifecycle-cancel-{stamp}",
            "Inspect the package metadata read-only and explain it in detail. Do not "
            "change files.",
        )
        self.select_conversation(cancel_conversation)
        self.page.locator('[data-control-id="task.cancel"]').wait_for(timeout=20_000)
        self.click_control("task.cancel", accept_dialog=True)
        cancelled = wait_status(self.api_base, cancel_task, {"failed"}, timeout=30)
        if cancelled["metadata"].get("desktop_lifecycle_state") != "cancelled":
            raise AssertionError(f"cancel lifecycle mismatch: {cancelled}")
        self.steps.append(
            {
                "control_id": "task.cancel",
                "result": "PASS",
                "task_id": cancel_task,
                "status": cancelled["status"],
                "lifecycle": cancelled["metadata"].get("desktop_lifecycle_state"),
                "screenshot": self.shot("23-task-cancelled"),
            }
        )

        lifecycle = api_request(self.api_base, "/api/desktop/lifecycle")
        run_root = Path(lifecycle["run_root"])
        repair_dir = run_root / "_scheduler" / "resume-repair-required"
        repair_dir.mkdir(parents=True, exist_ok=True)
        repair_marker = repair_dir / f"{cancel_task}.json"
        repair_marker.write_text(
            json.dumps(
                {
                    "task_id": cancel_task,
                    "reason": "installed lifecycle dogfood fault injection",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self.select_conversation(cancel_conversation)
        self.page.locator('[data-control-id="task.repair"]').wait_for(timeout=20_000)
        self.click_control("task.repair")
        repaired = wait_lifecycle_state(
            self.api_base, cancel_task, "repair_requested"
        )
        self.steps.append(
            {
                "control_id": "task.repair",
                "result": "PASS",
                "task_id": cancel_task,
                "fault_injection": str(repair_marker),
                "lifecycle": repaired["metadata"].get("desktop_lifecycle_state"),
                "screenshot": self.shot("24-task-repair-requested"),
            }
        )

        failed_conversation = cancel_conversation
        failed_task = cancel_task
        self.select_conversation(failed_conversation)
        self.page.locator('[data-control-id="task.retry"]').wait_for(timeout=20_000)
        self.click_control("task.retry", accept_dialog=True)
        retry_summary = wait_new_retry(self.api_base, failed_task)
        retry_task_id = str(retry_summary["task_id"])
        retry_result = wait_status(
            self.api_base, retry_task_id, {"completed", "failed"}, timeout=300
        )
        if retry_result["status"] != "completed":
            raise AssertionError(f"retry did not complete: {retry_result}")
        self.steps.append(
            {
                "control_id": "task.retry",
                "result": "PASS",
                "original_task_id": failed_task,
                "retry_task_id": retry_task_id,
                "status": retry_result["status"],
                "backend_used": retry_result["metadata"].get("backend_used"),
                "sdk_call_succeeded": retry_result["metadata"].get(
                    "sdk_call_succeeded"
                ),
                "fake_backend_used": retry_result["metadata"].get(
                    "fake_backend_used"
                ),
                "screenshot": self.shot("25-task-retry-complete"),
            }
        )

        payload = {
            "schema_version": "1.0",
            "installed_app": lifecycle,
            "steps": self.steps,
            "failed_steps": [
                item["control_id"]
                for item in self.steps
                if item["result"] != "PASS"
            ],
        }
        result_path = self.output / "installed-lifecycle-dogfood.json"
        result_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--api-base", default="http://127.0.0.1:18766")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(
            "docs/evidence/desktop-p0-full-closure/installed-ui"
        ),
    )
    args = parser.parse_args()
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
        result = LifecycleDogfood(
            pages[0], args.api_base, args.output.resolve()
        ).run()
        browser.close()
    print(
        json.dumps(
            {
                "status": "PASS",
                "steps": len(result["steps"]),
                "failed_steps": result["failed_steps"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
