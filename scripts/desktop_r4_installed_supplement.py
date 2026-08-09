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

from playwright.sync_api import Page, sync_playwright


def api(base: str, path: str, *, method: str = "GET", body: Any = None) -> Any:
    data = None
    headers: dict[str, str] = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {path}: {exc.code} {detail}") from exc
    return payload.get("payload")


def wait_port(base: str, timeout: float = 45) -> None:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            api(base, "/api/desktop/lifecycle")
            return
        except Exception as exc:
            last = str(exc)
            time.sleep(0.5)
    raise TimeoutError(f"app server not ready: {last}")


def wait_cdp(url: str, timeout: float = 45) -> None:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url.rstrip("/") + "/json/list", timeout=5) as response:
                if json.loads(response.read()):
                    return
        except Exception as exc:
            last = str(exc)
        time.sleep(0.5)
    raise TimeoutError(f"webview CDP not ready: {last}")


def task_detail(base: str, task_id: str) -> dict[str, Any]:
    return dict(api(base, f"/api/tasks/{urllib.parse.quote(task_id)}")["task"])


def wait_status(base: str, task_id: str, wanted: set[str], timeout: float = 300) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last = task_detail(base, task_id)
    while time.monotonic() < deadline:
        last = task_detail(base, task_id)
        if str(last.get("status")) in wanted:
            return last
        time.sleep(0.5)
    raise TimeoutError(f"{task_id} did not reach {sorted(wanted)}: {json.dumps(last, ensure_ascii=False)[:1200]}")


def wait_task_id(base: str, conversation_id: str, previous: str = "", timeout: float = 45) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        detail = api(base, f"/api/conversations/{urllib.parse.quote(conversation_id)}")
        task_id = str(detail.get("task_id") or detail.get("latest_task_id") or "")
        if task_id and task_id != previous:
            return task_id
        time.sleep(0.5)
    raise TimeoutError(f"task id not persisted for conversation {conversation_id}")


def launch(executable: Path, data_root: Path, cdp_port: int) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["AGENT_WORKFLOW_RUN_ROOT"] = str(data_root)
    # WebView2 exposes its CDP endpoint only while the Release window is
    # visible; CREATE_NO_WINDOW still keeps the launcher console hidden.
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = f"--remote-debugging-port={cdp_port}"
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.Popen([str(executable)], env=env, creationflags=flags)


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


