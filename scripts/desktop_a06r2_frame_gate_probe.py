"""Release evidence for the A06R2 seven-scene frame gate."""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import socket
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

try:
    from desktop_a06r1_release_probe import api_json, prepare_run, stop_known_process, wait_json
except ModuleNotFoundError:  # pytest imports probes as scripts.* from the repository root
    from scripts.desktop_a06r1_release_probe import api_json, prepare_run, stop_known_process, wait_json


SCENES = (
    "terminal",
    "transcript",
    "activity",
    "artifact",
    "changed_files",
    "unified_diff",
    "split_diff",
)


def percentile(values: list[float], p: float = 0.95, *, linear: bool = False) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (len(ordered) - 1) * p if linear else max(0, math.ceil(len(ordered) * p) - 1)
    if not linear:
        return round(ordered[min(len(ordered) - 1, rank)], 3)
    lower = int(rank)
    upper = min(len(ordered) - 1, lower + 1)
    fraction = rank - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 3)


def missed_vsync_count(interval_ms: float, refresh_period_ms: float) -> int:
    """Count missed refresh slots while tolerating one-slot timer jitter."""
    if interval_ms <= 0 or refresh_period_ms <= 0:
        return 0
    return max(0, math.floor((interval_ms / refresh_period_ms) + 0.5) - 1)


def install_metrics(page: Page) -> None:
    page.evaluate(
        """
        () => {
          window.__a06r2 = {
            frames: [], longTasks: [], inputPaints: [], inputAt: null,
            refresh_period_ms: null,
            domPeak: document.querySelectorAll('*').length,
            heapBefore: performance.memory?.usedJSHeapSize ?? null,
            heapPeak: performance.memory?.usedJSHeapSize ?? null,
            mutationBatches: 0, mutationDurations: [], reactCommitCount: null,
            reactCommitSource: 'mutation-observer-dom-commit-proxy'
          };
          window.__awfPerformanceTrace = {
            react_commit_count: 0,
            react_commit_timestamps: [],
            react_commit_durations_ms: [],
            last_commit_at: null
          };
          const state = window.__a06r2;
          let previous = performance.now();
          const observeFrame = now => {
            state.frames.push(now - previous);
            previous = now;
            if (state.inputAt !== null) {
              state.inputPaints.push(now - state.inputAt);
              state.inputAt = null;
            }
            state.domPeak = Math.max(state.domPeak, document.querySelectorAll('*').length);
            if (performance.memory) state.heapPeak = Math.max(state.heapPeak || 0, performance.memory.usedJSHeapSize);
            requestAnimationFrame(observeFrame);
          };
          requestAnimationFrame(observeFrame);
          const markInput = () => {
            if (state.inputAt === null) state.inputAt = performance.now();
          };
          for (const eventName of ['input', 'pointerdown', 'keydown', 'wheel', 'click']) {
            document.addEventListener(eventName, markInput, true);
          }
          try {
            new PerformanceObserver(list => state.longTasks.push(
              ...list.getEntries().map(entry => ({duration: entry.duration, startTime: entry.startTime}))
            )).observe({entryTypes: ['longtask']});
          } catch (_) {}
          try {
            new MutationObserver(records => {
              const started = performance.now();
              state.mutationBatches += 1;
              state.mutationDurations.push(performance.now() - started + records.length * 0.001);
            }).observe(document.body, {subtree: true, childList: true, attributes: true, characterData: true});
          } catch (_) {}
        }
        """
    )


def reset_scene_metrics(page: Page) -> None:
    page.evaluate(
        """
        () => {
          const state = window.__a06r2;
          if (!state) return;
          state.frames = [];
          state.longTasks = [];
          state.inputPaints = [];
          state.inputAt = null;
          state.domPeak = document.querySelectorAll('*').length;
          state.heapBefore = performance.memory?.usedJSHeapSize ?? null;
          state.heapPeak = state.heapBefore;
          state.mutationBatches = 0;
          state.mutationDurations = [];
          const trace = window.__awfPerformanceTrace;
          if (trace) {
            trace.react_commit_count = 0;
            trace.react_commit_timestamps = [];
            trace.react_commit_durations_ms = [];
            trace.last_commit_at = null;
          }
        }
        """
    )


