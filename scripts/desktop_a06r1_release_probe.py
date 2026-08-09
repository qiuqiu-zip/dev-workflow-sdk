"""Release Tauri evidence for A06R1 terminal streaming and large-data scenes."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

from agent_workflow_sdk.desktop.control_service import DesktopControlService


def wait_json(url: str, timeout: float = 30.0) -> Any:
    import urllib.request

    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # pragma: no cover - platform startup timing
            last = exc
            time.sleep(0.2)
    raise TimeoutError(f"timed out waiting for {url}: {last}")


def api_json(base: str, path: str) -> dict[str, Any]:
    import urllib.request

    with urllib.request.urlopen(base.rstrip("/") + path, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return dict(payload.get("payload") or {})


def stop_known_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    subprocess.run(
        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=5,
    )
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def start_metrics(page: Page) -> None:
    page.evaluate(
        """
        () => {
          window.__r1 = {frames: [], longTasks: [], inputAt: null, inputPaint: null};
          const state = window.__r1;
          let previous = performance.now();
          const frame = now => {
            state.frames.push(now - previous);
            previous = now;
            if (state.inputAt !== null && state.inputPaint === null && now >= state.inputAt) {
              state.inputPaint = now;
            }
            requestAnimationFrame(frame);
          };
          requestAnimationFrame(frame);
          document.addEventListener('input', () => {
            state.inputAt = performance.now();
            state.inputPaint = null;
          }, true);
          try {
            new PerformanceObserver(list => state.longTasks.push(
              ...list.getEntries().map(entry => ({duration: entry.duration, startTime: entry.startTime}))
            )).observe({entryTypes: ['longtask']});
          } catch (_) {}
        }
        """
    )


def scroll_and_interact(page: Page, selector: str, *, cycles: int = 30) -> dict[str, Any]:
    return dict(
        page.evaluate(
            """
            async ({selector, cycles}) => {
              const element = document.querySelector(selector);
              if (!element) return {available: false, frames: [], scroll_height: 0};
              const frames = [];
              let previous = performance.now();
              for (let index = 0; index < cycles; index += 1) {
                await new Promise(resolve => requestAnimationFrame(resolve));
                const now = performance.now();
                frames.push(now - previous);
                previous = now;
                element.scrollTop = index % 2
                  ? element.scrollHeight
                  : Math.max(0, element.scrollHeight / 2);
                if (index % 5 === 0) element.dispatchEvent(new Event('scroll', {bubbles: true}));
              }
              return {available: true, frames, scroll_height: element.scrollHeight, client_height: element.clientHeight};
            }
            """,
            {"selector": selector, "cycles": cycles},
        )
    )


def percentile(values: list[float], p: float = 0.95) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(len(ordered) * p) - 1))
    return round(ordered[index], 3)


def scene(page: Page, name: str, selector: str) -> dict[str, Any]:
    result = scroll_and_interact(page, selector)
    frames = [float(value) for value in result.pop("frames", [])]
    return {
        "scene": name,
        "selector": selector,
        **result,
        "frame_count": len(frames),
        "frame_p95_ms": percentile(frames),
        "frame_max_ms": round(max(frames), 3) if frames else 0.0,
        "dropped_frame_count": sum(value > 16.7 for value in frames),
    }


def prepare_run(fixture_root: Path, run_root: Path) -> None:
    shutil.copytree(fixture_root, run_root)
    (run_root / "_desktop" / "bootstrap.json").unlink(missing_ok=True)
    workspace = run_root / "a03-workspace"
    fixture = workspace / "r1_stream_fixture.py"
    fixture.write_text(
        "import sys, time\n"
        "chunk = b'R1' * 32768\n"
        "for _ in range(153):\n"
        "    sys.stdout.buffer.write(chunk)\n"
        "    sys.stdout.buffer.flush()\n"
        "    time.sleep(0.02)\n",
        encoding="utf-8",
    )
    service = DesktopControlService(run_root)
    try:
        service.create_project({"project_id": "common-park", "name": "common-park", "root": str(workspace)})
    except Exception:
        pass
    service.create_terminal({"project_id": "common-park"})


def run_once(executable: Path, fixture_root: Path, run_root: Path, webview_root: Path, app_port: int, debug_port: int, index: int) -> dict[str, Any]:
    prepare_run(fixture_root, run_root)
    env = os.environ.copy()
    env.update({
        "AGENT_WORKFLOW_APP_SERVER_PORT": str(app_port),
        "AGENT_WORKFLOW_RUN_ROOT": str(run_root),
        "AGENT_WORKFLOW_HEADLESS_SMOKE": "1",
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": f"--remote-debugging-port={debug_port}",
        "WEBVIEW2_USER_DATA_FOLDER": str(webview_root),
    })
    process = subprocess.Popen(
        [str(executable)],
        cwd=str(executable.parents[4]),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    api_base = f"http://127.0.0.1:{app_port}"
    try:
        wait_json(f"{api_base}/health")
        wait_json(f"http://127.0.0.1:{debug_port}/json/list")
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{debug_port}")
            pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
            if len(pages) != 1:
                raise RuntimeError(f"expected one Tauri page, found {len(pages)}")
            page = pages[0]
            page.wait_for_selector('[data-control-id="navigation.terminal"]', timeout=20_000)
            start_metrics(page)

            page.locator('[data-control-id="navigation.conversations"]').click()
            page.locator('[data-control-id="navigation.terminal"]').click()
            page.locator('[data-control-id="terminal.project.select"]').wait_for(state="visible", timeout=10_000)
            page.wait_for_timeout(1_000)
            project_options = page.locator('[data-control-id="terminal.project.select"] option').all_text_contents()
            if not page.locator('[data-control-id="terminal.project.select"] option[value="common-park"]').count():
                diagnostics = page.evaluate("() => ({body: document.body.innerText.slice(-2000), urls: performance.getEntriesByType('resource').map(item => item.name).filter(name => name.includes('/api/'))})")
                raise RuntimeError(f"common-park project option missing: options={project_options}, api={api_json(api_base, '/api/projects')}, diagnostics={diagnostics}")
            page.locator('[data-control-id="terminal.project.select"]').select_option("common-park")
            sessions = api_json(api_base, "/api/terminals").get("sessions", [])
            terminal_id = str(sessions[-1]["terminal_id"])
            page.locator('[data-control-id="terminal.session.select"]').select_option(terminal_id)
            command = f"{sys.executable} r1_stream_fixture.py"
            page.locator('[data-control-id="terminal.command.input"]').fill(command)
            request_started = time.perf_counter()
            page.locator('[data-control-id="terminal.command.submit"]').click()
            approval: dict[str, Any] | None = None
            while time.monotonic() < request_started + 10:
                approvals = api_json(api_base, "/api/approvals").get("approvals", [])
                approval = next((item for item in reversed(approvals) if item.get("command") == command and item.get("state") == "pending"), None)
                if approval:
                    break
                time.sleep(0.1)
            if not approval:
                raise AssertionError("terminal approval was not created")
            page.locator('[data-control-id="navigation.approvals"]').click()
            approve_id = f'[data-control-id="approvals.{approval["approval_id"]}.approve"]'
            page.locator(approve_id).wait_for(state="visible", timeout=10_000)
            approval_started = time.perf_counter()
            page.locator(approve_id).click()
            approval_reply_ms = (time.perf_counter() - approval_started) * 1000
            page.locator('[data-control-id="navigation.terminal"]').click()
            page.locator('[data-control-id="terminal.command.input"]').wait_for(state="visible", timeout=10_000)

            interaction_started = time.perf_counter()
            for action_index in range(10):
                page.locator('[data-control-id="terminal.command.input"]').fill(f"echo r1-{action_index}")
                page.locator('[data-control-id="navigation.conversations"]').click()
                page.locator('.transcript').wait_for(state="visible", timeout=10_000)
                page.locator('.transcript').evaluate("(element, value) => { element.scrollTop = value; }", action_index * 100)
                page.locator('[data-control-id="navigation.files"]').click()
                page.locator('.files-workspace').wait_for(state="visible", timeout=10_000)
                page.locator('.files-workspace').evaluate("element => { element.scrollTop = element.scrollHeight; }")
                page.locator('[data-control-id="navigation.terminal"]').click()
                page.locator('.terminal-workspace').wait_for(state="visible", timeout=10_000)
                page.locator('.terminal-workspace').evaluate("element => { element.scrollTop = element.scrollHeight; }")
            interaction_ms = (time.perf_counter() - interaction_started) * 1000

            deadline = time.monotonic() + 30
            command_state: dict[str, Any] = {}
            while time.monotonic() < deadline:
                current = api_json(api_base, "/api/terminals").get("sessions", [])
                command_state = next((item for session in current if session.get("terminal_id") == terminal_id for item in session.get("commands", []) if item.get("command") == command), {})
                if command_state.get("status") in {"completed", "failed", "timeout"}:
                    break
                time.sleep(0.1)

            scenes = [scene(page, "terminal", ".terminal-workspace")]
            page.locator('[data-control-id="navigation.conversations"]').click()
            conversation_selector = '[data-control-id^="conversation."][data-control-id$=".select"]'
            if page.locator(conversation_selector).count():
                page.locator(conversation_selector).first.click()
                page.wait_for_timeout(500)
            scenes.append(scene(page, "transcript", ".transcript"))
            if page.locator('[data-control-id="activity.toggle"]').count():
                if not page.locator('.activity-panel').count():
                    page.locator('[data-control-id="activity.toggle"]').click()
                    page.wait_for_timeout(250)
                scenes.append(scene(page, "activity", ".activity-panel"))
            page.locator('[data-control-id="navigation.files"]').click()
            page.locator('[data-control-id="files.task.select"]').select_option("performance-task")
            page.locator('[data-control-id="files.file.0"]').wait_for(state="visible", timeout=20_000)
            page.locator('[data-control-id="files.file.0"]').click()
            scenes.append(scene(page, "changed_files", ".files-workspace"))
            if page.locator('[data-control-id="files.preview.unified"]').count():
                page.locator('[data-control-id="files.preview.unified"]').click()
                scenes.append(scene(page, "unified_diff", ".file-content"))
                page.locator('[data-control-id="files.preview.split"]').click()
                scenes.append(scene(page, "split_diff", ".split-diff"))

            metrics = page.evaluate("() => window.__r1")
            browser.close()
        command_state["preview_length"] = len(str(command_state.get("stdout") or ""))
        command_state["approval_reply_ms"] = round(approval_reply_ms, 3)
        command_state["interaction_ms"] = round(interaction_ms, 3)
        command_state["generated_bytes"] = 153 * 65536
        command_state["received_stdout_bytes"] = command_state.get("stdout_bytes", 0)
        command_state["loss"] = command_state.get("output_loss_count", 0)
        command_state["order"] = command_state.get("output_order_error_count", 0)
        command_state["duplicate"] = command_state.get("duplicated_output_chunk_count", 0)
        command_state["bounded"] = command_state.get("terminal_buffer_is_bounded") is True
        return {
            "status": "PASS" if command_state.get("status") == "completed" else "FAIL",
            "run_index": index,
            "app_pid": process.pid,
            "command": command_state,
            "scenes": scenes,
            "frame_p95_ms": percentile([float(value) for value in metrics.get("frames", [])]),
            "frame_max_ms": round(max(metrics.get("frames", []) or [0]), 3),
            "dropped_frame_count": sum(float(value) > 16.7 for value in metrics.get("frames", [])),
            "input_to_paint_ms": round((metrics.get("inputPaint") or 0) - (metrics.get("inputAt") or 0), 3),
            "long_task_over_50ms_count": len(metrics.get("longTasks", [])),
        }
    finally:
        stop_known_process(process)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--fixture-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-root-parent", type=Path, required=True)
    parser.add_argument("--webview-root-parent", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--app-port", type=int, default=18876)
    parser.add_argument("--debug-port", type=int, default=9762)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.run_root_parent.mkdir(parents=True, exist_ok=True)
    args.webview_root_parent.mkdir(parents=True, exist_ok=True)
    results = []
    for index in range(1, args.runs + 1):
        result = run_once(
            args.executable.resolve(),
            args.fixture_root.resolve(),
            (args.run_root_parent / f"run-{index:02d}").resolve(),
            (args.webview_root_parent / f"webview-{index:02d}").resolve(),
            args.app_port,
            args.debug_port + index - 1,
            index,
        )
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    payload = {
        "schema_version": "1.0",
        "status": "PASS" if all(item["status"] == "PASS" for item in results) else "FAIL",
        "runs": results,
        "acceptance": {
            "run_count": len(results),
            "terminal_completed": all(item["command"].get("status") == "completed" for item in results),
            "generated_bytes": all(item["command"].get("generated_bytes") == 10_027_008 for item in results),
            "received_bytes": all(item["command"].get("received_stdout_bytes") == 10_027_008 for item in results),
            "loss_zero": all(item["command"].get("loss") == 0 for item in results),
            "order_zero": all(item["command"].get("order") == 0 for item in results),
            "duplicate_zero": all(item["command"].get("duplicate") == 0 for item in results),
            "bounded": all(item["command"].get("bounded") for item in results),
            "frame_p95_ms": percentile([item["frame_p95_ms"] for item in results]),
            "frame_max_ms": max(item["frame_max_ms"] for item in results) if results else 0,
            "long_task_over_50ms_count": sum(item["long_task_over_50ms_count"] for item in results),
            "scene_names": sorted({scene_item["scene"] for item in results for scene_item in item["scenes"]}),
        },
    }
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