class Supplement:
    def __init__(self, page: Page, base: str, output: Path, project_id: str, project_root: Path):
        self.page = page
        self.base = base
        self.output = output
        self.project_id = project_id
        self.project_root = project_root.resolve()
        self.steps: list[dict[str, Any]] = []
        self.output.mkdir(parents=True, exist_ok=True)

    def shot(self, name: str) -> str:
        path = self.output / f"{name}.png"
        self.page.screenshot(path=str(path), full_page=True)
        return str(path.resolve())

    def record(self, name: str, **data: Any) -> None:
        self.steps.append({"step": name, "status": "PASS", **data})

    def fail(self, name: str, exc: BaseException) -> None:
        self.steps.append({"step": name, "status": "FAIL", "error": f"{type(exc).__name__}: {exc}"})

    def ensure_project(self) -> None:
        projects = api(self.base, "/api/projects")["projects"]
        if any(item.get("project_id") == self.project_id for item in projects):
            return
        api(self.base, "/api/projects", method="POST", body={
            "project_id": self.project_id,
            "name": self.project_id,
            "root": str(self.project_root),
            "create_qa_worktree": True,
        })

    def terminal_allow_same_type(self) -> None:
        self.page.locator('[data-control-id="navigation.terminal"]').click()
        self.page.locator('[data-control-id="terminal.project.select"]').select_option(self.project_id)
        self.page.locator('[data-control-id="terminal.create"]').click()
        self.page.locator('[data-control-id="terminal.command.input"]').wait_for(timeout=30_000)
        deadline = time.monotonic() + 30
        approval = None
        while time.monotonic() < deadline:
            approvals = api(self.base, "/api/approvals")["approvals"]
            approval = next((item for item in reversed(approvals) if item.get("state") == "pending" and item.get("kind") == "terminal_command"), None)
            if approval:
                break
            time.sleep(0.25)
        if not approval:
            self.page.locator('[data-control-id="terminal.command.input"]').fill("python -c \"print(1)\"")
            self.page.locator('[data-control-id="terminal.command.submit"]').click()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                approvals = api(self.base, "/api/approvals")["approvals"]
                approval = next((item for item in reversed(approvals) if item.get("state") == "pending" and item.get("kind") == "terminal_command"), None)
                if approval:
                    break
                time.sleep(0.25)
        if not approval:
            raise AssertionError("terminal approval was not created")
        self.page.locator('[data-control-id="navigation.dashboard"]').click()
        control = f'[data-control-id="dashboard.approval.{approval["approval_id"]}.allow-same-type"]'
        self.page.locator(control).wait_for(timeout=30_000)
        self.page.locator(control).click()
        deadline = time.monotonic() + 30
        resolved = None
        while time.monotonic() < deadline:
            resolved = next(item for item in api(self.base, "/api/approvals")["approvals"] if item.get("approval_id") == approval["approval_id"])
            if resolved.get("state") != "pending":
                break
            time.sleep(0.25)
        if not resolved or resolved.get("decision") != "allow_same_type":
            raise AssertionError(f"same-type approval did not resolve: {resolved}")
        self.record("approval.allow_current_task_same_type", approval=resolved, screenshot=self.shot("supplement-allow-same-type"))

    def create_task(self, message: str, mode: str = "readonly") -> tuple[str, str]:
        previous = str(self.page.evaluate("() => localStorage.getItem('awf.desktop.activeConversation') || ''"))
        self.page.locator('[data-control-id="navigation.dashboard"]').click()
        self.page.locator('[data-control-id="dashboard.task-mode"]').select_option(mode)
        self.page.locator('[data-control-id="dashboard.task-project"]').select_option(self.project_id)
        self.page.locator('[data-control-id="dashboard.create-task"]').click()
        self.page.locator('[data-control-id="conversation.composer"]').wait_for(timeout=30_000)
        self.page.locator('[data-control-id="conversation.composer"]').fill(message)
        self.page.locator('[data-control-id="conversation.send"]').click()
        deadline = time.monotonic() + 30
        conversation_id = ""
        while time.monotonic() < deadline:
            conversation_id = str(self.page.evaluate("() => localStorage.getItem('awf.desktop.activeConversation') || ''"))
            if conversation_id and conversation_id != previous:
                break
            time.sleep(0.25)
        if not conversation_id:
            raise TimeoutError("conversation id not persisted")
        return conversation_id, wait_task_id(self.base, conversation_id)

    def dashboard_retry(self) -> None:
        settings = api(self.base, "/api/settings")
        api(self.base, "/api/settings", method="POST", body={"model": "awf-invalid-model-for-recovery"})
        try:
            conversation_id, task_id = self.create_task("Reply with a short acknowledgement.")
            failed = wait_status(self.base, task_id, {"failed"}, timeout=180)
        finally:
            api(self.base, "/api/settings", method="POST", body={"model": settings["settings"].get("model", "gpt-5.3-codex-spark")})
        self.page.locator('[data-control-id="navigation.dashboard"]').click()
        self.page.screenshot(path=str(self.output / "supplement-dashboard-before-retry.png"), full_page=True)
        controls = self.page.locator('[data-control-id^="dashboard.task."]').evaluate_all("nodes => nodes.map(node => node.getAttribute('data-control-id'))")
        if not any(str(item).endswith(f".{task_id}.retry") for item in controls):
            raise AssertionError(f"failed task missing Dashboard retry control; task={failed}; controls={controls}")
        self.page.locator(f'[data-control-id="dashboard.task.{task_id}.retry"]').click()
        deadline = time.monotonic() + 30
        retry_id = ""
        while time.monotonic() < deadline:
            tasks = api(self.base, "/api/tasks")["tasks"]
            retry_id = next((str(item.get("task_id")) for item in tasks if str(item.get("task_id", "")).startswith(task_id + "-retry-")), "")
            if retry_id:
                break
            time.sleep(0.5)
        if not retry_id:
            raise AssertionError("dashboard retry did not create retry task")
        retried = wait_status(self.base, retry_id, {"completed", "failed"}, timeout=180)
        self.record("dashboard.failed_retry_one_click", failed_task=failed, retry_task_id=retry_id, retry_result=retried, screenshot=self.shot("supplement-dashboard-retry"))

    def dashboard_waiting_approval(self) -> None:
        _conversation_id, task_id = self.create_task(
            "Create a file named .awf-r4-dashboard-approval.txt containing exactly APPROVAL_DASHBOARD_OK.",
            mode="modify",
        )
        waiting = wait_status(self.base, task_id, {"needs_human"}, timeout=180)
        approvals = api(self.base, "/api/approvals")["approvals"]
        approval = next((item for item in reversed(approvals) if item.get("task_id") == task_id and item.get("state") == "pending"), None)
        if not approval:
            raise AssertionError(f"waiting approval missing for task {task_id}: {waiting}")
        self.page.locator('[data-control-id="navigation.dashboard"]').click()
        control = f'[data-control-id="dashboard.approval.{approval["approval_id"]}.allow-same-type"]'
        self.page.locator(control).wait_for(timeout=30_000)
        before_text = self.page.locator("body").inner_text()
        self.page.locator(control).click()
        deadline = time.monotonic() + 45
        resolved = None
        completed = None
        while time.monotonic() < deadline:
            resolved = next(item for item in api(self.base, "/api/approvals")["approvals"] if item.get("approval_id") == approval["approval_id"])
            completed = task_detail(self.base, task_id)
            if resolved.get("state") != "pending" and str(completed.get("status")) in {"completed", "failed"}:
                break
            time.sleep(0.5)
        after_text = self.page.locator("body").inner_text()
        if not resolved or resolved.get("decision") != "allow_same_type":
            raise AssertionError(f"Dashboard approval did not resolve: {resolved}")
        if not completed or str(completed.get("status")) != "completed":
            raise AssertionError(f"Dashboard approval did not complete task: {completed}")
        self.record("dashboard.waiting_approval_one_click", task=completed, approval=resolved, ui_updated_without_manual_refresh=before_text != after_text, screenshot=self.shot("supplement-dashboard-approval"))

    def prepare_restart_resume(self) -> str:
        conversation_id = f"r4-restart-resume-{int(time.time())}"
        detail = api(self.base, "/api/conversations", method="POST", body={
            "conversation_id": conversation_id,
            "message": "Inspect the configured project read-only and return a concise summary.",
            "idempotency_key": f"{conversation_id}-key",
            "task_context": {"mode": "readonly", "project_id": self.project_id},
        })
        task_id = str(detail["task_id"])
        api(self.base, f"/api/tasks/{urllib.parse.quote(task_id)}/actions/pause", method="POST", body={})
        paused = wait_status(self.base, task_id, {"needs_human"}, timeout=30)
        if str(paused.get("metadata", {}).get("desktop_lifecycle_state")) != "paused":
            raise AssertionError(f"restart task did not pause: {paused}")
        self.restart_task_before = paused
        return task_id

    def finish_restart_resume(self, task_id: str) -> None:
        self.page.locator('[data-control-id="navigation.dashboard"]').click()
        control = f'[data-control-id="dashboard.task.{task_id}.resume"]'
        self.page.locator(control).wait_for(timeout=30_000)
        self.page.locator(control).click()
        resumed = wait_status(self.base, task_id, {"completed", "failed"}, timeout=240)
        events = api(self.base, f"/api/tasks/{urllib.parse.quote(task_id)}").get("events", [])
        stage_runs = [str(item.get("stage_run_id") or "") for item in events if item.get("event_type") in {"stage_completed", "workflow.stage_completed"}]
        if len(stage_runs) != len(set(stage_runs)):
            raise AssertionError(f"duplicate completed stage run after restart: {stage_runs}")
        self.record("restart_resume_one_click", task=resumed, before=self.restart_task_before, stage_run_ids=stage_runs, screenshot=self.shot("supplement-restart-resume"))

    def error_recovery(self) -> None:
        try:
            api(self.base, "/api/projects", method="POST", body={"project_id": "supplement-invalid", "name": "supplement-invalid", "root": str(Path.cwd() / "missing-project"), "create_qa_worktree": True})
        except RuntimeError as exc:
            self.record("recoverable.invalid_project", error=str(exc))
        try:
            api(self.base, "/api/tasks/not-a-real-task/files/content?path=missing.txt")
        except RuntimeError as exc:
            self.record("recoverable.diff_artifact_read", error=str(exc))

    def run(self) -> dict[str, Any]:
        self.ensure_project()
        for name, fn in (
            ("approval.allow_current_task_same_type", self.terminal_allow_same_type),
            ("dashboard.waiting_approval_one_click", self.dashboard_waiting_approval),
            ("dashboard.failed_retry_one_click", self.dashboard_retry),
            ("recoverable.error_flows", self.error_recovery),
        ):
            try:
                fn()
            except Exception as exc:
                self.fail(name, exc)
        result = {"schema_version": "1.0", "steps": self.steps, "project_id": self.project_id}
        (self.output / "r4-installed-supplement.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--api-port", type=int, default=18766)
    parser.add_argument("--cdp-port", type=int, default=18770)
    parser.add_argument("--project-root", type=Path, default=Path(r"C:\Users\admin\Documents\common-park"))
    args = parser.parse_args()
    base = f"http://127.0.0.1:{args.api_port}"
    cdp = f"http://127.0.0.1:{args.cdp_port}"
    process = None
    result: dict[str, Any] = {}
    browser = None
    try:
        process = launch(args.executable.resolve(), args.data_root.resolve(), args.cdp_port)
        wait_port(base)
        wait_cdp(cdp)
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(cdp)
            deadline = time.monotonic() + 30
            pages: list[Any] = []
            while time.monotonic() < deadline:
                pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
                if pages:
                    break
                time.sleep(0.5)
            if len(pages) != 1:
                observed = [page.url for context in browser.contexts for page in context.pages]
                raise RuntimeError(f"expected one installed Release page, found {len(pages)}; observed={observed}")
            supplement = Supplement(pages[0], base, args.output.resolve(), "common-park-r4-supplement", args.project_root)
            result = supplement.run()
            try:
                restart_task_id = supplement.prepare_restart_resume()
                browser.close()
                browser = None
                stop_app(process)
                process = None
                try:
                    wait_port(base, timeout=1)
                except Exception as exc:
                    supplement.record("recoverable.app_server_unavailable", error=str(exc))
                restart_cdp_port = args.cdp_port + 1
                process = launch(args.executable.resolve(), args.data_root.resolve(), restart_cdp_port)
                wait_port(base)
                restart_cdp = f"http://127.0.0.1:{restart_cdp_port}"
                wait_cdp(restart_cdp)
                browser = playwright.chromium.connect_over_cdp(restart_cdp)
                pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
                if len(pages) != 1:
                    raise RuntimeError(f"expected one installed Release page after restart, found {len(pages)}")
                supplement.page = pages[0]
                supplement.finish_restart_resume(restart_task_id)
                result = {"schema_version": "1.0", "steps": supplement.steps, "project_id": supplement.project_id}
                (args.output.resolve() / "r4-installed-supplement.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except Exception as exc:
                supplement.fail("restart.resume_one_click", exc)
                result = {"schema_version": "1.0", "steps": supplement.steps, "project_id": supplement.project_id}
                (args.output.resolve() / "r4-installed-supplement.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            browser.close()
    finally:
        stop_app(process)
    print(json.dumps({"status": "RECORDED", "steps": len(result.get("steps", [])), "failed_steps": [item for item in result.get("steps", []) if item.get("status") == "FAIL"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