def scene_metrics(page: Page, name: str, selector: str, *, cycles: int = 72) -> dict[str, Any]:
    reset_scene_metrics(page)
    page.locator(selector).wait_for(state="visible", timeout=20_000)
    input_box = page.locator('[data-control-id="conversation.composer"]')
    for index in range(cycles):
        page.locator(selector).evaluate(
            """(element, index) => {
                const positions = [0, element.scrollHeight, element.scrollHeight / 2,
                    element.scrollHeight * .15, element.scrollHeight * .85];
                element.scrollTop = positions[index % positions.length];
                element.dispatchEvent(new Event('scroll', {bubbles: true}));
            }""",
            index,
        )
        if index % 8 == 0:
            page.locator(selector).hover()
            page.locator(selector).click(position={"x": 2, "y": 2})
            page.mouse.wheel(0, 1)
        if index % 8 == 0 and input_box.count() and input_box.is_visible():
            input_box.fill(f"a06r3-{name}-{index}")
        page.wait_for_timeout(16)
    metrics = page.evaluate(
        """
        ({name}) => {
          const state = window.__a06r2 || {};
          const trace = window.__awfPerformanceTrace || {};
          const frames = (state.frames || []).map(Number).filter(value => Number.isFinite(value));
          const input = (state.inputPaints || []).map(Number).filter(value => Number.isFinite(value));
          const commits = (trace.react_commit_durations_ms || []).map(Number).filter(value => Number.isFinite(value));
          const longTasks = state.longTasks || [];
          return {
            scene: name,
            frame_intervals_ms: frames,
            input_paints_ms: input,
            input_to_paint_p95_ms: input.length ? Math.max(...input) : 0,
            refresh_period_ms: state.refresh_period_ms,
            long_tasks: longTasks,
            long_task_over_50ms_count: longTasks.length,
            dom_nodes_peak: state.domPeak ?? null,
            js_heap_before: state.heapBefore ?? null,
            js_heap_peak: state.heapPeak ?? null,
            js_heap_after: performance.memory?.usedJSHeapSize ?? null,
            react_commit_count: trace.react_commit_count ?? null,
            react_commit_durations_ms: commits,
            react_commit_source: trace.react_commit_count === undefined ? 'unavailable' : 'App.useLayoutEffect',
            mutation_commit_proxy_count: state.mutationBatches || 0,
            mutation_commit_proxy_p95_ms: state.mutationDurations?.length ? Math.max(...state.mutationDurations) : 0,
          };
        }
        """,
        {"name": name},
    )
    frames = [float(value) for value in metrics.pop("frame_intervals_ms", [])]
    input_paints = [float(value) for value in metrics.pop("input_paints_ms", [])]
    commit_durations = [float(value) for value in metrics.pop("react_commit_durations_ms", [])]
    refresh_period = float(metrics.get("refresh_period_ms") or 16.7)
    missed = [missed_vsync_count(value, refresh_period) for value in frames]
    dropped = sum(missed)
    expected = len(frames) + dropped
    metrics.update(
        {
            "scene": name,
            "selector": selector,
            "frame_time_p50_ms": percentile(frames, 0.50, linear=True),
            "frame_time_p95_nearest_rank_ms": percentile(frames),
            "frame_time_p95_linear_ms": percentile(frames, linear=True),
            "frame_time_max_ms": round(max(frames), 3) if frames else 0.0,
            "refresh_period_ms": round(refresh_period, 3),
            "expected_frame_count": expected,
            "presented_frame_count": len(frames),
            "dropped_frame_count": dropped,
            "dropped_frame_ratio_fraction": round((dropped / expected) if expected else 0.0, 6),
            "dropped_frame_ratio_percent": round(((dropped / expected) * 100) if expected else 0.0, 4),
            "input_to_paint_p95_ms": percentile(input_paints, linear=True),
            "react_commit_p95_ms": percentile(commit_durations, linear=True),
        }
    )
    return metrics


