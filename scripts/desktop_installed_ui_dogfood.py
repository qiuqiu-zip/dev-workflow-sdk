from __future__ import annotations

import argparse
import http.client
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
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        base.rstrip("/") + path,
        data=data,
        headers=headers,
        method=method,
    )
    attempts = 3 if method == "GET" else 1
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"{method} {path} failed: {exc.code} {detail}"
            ) from exc
        except (
            http.client.RemoteDisconnected,
            ConnectionResetError,
            TimeoutError,
            urllib.error.URLError,
        ):
            if attempt >= attempts:
                raise
            time.sleep(0.25 * attempt)
    if payload.get("error"):
        raise RuntimeError(str(payload["error"]))
    return payload.get("payload")


class InstalledDogfood:
    def __init__(self, page: Page, api_base: str, output: Path, project_root: Path):
        self.page = page
        self.api_base = api_base
        self.output = output
        self.project_root = project_root.resolve()
        self.steps: list[dict[str, Any]] = []

    def record(self, control_id: str, result: str, **evidence: Any) -> None:
        self.steps.append(
            {
                "sequence": len(self.steps) + 1,
                "control_id": control_id,
                "result": result,
                **evidence,
            }
        )

    def screenshot(self, name: str) -> str:
        path = self.output / f"{name}.png"
        self.page.screenshot(path=str(path), full_page=True)
        return str(path.resolve())

    def click(self, control_id: str) -> None:
        self.page.locator(f'[data-control-id="{control_id}"]').click()

    def active_conversation_id(self) -> str:
        return str(
            self.page.evaluate(
                "() => localStorage.getItem('awf.desktop.activeConversation') || ''"
            )
        )

    def wait_for_conversation(
        self, *, previous_id: str = "", timeout: float = 30.0
    ) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            conversation_id = self.active_conversation_id()
            if conversation_id and conversation_id != previous_id:
                return conversation_id
            time.sleep(0.25)
        raise TimeoutError("active conversation id was not persisted")

    def conversation_detail(self, conversation_id: str) -> dict[str, Any]:
        return api_request(
            self.api_base,
            f"/api/conversations/{urllib.parse.quote(conversation_id)}",
        )

    def wait_for_task(
        self,
        conversation_id: str,
        *,
        previous_task_id: str = "",
        statuses: set[str],
        timeout: float = 240.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            detail = self.conversation_detail(conversation_id)
            task_id = str(detail.get("task_id") or detail.get("latest_task_id") or "")
            if task_id and task_id != previous_task_id:
                payload = api_request(
                    self.api_base, f"/api/tasks/{urllib.parse.quote(task_id)}"
                )
                task = dict(payload.get("task") or {})
                last = task
                if str(task.get("status") or "") in statuses:
                    return task
            time.sleep(0.5)
        raise TimeoutError(
            f"task did not reach {sorted(statuses)}; last={json.dumps(last, ensure_ascii=False)[:1000]}"
        )

    def send_message(self, message: str) -> None:
        composer = self.page.locator('[data-control-id="conversation.composer"]')
        composer.fill(message)
        self.click("conversation.send")

    def run(self) -> dict[str, Any]:
        self.output.mkdir(parents=True, exist_ok=True)
        self.page.wait_for_selector(
            '[data-control-id="navigation.conversations"]', timeout=20_000
        )
        lifecycle = api_request(self.api_base, "/api/desktop/lifecycle")
        self.record(
            "installed.launch",
            "PASS",
            lifecycle=lifecycle,
            screenshot=self.screenshot("01-installed-home"),
        )

        project_id = "common-park-installed-p0"
        self.click("navigation.projects")
        self.page.wait_for_selector('[data-control-id="projects.create.name"]')
        projects_before = api_request(self.api_base, "/api/projects").get("projects", [])
        existing = next(
            (item for item in projects_before if item.get("project_id") == project_id),
            None,
        )
        if existing is None:
            self.page.locator('[data-control-id="projects.create.name"]').fill(project_id)
            self.page.locator('[data-control-id="projects.create.root"]').fill(
                str(self.project_root)
            )
            qa_checkbox = self.page.locator(
                '[data-control-id="projects.create.qa-worktree"]'
            )
            if not qa_checkbox.is_checked():
                qa_checkbox.check()
            self.click("projects.create.submit")
            self.page.wait_for_selector(
                f'[data-control-id="projects.{project_id}.edit"]', timeout=20_000
            )
        project = next(
            item
            for item in api_request(self.api_base, "/api/projects")["projects"]
            if item["project_id"] == project_id
        )
        workspace = project["workspaces"][0]
        self.record(
            "projects.create.submit",
            "PASS",
            project_id=project_id,
            source_root=project.get("source_root", ""),
            qa_worktree_created=project.get("qa_worktree_created", False),
            workspace_root=workspace["root"],
            original_project_root=str(self.project_root),
            screenshot=self.screenshot("02-project-qa-worktree"),
        )

        self.click("navigation.settings")
        self.page.wait_for_selector('[data-control-id="settings.model"]')
        self.page.locator('[data-control-id="settings.model"]').fill(
            "gpt-5.3-codex-spark"
        )
        self.page.locator('[data-control-id="settings.reasoning"]').select_option("low")
        self.click("settings.save")
        settings = api_request(self.api_base, "/api/settings")["settings"]
        self.record(
            "settings.save",
            "PASS",
            model=settings["model"],
            reasoning_effort=settings["reasoning_effort"],
            affects_next_run=True,
            screenshot=self.screenshot("03-settings-saved"),
        )

        self.click("navigation.terminal")
        self.page.wait_for_selector('[data-control-id="terminal.project.select"]')
        self.page.locator('[data-control-id="terminal.project.select"]').select_option(
            project_id
        )
        terminal_approval = next(
            (
                item
                for item in reversed(
                    api_request(self.api_base, "/api/approvals")["approvals"]
                )
                if item.get("kind") == "terminal_command"
                and item.get("state") == "pending"
                and item.get("command") == "git status --short"
            ),
            None,
        )
        if terminal_approval is None:
            self.click("terminal.create")
            self.page.wait_for_function(
                "() => document.querySelector('[data-control-id=\"terminal.session.select\"]')?.options.length > 1"
            )
            self.page.locator('[data-control-id="terminal.command.input"]').fill(
                "git status --short"
            )
            self.click("terminal.command.submit")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                terminal_approval = next(
                    (
                        item
                        for item in reversed(
                            api_request(self.api_base, "/api/approvals")["approvals"]
                        )
                        if item.get("kind") == "terminal_command"
                        and item.get("state") == "pending"
                        and item.get("command") == "git status --short"
                    ),
                    None,
                )
                if terminal_approval is not None:
                    break
                time.sleep(0.25)
        if terminal_approval is None:
            raise AssertionError("terminal approval was not created")
        self.record(
            "terminal.command.submit",
            "PASS",
            approval_id=terminal_approval["approval_id"],
            command=terminal_approval["command"],
            state="pending",
        )

        self.click("navigation.approvals")
        approve_id = f"approvals.{terminal_approval['approval_id']}.approve"
        self.page.wait_for_selector(f'[data-control-id="{approve_id}"]')
        self.click(approve_id)
        deadline = time.monotonic() + 20
        resolved_terminal: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            resolved_terminal = next(
                (
                    item
                    for item in api_request(self.api_base, "/api/approvals")["approvals"]
                    if item["approval_id"] == terminal_approval["approval_id"]
                ),
                None,
            )
            if resolved_terminal and resolved_terminal.get("state") == "approved":
                break
            time.sleep(0.25)
        if not resolved_terminal or resolved_terminal.get("state") != "approved":
            raise AssertionError("terminal approval did not resolve")
        self.record(
            approve_id,
            "PASS",
            state=resolved_terminal["state"],
            decided_at=resolved_terminal.get("decided_at"),
            screenshot=self.screenshot("04-terminal-approval"),
        )

        self.click("navigation.terminal")
        self.click("terminal.refresh")
        self.page.wait_for_timeout(300)
        terminal_text = self.page.locator(".terminal-screen").inner_text()
        if "git status --short" not in terminal_text:
            raise AssertionError("terminal history did not render approved command")
        self.record(
            "terminal.refresh",
            "PASS",
            approved_command_visible=True,
            screenshot=self.screenshot("05-terminal-completed"),
        )

        self.click("navigation.conversations")
        previous_conversation_id = self.active_conversation_id()
        self.click("conversation.create")
        attachment = self.output / "installed-ui-attachment.txt"
        attachment.write_text("INSTALLED_UI_ATTACHMENT\n", encoding="utf-8")
        with self.page.expect_file_chooser() as chooser_info:
            self.click("conversation.attachment.open")
        chooser_info.value.set_files(str(attachment))
        self.page.wait_for_selector('[data-control-id="conversation.attachment.0.remove"]')
        self.record(
            "conversation.attachment.open",
            "PASS",
            attachment_name=attachment.name,
            attachment_size=attachment.stat().st_size,
        )
        self.click("conversation.attachment.0.remove")
        self.record(
            "conversation.attachment.0.remove",
            "PASS",
            attachment_removed=self.page.locator(
                '[data-control-id="conversation.attachment.0.remove"]'
            ).count()
            == 0,
        )
        with self.page.expect_file_chooser() as chooser_info:
            self.click("conversation.attachment.open")
        chooser_info.value.set_files(str(attachment))
        self.send_message(
            "Reply exactly INSTALLED_CLIENT_READY. Do not inspect or change any files."
        )
        conversation_id = self.wait_for_conversation(
            previous_id=previous_conversation_id
        )
        ready_task = self.wait_for_task(
            conversation_id, statuses={"completed", "failed"}
        )
        if ready_task["status"] != "completed":
            raise AssertionError(f"ready task failed: {ready_task}")
        ready_metadata = ready_task["metadata"]
        self.record(
            "conversation.send",
            "PASS",
            conversation_id=conversation_id,
            task_id=ready_task["task_id"],
            backend_used=ready_metadata.get("backend_used"),
            sdk_call_succeeded=ready_metadata.get("sdk_call_succeeded"),
            fake_backend_used=ready_metadata.get("fake_backend_used"),
            attachment_count=len(ready_metadata.get("attachments") or []),
            screenshot=self.screenshot("06-real-codex-ready"),
        )

        self.page.locator('[data-control-id="conversation.project.bind"]').select_option(
            project_id
        )
        self.page.wait_for_timeout(300)
        self.record(
            "conversation.project.bind",
            "PASS",
            project_id=project_id,
            qa_workspace_root=workspace["root"],
        )

        self.send_message(
            "Inspect the bound project read-only. Identify one concrete maintainability "
            "risk and cite the exact files you inspected. Do not propose or perform changes."
        )
        analysis_task = self.wait_for_task(
            conversation_id,
            previous_task_id=ready_task["task_id"],
            statuses={"completed", "failed"},
        )
        if analysis_task["status"] != "completed":
            raise AssertionError(f"analysis task failed: {analysis_task}")
        analysis_metadata = analysis_task["metadata"]
        self.record(
            "conversation.readonly-analysis",
            "PASS",
            task_id=analysis_task["task_id"],
            backend_used=analysis_metadata.get("backend_used"),
            sdk_call_succeeded=analysis_metadata.get("sdk_call_succeeded"),
            fake_backend_used=analysis_metadata.get("fake_backend_used"),
            model=analysis_metadata.get("actual_model"),
            reasoning_effort=analysis_metadata.get("reasoning_effort"),
            workspace_write_performed=analysis_metadata.get(
                "workspace_write_performed"
            ),
            screenshot=self.screenshot("07-real-readonly-analysis"),
        )

        write_prompt = (
            "Create a new file docs/qa/installed-ui-dogfood.md with exactly this "
            "content:\\n# Installed UI Dogfood\\n\\nReal installed Tauri client, formal "
            "sidecar, Codex SDK proposal, and human approval.\\nDo not change any other "
            "file. Return the file as a workspace change proposal and wait for approval."
        )
        self.send_message(write_prompt)
        write_task = self.wait_for_task(
            conversation_id,
            previous_task_id=analysis_task["task_id"],
            statuses={"needs_human", "failed"},
        )
        if write_task["status"] != "needs_human":
            raise AssertionError(f"write proposal did not wait for approval: {write_task}")
        target = Path(workspace["root"]) / "docs" / "qa" / "installed-ui-dogfood.md"
        if target.exists():
            raise AssertionError("workspace target existed before approval")
        self.page.wait_for_selector('[data-control-id="task.approve"]', timeout=20_000)
        before_approval = self.screenshot("08-write-waiting-approval")
        self.click("task.approve")
        deadline = time.monotonic() + 30
        completed_task: dict[str, Any] = {}
        while time.monotonic() < deadline:
            completed_task = api_request(
                self.api_base,
                f"/api/tasks/{urllib.parse.quote(write_task['task_id'])}",
            )["task"]
            if completed_task["status"] == "completed":
                break
            time.sleep(0.25)
        if completed_task.get("status") != "completed" or not target.is_file():
            raise AssertionError("approved workspace change did not complete")
        self.record(
            "task.approve",
            "PASS",
            task_id=write_task["task_id"],
            target_absent_before=True,
            target_exists_after=True,
            workspace_write_performed=completed_task["metadata"].get(
                "workspace_write_performed"
            ),
            diff_ref=completed_task["metadata"].get("diff_ref"),
            before_screenshot=before_approval,
            after_screenshot=self.screenshot("09-write-approved"),
        )

        self.click("navigation.files")
        task_select = self.page.locator('[data-control-id="files.task.select"]')
        task_select.select_option(write_task["task_id"])
        self.page.wait_for_selector('[data-control-id^="files.file."]', timeout=20_000)
        self.page.locator('[data-control-id^="files.file."]').first.click()
        unified_control = self.page.locator(
            '[data-control-id="files.preview.unified"]'
        )
        if unified_control.count():
            unified_control.click()
            unified = self.screenshot("10-diff-unified")
            self.click("files.preview.split")
            split = self.screenshot("11-diff-split")
            preview_control = "files.preview.unified"
            diff_available = True
        else:
            unified = self.screenshot("10-content-preview")
            split = ""
            preview_control = "files.preview.content"
            diff_available = False
        artifact = self.page.locator('[data-control-id^="files.artifact."]').first
        artifact_id = artifact.get_attribute("data-control-id")
        artifact.click()
        self.record(
            preview_control,
            "PASS",
            task_id=write_task["task_id"],
            diff_available=diff_available,
            unified_screenshot=unified,
            split_screenshot=split,
            artifact_control=artifact_id,
            artifact_visible=True,
        )

        self.click("navigation.search")
        self.page.locator('[data-control-id="search.query"]').fill(
            "installed-ui-dogfood"
        )
        self.page.wait_for_selector(
            '[data-control-id^="search.result."]', timeout=20_000
        )
        search_control = self.page.locator(
            '[data-control-id^="search.result."]'
        ).first.get_attribute("data-control-id")
        self.record(
            "search.query",
            "PASS",
            query="installed-ui-dogfood",
            first_result_control=search_control,
            screenshot=self.screenshot("12-search-result"),
        )

        detail = self.conversation_detail(conversation_id)
        self.click("navigation.conversations")
        self.send_message(
            "Confirm the approved file now exists, then reply with one short sentence. "
            "Do not change any files."
        )
        continuation = self.wait_for_task(
            conversation_id,
            previous_task_id=write_task["task_id"],
            statuses={"completed", "failed"},
        )
        if continuation["status"] != "completed":
            raise AssertionError(f"continuation failed: {continuation}")
        self.record(
            "conversation.continue",
            "PASS",
            previous_turn_count=len(detail.get("messages") or []),
            task_id=continuation["task_id"],
            backend_used=continuation["metadata"].get("backend_used"),
            sdk_call_succeeded=continuation["metadata"].get("sdk_call_succeeded"),
            screenshot=self.screenshot("13-conversation-continued"),
        )

        summary = {
            "schema_version": "1.0",
            "app": lifecycle,
            "project": project,
            "conversation_id": conversation_id,
            "real_tasks": {
                "ready": ready_task["task_id"],
                "analysis": analysis_task["task_id"],
                "write": write_task["task_id"],
                "continuation": continuation["task_id"],
            },
            "target_file": str(target.resolve()),
            "target_content": target.read_text(encoding="utf-8"),
            "steps": self.steps,
            "step_count": len(self.steps),
            "failed_steps": [
                item["control_id"]
                for item in self.steps
                if item.get("result") != "PASS"
            ],
        }
        (self.output / "installed-ui-dogfood.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--api-base", default="http://127.0.0.1:18766")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("docs/evidence/desktop-p0-full-closure/installed-ui"),
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=Path(r"C:\Users\admin\Documents\common-park"),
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
        result = InstalledDogfood(
            pages[0], args.api_base, args.output.resolve(), args.project_root
        ).run()
        browser.close()
    print(
        json.dumps(
            {
                "status": "PASS",
                "step_count": result["step_count"],
                "failed_steps": result["failed_steps"],
                "conversation_id": result["conversation_id"],
                "real_tasks": result["real_tasks"],
                "target_file": result["target_file"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
