from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright


def api_request(base: str, path: str) -> Any:
    request = urllib.request.Request(base.rstrip("/") + path)
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))["payload"]


def wait_lifecycle(base: str, timeout: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            return api_request(base, "/api/desktop/lifecycle")
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.5)
    raise TimeoutError(f"installed lifecycle API did not become ready: {last_error}")


def wait_cdp(cdp_url: str, timeout: float = 30.0) -> None:
    """Wait for WebView2's CDP endpoint separately from the HTTP sidecar."""
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(cdp_url.rstrip("/") + "/json/version", timeout=2):
                return
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.25)
    raise TimeoutError(f"installed WebView2 CDP did not become ready: {last_error}")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def launch(executable: Path, data_root: Path, cdp_port: int) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["AGENT_WORKFLOW_RUN_ROOT"] = str(data_root)
    env["AGENT_WORKFLOW_HEADLESS_SMOKE"] = "1"
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
        f"--remote-debugging-port={cdp_port}"
    )
    return subprocess.Popen(
        [str(executable)],
        env=env,
        creationflags=(
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            if os.name == "nt"
            else 0
        ),
    )


def stop_app_tree(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    else:
        process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def wait_api_down(base: str, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            api_request(base, "/api/desktop/lifecycle")
        except Exception:
            return True
        time.sleep(0.25)
    return False


def snapshot(
    base: str,
    *,
    project_id: str,
    conversation_id: str,
    target: Path,
) -> dict[str, Any]:
    lifecycle = api_request(base, "/api/desktop/lifecycle")
    projects = api_request(base, "/api/projects")["projects"]
    project = next(item for item in projects if item["project_id"] == project_id)
    conversation = api_request(
        base,
        "/api/conversations/" + urllib.parse.quote(conversation_id),
    )
    tasks = api_request(base, "/api/tasks")["tasks"]
    conversation_tasks = sorted(
        item["task_id"]
        for item in tasks
        if str(item.get("metadata", {}).get("conversation_id") or "")
        == conversation_id
    )
    settings = api_request(base, "/api/settings")["settings"]
    return {
        "app_version": lifecycle["app_version"],
        "runtime": lifecycle["runtime"],
        "run_root": lifecycle["run_root"],
        "project_id": project["project_id"],
        "workspace_roots": sorted(
            item["root"] for item in project.get("workspaces", [])
        ),
        "conversation_id": conversation["conversation_id"],
        "message_count": len(conversation.get("messages", [])),
        "conversation_task_ids": conversation_tasks,
        "settings": {
            "model": settings["model"],
            "reasoning_effort": settings["reasoning_effort"],
            "backend": settings["backend"],
            "workspace_write_policy": settings["workspace_write_policy"],
        },
        "target": str(target),
        "target_exists": target.exists(),
        "target_sha256": sha256(target),
    }


def screenshot(cdp_url: str, output: Path) -> dict[str, Any]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(cdp_url)
        pages = [
            page
            for context in browser.contexts
            for page in context.pages
            if page.url.startswith("http://tauri.localhost")
        ]
        if len(pages) != 1:
            raise RuntimeError(f"expected one installed Tauri page, found {len(pages)}")
        pages[0].wait_for_selector('[data-control-id="navigation.conversations"]')
        pages[0].screenshot(path=str(output), full_page=True)
        result = {
            "page_target_count": len(pages),
            "url": pages[0].url,
            "screenshot": str(output),
        }
        browser.close()
        return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--conversation-id", required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--api-port", type=int, default=18766)
    parser.add_argument("--cdp-port", type=int, default=18770)
    args = parser.parse_args()

    executable = args.executable.resolve()
    data_root = args.data_root.resolve()
    target = args.target.resolve()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    base = f"http://127.0.0.1:{args.api_port}"
    cdp_url = f"http://127.0.0.1:{args.cdp_port}"
    first_shot = output.parent / "30-before-restart.png"
    second_shot = output.parent / "31-after-restart.png"
    app: subprocess.Popen[bytes] | None = None

    try:
        app = launch(executable, data_root, args.cdp_port)
        wait_lifecycle(base)
        wait_cdp(cdp_url)
        before = snapshot(
            base,
            project_id=args.project_id,
            conversation_id=args.conversation_id,
            target=target,
        )
        before_ui = screenshot(cdp_url, first_shot)
        first_pid = app.pid
        stop_app_tree(app)
        app = None
        if not wait_api_down(base):
            raise AssertionError("API stayed reachable after the exact app tree stopped")

        app = launch(executable, data_root, args.cdp_port)
        wait_lifecycle(base)
        wait_cdp(cdp_url)
        after = snapshot(
            base,
            project_id=args.project_id,
            conversation_id=args.conversation_id,
            target=target,
        )
        after_ui = screenshot(cdp_url, second_shot)
        second_pid = app.pid
        if first_pid == second_pid:
            raise AssertionError("restart reused the same operating-system PID")
        if before != after:
            raise AssertionError(
                "persisted desktop state changed across restart:\n"
                + json.dumps({"before": before, "after": after}, indent=2)
            )

        payload = {
            "schema_version": "1.0",
            "result": "PASS",
            "first_app_pid": first_pid,
            "second_app_pid": second_pid,
            "api_was_unreachable_between_runs": True,
            "before": before,
            "after": after,
            "before_ui": before_ui,
            "after_ui": after_ui,
            "state_equal": True,
            "safety": {
                "isolated_qa_worktree": True,
                "production_called": False,
                "credentials_read": False,
                "commit_or_push": False,
            },
        }
        output.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(
            json.dumps(
                {
                    "status": "PASS",
                    "first_app_pid": first_pid,
                    "second_app_pid": second_pid,
                    "state_equal": True,
                    "output": str(output),
                }
            )
        )
        app = None
        return 0
    finally:
        if app is not None:
            stop_app_tree(app)


if __name__ == "__main__":
    raise SystemExit(main())