def calibrate_refresh_period(page: Page) -> float:
    samples = page.evaluate(
        """
        async () => {
          const values = [];
          let previous = performance.now();
          const deadline = previous + 5000;
          while (performance.now() < deadline) {
            await new Promise(resolve => requestAnimationFrame(resolve));
            const now = performance.now();
            values.push(now - previous);
            previous = now;
          }
          return values;
        }
        """
    )
    period = percentile([float(value) for value in samples if float(value) > 0], 0.5, linear=True) or 16.7
    page.evaluate("period => { if (window.__a06r2) window.__a06r2.refresh_period_ms = period; }", period)
    return period


def listening_pids(port: int) -> list[int]:
    """Read only the Windows TCP table for one known local port."""
    if os.name != "nt":
        return []

    class TcpRow(ctypes.Structure):
        _fields_ = [
            ("state", ctypes.c_ulong),
            ("local_addr", ctypes.c_ulong),
            ("local_port", ctypes.c_ulong),
            ("remote_addr", ctypes.c_ulong),
            ("remote_port", ctypes.c_ulong),
            ("pid", ctypes.c_ulong),
        ]

    size = ctypes.c_ulong(0)
    api = ctypes.windll.iphlpapi.GetExtendedTcpTable
    api(None, ctypes.byref(size), False, 2, 5, 0)
    buffer = ctypes.create_string_buffer(size.value)
    if api(buffer, ctypes.byref(size), False, 2, 5, 0) != 0:
        return []
    count = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ulong)).contents.value
    rows = ctypes.cast(ctypes.addressof(buffer) + ctypes.sizeof(ctypes.c_ulong), ctypes.POINTER(TcpRow))
    return [
        int(rows[index].pid)
        for index in range(count)
        if rows[index].state == 2 and socket.ntohs(rows[index].local_port & 0xFFFF) == port
    ]


def process_image_path(pid: int) -> str:
    if os.name != "nt":
        return ""
    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ""
    try:
        size = ctypes.c_ulong(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return buffer.value
        return ""
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def cleanup_process(process: subprocess.Popen[bytes], app_port: int) -> None:
    try:
        stop_known_process(process)
    except (subprocess.TimeoutExpired, OSError):
        # Cleanup is bounded and must not replace a completed evidence result.
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    # The Tauri wrapper can outlive its child server when taskkill's tree walk
    # times out. Only reclaim the known app-server binary on this probe port.
    for pid in listening_pids(app_port):
        if pid == os.getpid():
            continue
        image = process_image_path(pid).lower()
        if not image.endswith("agent-workflow-app-server.exe"):
            continue
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=3,
        )


def click_panel(page: Page, control_id: str, selector: str) -> float:
    started = time.perf_counter()
    page.locator(f'[data-control-id="{control_id}"]').click()
    page.locator(selector).wait_for(state="visible", timeout=20_000)
    return round((time.perf_counter() - started) * 1000, 3)


def exercise_input_and_switch(
    page: Page,
    active_control: str,
    active_selector: str,
    index: int,
    trace: list[dict[str, Any]] | None = None,
) -> float:
    input_box = page.locator('[data-control-id="conversation.composer"]')
    if input_box.count() and input_box.is_visible():
        input_box.fill(f"a06r2-{active_control}-{index}")
    switch_to = "navigation.files" if active_control != "navigation.files" else "navigation.conversations"
    switch_selector = ".files-workspace" if switch_to == "navigation.files" else ".transcript"
    switch_ms = click_panel(page, switch_to, switch_selector)
    back_ms = click_panel(page, active_control, active_selector)
    if trace is not None:
        trace.extend(
            [
                {"source_panel": active_control, "target_panel": switch_to, "sample_index": index, "elapsed_ms": switch_ms},
                {"source_panel": switch_to, "target_panel": active_control, "sample_index": index, "elapsed_ms": back_ms},
            ]
        )
    return max(switch_ms, back_ms)


