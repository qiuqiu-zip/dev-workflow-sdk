from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright


def api(base: str, path: str, *, method: str = "GET", body: Any = None) -> Any:
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))["payload"]
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"{method} {path}: {exc.code} {exc.read().decode('utf-8', errors='replace')}") from exc


def wait_api(base: str, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            api(base, "/api/desktop/lifecycle")
            return
        except Exception:
            time.sleep(0.5)
    raise TimeoutError("Release App Server did not become ready")


def wait_down(base: str, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            api(base, "/api/desktop/lifecycle")
        except Exception:
            return
        time.sleep(0.25)
    raise TimeoutError("Release App Server stayed reachable after stop")


def wait_cdp(cdp: str, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(cdp.rstrip("/") + "/json/list", timeout=3) as response:
                if json.loads(response.read().decode("utf-8")):
                    return
        except Exception:
            time.sleep(0.5)
    raise TimeoutError("Release WebView CDP did not become ready")


def task_detail(base: str, task_id: str) -> dict[str, Any]:
    return dict(api(base, f"/api/tasks/{urllib.parse.quote(task_id)}")["task"])


def wait_task(base: str, task_id: str, statuses: set[str], timeout: float = 240) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last = task_detail(base, task_id)
    while time.monotonic() < deadline:
        last = task_detail(base, task_id)
        if str(last.get("status")) in statuses:
            return last
        time.sleep(0.5)
    raise TimeoutError(f"task {task_id} did not reach {sorted(statuses)}: {last}")


def launch(executable: Path, data_root: Path, cdp_port: int) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["AGENT_WORKFLOW_RUN_ROOT"] = str(data_root.resolve())
    env["WEBVIEW2_USER_DATA_FOLDER"] = str((data_root / f"_webview2-{cdp_port}").resolve())
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = f"--remote-debugging-port={cdp_port}"
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.Popen([str(executable.resolve())], env=env, creationflags=flags)


def stop_app(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=30, check=False)
    else:
        process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--api-port", type=int, default=18766)
    parser.add_argument("--cdp-port", type=int, default=18790)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    base = f"http://127.0.0.1:{args.api_port}"
    cdp = f"http://127.0.0.1:{args.cdp_port}"
    process = None
    result: dict[str, Any] = {}
    try:
        process = launch(args.executable, args.data_root, args.cdp_port)
        wait_api(base)
        wait_cdp(cdp)
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(cdp)
            pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
            if len(pages) != 1:
                raise RuntimeError(f"expected one Release page before restart, found {len(pages)}")
            first_page = pages[0]
            first_page.wait_for_selector('[data-control-id="navigation.dashboard"]', timeout=30_000)
            first_screenshot = args.output.parent / "restart-resume-before.png"
            first_page.screenshot(path=str(first_screenshot), full_page=True)
            conversation_id = f"r4-restart-acceptance-{int(time.time())}"
            created = api(base, "/api/conversations", method="POST", body={
                "conversation_id": conversation_id,
                "message": "Inspect the configured project read-only and provide a concise summary.",
                "idempotency_key": f"{conversation_id}-key",
                "task_context": {"mode": "readonly", "project_id": "common-park-r4-supplement"},
            })
            task_id = str(created["task_id"])
            api(base, f"/api/tasks/{urllib.parse.quote(task_id)}/actions/pause", method="POST", body={})
            paused = wait_task(base, task_id, {"needs_human"}, timeout=30)
            if str(paused.get("metadata", {}).get("desktop_lifecycle_state")) != "paused":
                raise AssertionError(f"task did not enter paused lifecycle: {paused}")
            browser.close()
        stop_app(process)
        process = None
        wait_down(base)
        process = launch(args.executable, args.data_root, args.cdp_port + 1)
        restarted_cdp = f"http://127.0.0.1:{args.cdp_port + 1}"
        wait_api(base)
        wait_cdp(restarted_cdp)
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(restarted_cdp)
            pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
            if len(pages) != 1:
                raise RuntimeError(f"expected one Release page after restart, found {len(pages)}")
            page = pages[0]
            page.wait_for_selector('[data-control-id="navigation.dashboard"]', timeout=30_000)
            page.locator('[data-control-id="navigation.dashboard"]').click()
            control = f'[data-control-id="dashboard.task.{task_id}.resume"]'
            page.locator(control).wait_for(timeout=30_000)
            page.locator(control).click()
            resumed = wait_task(base, task_id, {"completed", "failed"}, timeout=240)
            detail = api(base, f"/api/tasks/{urllib.parse.quote(task_id)}")
            events = detail.get("events", [])
            completed_runs = [
                str(item.get("stage_run_id") or "")
                for item in events
                if item.get("event_type") in {"stage_completed", "workflow.stage_completed"}
            ]
            if len(completed_runs) != len(set(completed_runs)):
                raise AssertionError(f"duplicate completed stage runs: {completed_runs}")
            second_screenshot = args.output.parent / "restart-resume-after.png"
            page.screenshot(path=str(second_screenshot), full_page=True)
            result = {
                "schema_version": "1.0",
                "result": "PASS" if resumed.get("status") == "completed" else "FAIL",
                "task_id": task_id,
                "paused_before_restart": paused,
                "resumed_after_restart": resumed,
                "api_was_unreachable_between_runs": True,
                "one_click_control": f"dashboard.task.{task_id}.resume",
                "completed_stage_run_ids": completed_runs,
                "duplicate_completed_stage_runs": False,
                "before_screenshot": str(first_screenshot.resolve()),
                "after_screenshot": str(second_screenshot.resolve()),
            }
            browser.close()
    finally:
        stop_app(process)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": result.get("result", "FAILED"), "output": str(args.output.resolve())}, ensure_ascii=False))
    return 0 if result.get("result") == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
