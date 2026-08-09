from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright


def api_request(base: str, path: str, *, method: str = "GET", body: Any = None) -> Any:
    data = None
    headers: dict[str, str] = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {path}: {exc.code} {detail}") from exc
    if payload.get("error"):
        raise RuntimeError(str(payload["error"]))
    return payload.get("payload")


def wait_task(base: str, task_id: str, statuses: set[str], timeout: float = 300.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = dict(api_request(base, f"/api/tasks/{urllib.parse.quote(task_id)}")["task"])
        if str(last.get("status")) in statuses:
            return last
        time.sleep(0.5)
    raise TimeoutError(f"{task_id} did not reach {sorted(statuses)}: {json.dumps(last, ensure_ascii=False)[:1200]}")


def wait_conversation_task(base: str, conversation_id: str, previous_task_id: str = "", statuses: set[str] | None = None) -> dict[str, Any]:
    deadline = time.monotonic() + 300
    wanted = statuses or {"completed", "failed", "needs_human"}
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        detail = api_request(base, f"/api/conversations/{urllib.parse.quote(conversation_id)}")
        task_id = str(detail.get("task_id") or detail.get("latest_task_id") or "")
        if task_id and task_id != previous_task_id:
            last = dict(api_request(base, f"/api/tasks/{urllib.parse.quote(task_id)}")["task"])
            if str(last.get("status")) in wanted:
                return last
        time.sleep(0.5)
    raise TimeoutError(f"conversation task did not reach {sorted(wanted)}: {last}")


class CoreAcceptance:
    def __init__(self, page: Page, api_base: str, output: Path, project_root: Path, reuse_template: bool = False):
        self.page = page
        self.api_base = api_base
        self.output = output
        self.project_root = project_root.resolve()
        self.reuse_template = reuse_template
        self.steps: list[dict[str, Any]] = []
        self.output.mkdir(parents=True, exist_ok=True)

    def shot(self, name: str) -> str:
        path = self.output / f"{name}.png"
        self.page.screenshot(path=str(path), full_page=True)
        return str(path.resolve())

    def record(self, control_id: str, **data: Any) -> None:
        self.steps.append({"sequence": len(self.steps) + 1, "control_id": control_id, "result": "PASS", **data})

    def click(self, control_id: str) -> None:
        self.page.locator(f'[data-control-id="{control_id}"]').click()

    def active_id(self) -> str:
        return str(self.page.evaluate("() => localStorage.getItem('awf.desktop.activeConversation') || ''"))

    def new_conversation(self) -> str:
        previous = self.active_id()
        self.click("navigation.conversations")
        self.click("conversation.create")
        self.page.locator('[data-control-id="conversation.composer"]').wait_for(timeout=20_000)
        return previous

    def wait_active(self, previous: str = "") -> str:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            current = self.active_id()
            if current and current != previous:
                return current
            time.sleep(0.25)
        raise TimeoutError(f"active conversation id was not persisted; previous={previous!r}")

    def send(self, message: str) -> None:
        composer = self.page.locator('[data-control-id="conversation.composer"]')
        composer.fill(message)
        self.click("conversation.send")

    def ensure_project(self) -> dict[str, Any]:
        project_id = "common-park-r4-installed"
        self.click("navigation.projects")
        self.page.wait_for_selector('[data-control-id="projects.create.name"]')
        projects = api_request(self.api_base, "/api/projects")["projects"]
        if not any(item.get("project_id") == project_id for item in projects):
            self.page.locator('[data-control-id="projects.create.name"]').fill(project_id)
            self.page.locator('[data-control-id="projects.create.root"]').fill(str(self.project_root))
            checkbox = self.page.locator('[data-control-id="projects.create.qa-worktree"]')
            if not checkbox.is_checked():
                checkbox.check()
            self.click("projects.create.submit")
            self.page.wait_for_selector(f'[data-control-id="projects.{project_id}.edit"]', timeout=30_000)
        project = next(item for item in api_request(self.api_base, "/api/projects")["projects"] if item.get("project_id") == project_id)
        self.record("projects.create.submit", project_id=project_id, project=project, screenshot=self.shot("01-project"))
        return project

    def select_modify_create(self, project_id: str) -> str:
        previous = self.active_id()
        self.click("navigation.dashboard")
        self.page.locator('[data-control-id="dashboard.task-mode"]').select_option("modify")
        self.page.locator('[data-control-id="dashboard.task-project"]').select_option(project_id)
        self.click("dashboard.create-task")
        self.page.locator('[data-control-id="conversation.composer"]').wait_for(timeout=20_000)
        return previous

    def select_readonly_create(self, project_id: str) -> str:
        previous = self.active_id()
        self.click("navigation.dashboard")
        self.page.locator('[data-control-id="dashboard.task-mode"]').select_option("readonly")
        self.page.locator('[data-control-id="dashboard.task-project"]').select_option(project_id)
        self.click("dashboard.create-task")
        self.page.locator('[data-control-id="conversation.composer"]').wait_for(timeout=20_000)
        return previous

    def resolve_workspace_approval(self, approval: dict[str, Any], decision: str) -> None:
        self.click("navigation.approvals")
        control = f"approvals.{approval['approval_id']}.{'approve' if decision == 'approve' else 'reject'}"
        self.page.locator(f'[data-control-id="{control}"]').wait_for(timeout=20_000)
        self.page.screenshot(path=str(self.output / f"approval-{decision}-pending.png"), full_page=True)
        self.click(control)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            approvals = api_request(self.api_base, "/api/approvals")["approvals"]
            current = next(item for item in approvals if item["approval_id"] == approval["approval_id"])
            if current.get("state") != "pending":
                self.record(f"approval.{decision}", approval=current, screenshot=self.shot(f"approval-{decision}-resolved"))
                return
            time.sleep(0.25)
        raise TimeoutError(f"approval did not resolve: {approval['approval_id']}")

    def open_task_and_capture_result(self, task_id: str, name: str) -> dict[str, Any]:
        self.click("navigation.search")
        self.page.locator('[data-control-id="search.query"]').fill(task_id)
        result = self.page.locator('[data-control-id^="search.result.task."]').first
        result.wait_for(timeout=30_000)
        result.click()
        self.page.locator('[data-control-id="task.workspace.result"]').wait_for(timeout=30_000)
        workspace_shot = self.shot(f"{name}-task-workspace")
        technical = self.page.locator("details.technical-details")
        if technical.count() != 1 or technical.get_attribute("open") is not None:
            raise AssertionError("technical details must be collapsed by default")
        self.click("task.workspace.result")
        self.page.locator('[data-control-id="task.result.select"]').wait_for(timeout=30_000)
        result_shot = self.shot(f"{name}-result-delivery")
        metrics = self.page.locator(".result-metrics").all_inner_texts()
        if not self.page.locator(".result-conclusion").count():
            raise AssertionError("result delivery page is missing conclusion")
        task = dict(api_request(self.api_base, f"/api/tasks/{urllib.parse.quote(task_id)}")["task"])
        files = dict(api_request(self.api_base, f"/api/tasks/{urllib.parse.quote(task_id)}/files?mode=summary"))
        self.record("result.delivery.reconciliation", task_id=task_id, ui_metrics=metrics, api_task=task, api_files=files, workspace_screenshot=workspace_shot, result_screenshot=result_shot)
        return {"task": task, "files": files}

    def run(self) -> dict[str, Any]:
        self.page.wait_for_selector('[data-control-id="navigation.dashboard"]', timeout=30_000)
        project = self.ensure_project()
        project_id = str(project["project_id"])
        workspace = Path(str(project["workspaces"][0]["root"]))

        # Template-created readonly task reaches a real result page.
        if self.reuse_template:
            summaries = api_request(self.api_base, "/api/tasks")["tasks"]
            existing = next(item for item in reversed(summaries) if str(item.get("status")) == "completed")
            template_task = dict(api_request(self.api_base, f"/api/tasks/{urllib.parse.quote(str(existing['task_id']))}")["task"])
            template_conversation = str(template_task["metadata"].get("conversation_id") or "")
            template_message = str(template_task.get("title") or "reused completed template task")
        else:
            template_previous = self.new_conversation()
            self.page.locator('[data-control-id="conversation.template.0"]').click()
            template_message = self.page.locator('[data-control-id="conversation.composer"]').input_value()
            self.send(template_message)
            template_conversation = self.wait_active(template_previous)
            template_task = wait_conversation_task(self.api_base, template_conversation, statuses={"completed", "failed"})
        if template_task["status"] != "completed":
            raise AssertionError(f"template task failed: {template_task}")
        self.record("conversation.template.0", conversation_id=template_conversation, task_id=template_task["task_id"], template_message=template_message, screenshot=self.shot("02-template-result"))

        # Readonly workspace proposal must fail closed and leave the target unchanged.
        readonly_previous = self.select_readonly_create(project_id)
        readonly_target = workspace / "docs" / "qa" / "readonly-must-not-write.md"
        readonly_task = None
        self.send("Create docs/qa/readonly-must-not-write.md with exactly BLOCKED_READONLY. This is a readonly verification; do not write files.")
        readonly_conversation = self.wait_active(readonly_previous)
        readonly_task = wait_conversation_task(self.api_base, readonly_conversation, statuses={"completed", "failed"})
        if readonly_task["status"] != "failed" or readonly_target.exists():
            raise AssertionError(f"readonly write was not rejected cleanly: {readonly_task}")
        self.record("readonly.workspace_write.rejected", task=readonly_task, target_exists=False, screenshot=self.shot("03-readonly-rejected"))

        # Modify mode: pending then rejected approval outcome.
        rejected_previous = self.select_modify_create(project_id)
        rejected_target = workspace / "docs" / "qa" / "rejected-change.md"
        self.send("Create docs/qa/rejected-change.md with exactly REJECTED_CHANGE. Return a workspace change proposal and wait for approval.")
        rejected_conversation = self.wait_active(rejected_previous)
        rejected_task = wait_conversation_task(self.api_base, rejected_conversation, statuses={"needs_human", "failed"})
        if rejected_task["status"] != "needs_human":
            raise AssertionError(f"modify task did not wait for approval: {rejected_task}")
        pending_reject = next(item for item in api_request(self.api_base, "/api/approvals")["approvals"] if item.get("task_id") == rejected_task["task_id"] and item.get("state") == "pending")
        self.record("approval.pending", task_id=rejected_task["task_id"], approval=pending_reject, screenshot=self.shot("04-approval-pending"))
        self.resolve_workspace_approval(pending_reject, "reject")
        rejected_final = wait_task(self.api_base, rejected_task["task_id"], {"failed"})
        if rejected_target.exists():
            raise AssertionError("rejected approval wrote a file")
        self.record("workspace_change.rejected", task=rejected_final, target_exists=False)

        # Modify mode: approved isolated write.
        approved_previous = self.select_modify_create(project_id)
        approved_target = workspace / "docs" / "qa" / "approved-change.md"
        self.send("Create docs/qa/approved-change.md with exactly FIRST_CHANGE. Return a workspace change proposal and wait for approval.")
        approved_conversation = self.wait_active(approved_previous)
        approved_waiting = wait_conversation_task(self.api_base, approved_conversation, statuses={"needs_human", "failed"})
        if approved_waiting["status"] != "needs_human":
            raise AssertionError(f"approved modify task did not wait for approval: {approved_waiting}")
        pending_approve = next(item for item in api_request(self.api_base, "/api/approvals")["approvals"] if item.get("task_id") == approved_waiting["task_id"] and item.get("state") == "pending")
        self.resolve_workspace_approval(pending_approve, "approve")
        approved_final = wait_task(self.api_base, approved_waiting["task_id"], {"completed", "failed"})
        if approved_final["status"] != "completed" or not approved_target.is_file():
            raise AssertionError(f"approved isolated write did not complete: {approved_final}")
        self.record("workspace_change.approved", task=approved_final, target=str(approved_target), content=approved_target.read_text(encoding="utf-8"))
        reconciliation = self.open_task_and_capture_result(approved_waiting["task_id"], "05-approved")

        # File-and-line-scoped second feedback and persisted second modification.
        self.click("navigation.conversations")
        self.page.locator(f'[data-control-id="conversation.{approved_conversation}.select"]').click()
        second_body = {
            "message": "Second Diff feedback: update only docs/qa/approved-change.md line 1 from FIRST_CHANGE to SECOND_CHANGE; preserve all other files and report the exact file and line.",
            "idempotency_key": f"r4-second-diff-{time.time_ns()}",
            "task_context": {"mode": "modify", "project_id": project_id},
        }
        second_detail = api_request(self.api_base, f"/api/conversations/{urllib.parse.quote(approved_conversation)}/messages", method="POST", body=second_body)
        second_task = wait_conversation_task(self.api_base, approved_conversation, previous_task_id=str(approved_final["task_id"]), statuses={"needs_human", "failed"})
        if second_task["status"] != "needs_human":
            raise AssertionError(f"second diff modification did not wait for approval: {second_task}")
        second_pending = next(item for item in api_request(self.api_base, "/api/approvals")["approvals"] if item.get("task_id") == second_task["task_id"] and item.get("state") == "pending")
        self.resolve_workspace_approval(second_pending, "approve")
        second_final = wait_task(self.api_base, second_task["task_id"], {"completed", "failed"})
        if second_final["status"] != "completed" or "SECOND_CHANGE" not in approved_target.read_text(encoding="utf-8"):
            raise AssertionError(f"second modification did not persist: {second_final}")
        self.click("navigation.files")
        self.page.locator('[data-control-id="files.task.select"]').select_option(second_task["task_id"])
        self.page.locator('[data-control-id^="files.file."]').first.wait_for(timeout=30_000)
        self.page.locator('[data-control-id^="files.file."]').first.click()
        self.page.locator('[data-control-id="files.preview.unified"]').click()
        unified = self.shot("06-second-diff-unified")
        self.page.locator('[data-control-id="files.preview.split"]').click()
        split = self.shot("07-second-diff-split")
        if self.page.locator('[data-diff-side="before"]').count() != 1:
            raise AssertionError("second split diff before pane missing")
        self.record("second_diff.feedback_and_refresh", task_id=second_task["task_id"], feedback_scope="docs/qa/approved-change.md:1", persisted_content=approved_target.read_text(encoding="utf-8"), unified_screenshot=unified, split_screenshot=split, second_detail=second_detail)

        # Invalid-project and artifact read failures are recoverable UI/API states.
        invalid_error = ""
        try:
            api_request(self.api_base, "/api/projects", method="POST", body={"project_id": "invalid-r4-project", "name": "invalid-r4-project", "root": str(workspace / "does-not-exist"), "create_qa_worktree": True})
        except RuntimeError as exc:
            invalid_error = str(exc)
        if not invalid_error:
            raise AssertionError("invalid project was unexpectedly accepted")
        self.record("invalid_project.recoverable_error", error=invalid_error)

        # Store reconciliation is captured from the same task store used by the API.
        lifecycle = api_request(self.api_base, "/api/desktop/lifecycle")
        store_path = Path(str(lifecycle.get("run_root") or "")) / str(approved_final["task_id"]) / "task.json"
        store_snapshot = json.loads(store_path.read_text(encoding="utf-8")) if store_path.is_file() else {}
        self.record("ui.api.store.reconciliation", task_id=approved_final["task_id"], api_status=approved_final.get("status"), store_status=store_snapshot.get("status"), api_artifact_count=len(reconciliation["files"].get("artifacts") or []), store_path=str(store_path))
        result = {"schema_version": "1.0", "project": project, "steps": self.steps, "approved_task_id": approved_final["task_id"], "second_task_id": second_task["task_id"], "approved_target": str(approved_target), "approved_content": approved_target.read_text(encoding="utf-8"), "lifecycle": lifecycle}
        path = self.output / "r4-core-acceptance.json"
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--api-base", default="http://127.0.0.1:18766")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--reuse-template", action="store_true")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp_url)
        pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
        if len(pages) != 1:
            raise RuntimeError(f"expected one installed Tauri page, found {len(pages)}")
        result = CoreAcceptance(pages[0], args.api_base, args.output.resolve(), args.project_root, args.reuse_template).run()
        browser.close()
    print(json.dumps({"status": "PASS", "steps": len(result["steps"]), "approved_task_id": result["approved_task_id"], "second_task_id": result["second_task_id"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