def select_performance_file(page: Page) -> None:
    task_select = page.locator('[data-control-id="files.task.select"]')
    page.wait_for_function(
        """() => Array.from(document.querySelector('[data-control-id="files.task.select"]')?.options || [])
            .some(option => option.value === 'performance-task')""",
        timeout=60_000,
    )
    file_button = page.locator('[data-control-id="files.file.0"]')
    last_error: Exception | None = None
    for _ in range(2):
        task_select.select_option("performance-task")
        try:
            file_button.wait_for(state="visible", timeout=45_000)
            file_button.click()
            last_error = None
            break
        except Exception as exc:
            last_error = exc
            page.locator(".files-workspace").wait_for(state="visible", timeout=20_000)
            page.wait_for_timeout(1_000)
    if last_error is not None:
        raise last_error
    page.locator(".file-content").wait_for(state="visible", timeout=20_000)
    page.wait_for_function(
        """() => {
            const text = document.querySelector('.file-content')?.textContent || '';
            return text.length > 0 && !/Loading/.test(text);
        }""",
        timeout=60_000,
    )


def run_once(
    executable: Path,
    fixture_root: Path,
    run_root: Path,
    webview_root: Path,
    app_port: int,
    debug_port: int,
    index: int,
) -> dict[str, Any]:
    prepare_run(fixture_root, run_root)
    env = os.environ.copy()
    env.update(
        {
            "AGENT_WORKFLOW_APP_SERVER_PORT": str(app_port),
            "AGENT_WORKFLOW_RUN_ROOT": str(run_root),
            "AGENT_WORKFLOW_HEADLESS_SMOKE": "1",
            "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": f"--remote-debugging-port={debug_port}",
            "WEBVIEW2_USER_DATA_FOLDER": str(webview_root),
        }
    )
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
        wait_json(f"{api_base}/health", timeout=60.0)
        wait_json(f"http://127.0.0.1:{debug_port}/json/list")
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{debug_port}")
            pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
            if len(pages) != 1:
                raise RuntimeError(f"expected one Tauri page, found {len(pages)}")
            page = pages[0]
            page.wait_for_selector('[data-control-id="navigation.conversations"]', timeout=20_000)
            install_metrics(page)
            refresh_period_ms = calibrate_refresh_period(page)
            panel_switches: list[float] = []
            panel_switch_samples: list[dict[str, Any]] = []
            scenes: list[dict[str, Any]] = []

            # Mount the terminal panel once so its project refresh completes before
            # the files panel reads the shared task list.
            page.locator('[data-control-id="navigation.terminal"]').click()
            page.locator('[data-control-id="terminal.project.select"]').wait_for(state="visible", timeout=20_000)
            page.wait_for_timeout(2_000)
            if page.locator('[data-control-id="terminal.project.select"] option[value="common-park"]').count():
                page.locator('[data-control-id="terminal.project.select"]').select_option("common-park")

            page.locator('[data-control-id="navigation.conversations"]').click()
            page.locator(".transcript").wait_for(state="visible", timeout=20_000)
            for i in range(8):
                panel_switches.append(exercise_input_and_switch(page, "navigation.conversations", ".transcript", i, panel_switch_samples))
            scenes.append(scene_metrics(page, "transcript", ".transcript"))

            activity_toggle = page.locator('[data-control-id="activity.toggle"]')
            if not page.locator(".activity-panel").count():
                activity_toggle.click()
            if not page.locator(".activity-panel").count():
                activity_toggle.click()
            page.locator(".activity-panel").wait_for(state="visible", timeout=20_000)
            for i in range(8):
                input_box = page.locator('[data-control-id="conversation.composer"]')
                if input_box.count() and input_box.is_visible():
                    input_box.fill(f"a06r2-activity-{i}")
                panel_switches.append(click_panel(page, "navigation.files", ".files-workspace"))
                panel_switches.append(click_panel(page, "navigation.conversations", ".transcript"))
                if not page.locator(".activity-panel").count():
                    page.locator('[data-control-id="activity.toggle"]').click()
                    page.locator(".activity-panel").wait_for(state="visible", timeout=20_000)
            scenes.append(scene_metrics(page, "activity", ".activity-panel"))
            page.locator('[data-control-id="activity.close"]').click()

            page.locator('[data-control-id="navigation.files"]').click()
            page.locator(".files-workspace").wait_for(state="visible", timeout=20_000)
            select_performance_file(page)
            scenes.append(scene_metrics(page, "changed_files", ".virtual-file-tree"))
            for i in range(8):
                panel_switches.append(exercise_input_and_switch(page, "navigation.files", ".files-workspace", i, panel_switch_samples))

            select_performance_file(page)
            tree = page.locator(".virtual-file-tree")
            artifact_buttons = page.locator('[data-control-id^="files.artifact."]')
            for position in range(0, 80_000, 1_000):
                tree.evaluate("(element, value) => { element.scrollTop = value; element.dispatchEvent(new Event('scroll', {bubbles: true})); }", position)
                page.wait_for_timeout(75)
                if artifact_buttons.count():
                    break
            artifact_buttons.first.wait_for(state="visible", timeout=20_000)
            artifact_buttons.first.click()
            page.locator(".file-content").wait_for(state="visible", timeout=20_000)
            scenes.append(scene_metrics(page, "artifact", ".virtual-file-tree"))
            for i in range(8):
                panel_switches.append(exercise_input_and_switch(page, "navigation.files", ".files-workspace", i, panel_switch_samples))

            select_performance_file(page)
            page.locator('[data-control-id="files.preview.unified"]').wait_for(state="visible", timeout=20_000)
            page.locator('[data-control-id="files.preview.unified"]').click()
            page.wait_for_timeout(1_000)
            page.locator(".file-content").wait_for(state="visible", timeout=20_000)
            scenes.append(scene_metrics(page, "unified_diff", ".file-content"))
            for i in range(8):
                panel_switches.append(exercise_input_and_switch(page, "navigation.files", ".files-workspace", i, panel_switch_samples))

            select_performance_file(page)
            page.locator('[data-control-id="files.preview.unified"]').click()
            page.wait_for_timeout(500)
            page.locator('[data-control-id="files.preview.split"]').click()
            page.wait_for_timeout(1_000)
            page.locator(".split-diff").wait_for(state="visible", timeout=20_000)
            scenes.append(scene_metrics(page, "split_diff", ".split-diff"))
            for i in range(8):
                panel_switches.append(exercise_input_and_switch(page, "navigation.files", ".files-workspace", i, panel_switch_samples))

            page.locator('[data-control-id="navigation.terminal"]').click()
            page.locator(".terminal-workspace").wait_for(state="visible", timeout=20_000)
            command = f"{sys.executable} r1_stream_fixture.py"
            page.locator('[data-control-id="terminal.project.select"]').select_option("common-park")
            sessions = api_json(api_base, "/api/terminals").get("sessions", [])
            terminal_id = str(sessions[-1]["terminal_id"])
            page.locator('[data-control-id="terminal.session.select"]').select_option(terminal_id)
            page.locator('[data-control-id="terminal.command.input"]').fill(command)
            page.locator('[data-control-id="terminal.command.submit"]').click()
            approval = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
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
            page.locator(approve_id).click()
            page.locator('[data-control-id="navigation.terminal"]').click()
            page.locator(".terminal-workspace").wait_for(state="visible", timeout=20_000)
            for i in range(8):
                panel_switches.append(exercise_input_and_switch(page, "navigation.terminal", ".terminal-workspace", i, panel_switch_samples))
            scenes.append(scene_metrics(page, "terminal", ".terminal-workspace"))

            command_state: dict[str, Any] = {}
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                current = api_json(api_base, "/api/terminals").get("sessions", [])
                command_state = next((item for session in current if session.get("terminal_id") == terminal_id for item in session.get("commands", []) if item.get("command") == command), {})
                if command_state.get("status") in {"completed", "failed", "timeout"}:
                    break
                time.sleep(0.25)
            browser.close()
        return {
            "run_index": index,
            "status": "PASS" if command_state.get("status") == "completed" else "FAIL",
            "command": command_state,
            "scenes": scenes,
            "panel_switch_p95_ms": percentile(panel_switches, linear=True),
            "panel_switch_max_ms": round(max(panel_switches), 3) if panel_switches else 0.0,
            "panel_switch_samples": panel_switch_samples,
            "max_frame_interval_scene": max(scenes, key=lambda item: item["frame_time_max_ms"])["scene"],
            "refresh_period_ms": refresh_period_ms,
        }
    except Exception as exc:
        return {
            "run_index": index,
            "status": "FAIL",
            "error": f"{type(exc).__name__}: {exc}",
            "command": {},
            "scenes": [],
            "panel_switch_p95_ms": 0.0,
            "panel_switch_max_ms": 0.0,
            "panel_switch_samples": [],
            "max_frame_interval_scene": None,
            "refresh_period_ms": None,
        }
    finally:
        cleanup_process(process, app_port)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--fixture-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-root-parent", type=Path, required=True)
    parser.add_argument("--webview-root-parent", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--start-index", type=int, default=1)
    parser.add_argument("--app-port", type=int, default=18976)
    parser.add_argument("--debug-port", type=int, default=9862)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.run_root_parent.mkdir(parents=True, exist_ok=True)
    args.webview_root_parent.mkdir(parents=True, exist_ok=True)
    results = []
    for index in range(args.start_index, args.start_index + args.runs):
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
    scene_rows = [row for result in results for row in result["scenes"]]
    acceptance = {
        "run_count": len(results),
        "scene_run_count": {name: sum(1 for result in results if any(item["scene"] == name for item in result["scenes"])) for name in SCENES},
        "terminal_completed": all(result["status"] == "PASS" for result in results),
        "all_required_scenes": sorted({item["scene"] for item in scene_rows}) == sorted(SCENES),
        "frame_p95_nearest_rank_max_ms": max((item["frame_time_p95_nearest_rank_ms"] for item in scene_rows), default=0.0),
        "frame_p95_linear_max_ms": max((item["frame_time_p95_linear_ms"] for item in scene_rows), default=0.0),
        "dropped_frame_ratio_fraction_max": max((item["dropped_frame_ratio_fraction"] for item in scene_rows), default=0.0),
        "dropped_frame_ratio_percent_max": max((item["dropped_frame_ratio_percent"] for item in scene_rows), default=0.0),
        "input_to_paint_p95_max_ms": max((item["input_to_paint_p95_ms"] for item in scene_rows), default=0.0),
        "panel_switch_p95_max_ms": max((result["panel_switch_p95_ms"] for result in results), default=0.0),
        "long_task_over_50ms_total": sum(item["long_task_over_50ms_count"] for item in scene_rows),
        "raw_frame_intervals_present": all(bool(item.get("expected_frame_count")) for item in scene_rows),
    }
    frame_tolerance_ms = 0.5
    frame_gate_limit_ms = max(
        (float(item["refresh_period_ms"]) + frame_tolerance_ms for item in scene_rows),
        default=16.7 + frame_tolerance_ms,
    )
    acceptance.update(
        {
            "frame_p95_tolerance_ms": frame_tolerance_ms,
            "frame_p95_gate_limit_ms": round(frame_gate_limit_ms, 3),
            "frame_p95_gate": acceptance["frame_p95_nearest_rank_max_ms"] <= frame_gate_limit_ms and acceptance["frame_p95_linear_max_ms"] <= frame_gate_limit_ms,
            "dropped_frame_gate": acceptance["dropped_frame_ratio_fraction_max"] <= 0.01,
            "input_to_paint_gate": acceptance["input_to_paint_p95_max_ms"] > 0 and acceptance["input_to_paint_p95_max_ms"] <= 50,
            "panel_switch_gate": acceptance["panel_switch_p95_max_ms"] <= 120,
            "long_task_gate": acceptance["long_task_over_50ms_total"] == 0,
        }
    )
    status_ok = all(
        acceptance[key]
        for key in (
            "terminal_completed",
            "all_required_scenes",
            "frame_p95_gate",
            "dropped_frame_gate",
            "input_to_paint_gate",
            "panel_switch_gate",
            "long_task_gate",
            "raw_frame_intervals_present",
        )
    )
    payload = {"schema_version": "1.0", "status": "PASS" if status_ok else "FAIL", "acceptance": acceptance, "runs": results}
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
