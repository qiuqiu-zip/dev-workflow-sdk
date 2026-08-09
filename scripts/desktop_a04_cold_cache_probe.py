from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright


def _linear_p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * 0.95
    lower = int(position)
    upper = min(len(ordered) - 1, lower + 1)
    weight = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * weight


def _nearest_rank_p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int((len(ordered) * 0.95) + 0.999999) - 1))
    return ordered[index]


def wait_json(url: str, timeout: float = 20.0) -> Any:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # bounded startup retry
            last_error = exc
            time.sleep(0.2)
    raise TimeoutError(f"timed out waiting for {url}: {last_error}")


def wait_page(browser: Any, timeout: float = 20.0) -> Page:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pages = [
            page
            for context in browser.contexts
            for page in context.pages
            if page.url.startswith("http://tauri.localhost")
        ]
        if pages:
            return pages[0]
        time.sleep(0.2)
    raise TimeoutError("Tauri page did not become available")


def stop_known_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    subprocess.run(
        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=3,
    )
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


def observe_page(page: Page) -> dict[str, Any]:
    return page.evaluate(
        """
        () => ({
          dom_nodes: document.querySelectorAll('*').length,
          heap: performance.memory ? {
            used: performance.memory.usedJSHeapSize,
            total: performance.memory.totalJSHeapSize,
          } : null,
          long_tasks: window.__a04LongTasks || [],
          requests: window.__a04Requests || [],
        })
        """
    )


def measure_scroll_frames(page: Page, selector: str, *, cycles: int = 90) -> dict[str, Any]:
    return page.evaluate(
        """
        async ({selector, cycles}) => {
          const viewport = document.querySelector(selector);
          if (!(viewport instanceof HTMLElement)) {
            return {selector, status: 'missing', frame_times_ms: [], dropped_frame_count: 0};
          }
          const frame_times_ms = [];
          let running = true;
          let previous = null;
          const collect = timestamp => {
            if (!running) return;
            if (previous !== null) frame_times_ms.push(timestamp - previous);
            previous = timestamp;
            requestAnimationFrame(collect);
          };
          requestAnimationFrame(collect);
          const start = viewport.scrollTop;
          const max = Math.max(0, viewport.scrollHeight - viewport.clientHeight);
          for (let index = 0; index < cycles; index += 1) {
            const progress = index / Math.max(1, cycles - 1);
            viewport.scrollTop = progress < 0.5
              ? start + (max - start) * (progress * 2)
              : max - (max - start) * ((progress - 0.5) * 2);
            await new Promise(resolve => requestAnimationFrame(resolve));
          }
          await new Promise(resolve => setTimeout(resolve, 120));
          running = false;
          const dropped_frame_count = frame_times_ms.reduce(
            (count, value) => count + Math.max(0, Math.round(value / 16.7) - 1),
            0,
          );
          const sorted = [...frame_times_ms].sort((a, b) => a - b);
          const percentile = ratio => sorted.length
            ? sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * ratio))]
            : 0;
          return {
            selector,
            status: 'measured',
            frame_count: frame_times_ms.length,
            frame_time_p50_ms: percentile(0.50),
            frame_time_p95_ms: percentile(0.95),
            frame_time_max_ms: sorted.at(-1) || 0,
            dropped_frame_count,
            dropped_frame_ratio: frame_times_ms.length
              ? dropped_frame_count / frame_times_ms.length
              : 0,
            scroll_height: viewport.scrollHeight,
            client_height: viewport.clientHeight,
          };
        }
        """,
        {"selector": selector, "cycles": cycles},
    )


def run_once(
    *,
    executable: Path,
    fixture_root: Path,
    run_root: Path,
    webview_root: Path,
    app_port: int,
    debug_port: int,
) -> dict[str, Any]:
    if run_root.exists():
        raise FileExistsError(f"refusing to overwrite {run_root}")
    shutil.copytree(fixture_root, run_root)
    # The fixture is reusable data; each cold run gets a newly generated desktop bootstrap.
    (run_root / "_desktop" / "bootstrap.json").unlink(missing_ok=True)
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
    started = time.perf_counter()
    browser = None
    try:
        wait_json(f"http://127.0.0.1:{app_port}/health")
        wait_json(f"http://127.0.0.1:{debug_port}/json/list")
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(
                f"http://127.0.0.1:{debug_port}"
            )
            page = wait_page(browser)
            page.evaluate(
                """
                () => {
                  window.__a04LongTasks = [];
                  window.__a04Requests = [];
                  window.__a05 = {
                    click_received_at: null,
                    first_raf_after_click: null,
                    panel_mounted_at: null,
                    frames: [],
                    stop_frames: false,
                  };
                  document.addEventListener('click', event => {
                    const target = event.target instanceof Element
                      ? event.target.closest('[data-control-id="navigation.files"]')
                      : null;
                    if (target && window.__a05.click_received_at === null) {
                      window.__a05.click_received_at = performance.now();
                    }
                  }, true);
                  const collectFrame = timestamp => {
                    if (window.__a05.stop_frames) return;
                    window.__a05.frames.push(timestamp);
                    if (window.__a05.click_received_at !== null && window.__a05.first_raf_after_click === null) {
                      window.__a05.first_raf_after_click = timestamp;
                    }
                    if (window.__a05.click_received_at !== null
                      && window.__a05.panel_mounted_at === null
                      && document.querySelector('[data-control-id="files.task.select"]')) {
                      window.__a05.panel_mounted_at = timestamp;
                    }
                    requestAnimationFrame(collectFrame);
                  };
                  requestAnimationFrame(collectFrame);
                  try {
                    new PerformanceObserver(list => window.__a04LongTasks.push(
                      ...list.getEntries().map(entry => ({
                        duration: entry.duration,
                        startTime: entry.startTime,
                        name: entry.name,
                        entryType: entry.entryType,
                        attribution: Array.from(entry.attribution || []).map(item => ({
                          name: item.name,
                          containerType: item.containerType,
                          containerName: item.containerName,
                          containerSrc: item.containerSrc,
                        })),
                      }))
                    )).observe({entryTypes: ['longtask']});
                  } catch (_) {}
                }
                """
            )
            requests: list[str] = []
            request_started: dict[str, float] = {}
            request_timings: list[dict[str, Any]] = []
            page.on("request", lambda request: (requests.append(request.url), request_started.__setitem__(request.url, time.perf_counter())))
            def on_response(response: Any) -> None:
                started_at = request_started.get(response.url)
                if started_at is not None:
                    request_timings.append({"url": response.url, "elapsed_ms": round((time.perf_counter() - started_at) * 1000, 3), "status": response.status})
            page.on("response", on_response)
            page.locator('[data-control-id="navigation.files"]').wait_for(
                state="visible", timeout=10_000
            )
            click_started = time.perf_counter()
            page.locator('[data-control-id="navigation.files"]').click()
            page.locator('[data-control-id="files.task.select"]').wait_for(
                state="visible", timeout=10_000
            )
            visual_feedback_ms = (time.perf_counter() - click_started) * 1000
            click_trace = page.evaluate("window.__a05")
            click_received_to_raf_ms = None
            click_received_to_panel_ms = None
            if click_trace.get("click_received_at") is not None:
                if click_trace.get("first_raf_after_click") is not None:
                    click_received_to_raf_ms = click_trace["first_raf_after_click"] - click_trace["click_received_at"]
                if click_trace.get("panel_mounted_at") is not None:
                    click_received_to_panel_ms = click_trace["panel_mounted_at"] - click_trace["click_received_at"]
            page.locator(
                '[data-control-id="files.task.select"] option[value="performance-task"]'
            ).wait_for(state="attached", timeout=10_000)
            page.locator('[data-control-id="files.task.select"]').select_option(
                "performance-task"
            )
            page.locator('[data-control-id="files.file.0"]').wait_for(
                state="visible", timeout=10_000
            )
            summary_ready_ms = (time.perf_counter() - click_started) * 1000
            page.wait_for_function(
                "() => document.querySelector('.virtual-text.file-content pre')?.textContent?.includes('A03 diff line 000000')",
                timeout=10_000,
            )
            content_ready_ms = (time.perf_counter() - click_started) * 1000
            page.locator('[data-control-id="navigation.terminal"]').click()
            page.locator('[data-control-id="terminal.session.select"]').wait_for(
                state="visible", timeout=10_000
            )
            page.locator('[data-control-id="terminal.command.input"]').fill("echo a05-bounded-input")
            switch_started = time.perf_counter()
            page.locator('[data-control-id="navigation.files"]').click()
            page.locator('[data-control-id="files.task.select"]').wait_for(
                state="visible", timeout=10_000
            )
            panel_switch_ms = (time.perf_counter() - switch_started) * 1000
            files_frames = measure_scroll_frames(page, ".files-workspace")
            page.locator('[data-control-id="navigation.terminal"]').click()
            page.locator('[data-control-id="terminal.session.select"]').wait_for(
                state="visible", timeout=10_000
            )
            page.locator('.terminal-output section').wait_for(
                state="visible", timeout=10_000
            )
            page.wait_for_timeout(250)
            terminal_frames = measure_scroll_frames(page, ".terminal-workspace")
            page.wait_for_timeout(300)
            observed = observe_page(page)
            observed["requests"] = requests
            page.evaluate("window.__a05.stop_frames = true")
            terminal_text = page.locator(".terminal-text").all_text_contents()
            terminal_commands = page.locator(".terminal-output section").count()
            return {
                "status": "PASS",
                "app_pid": process.pid,
                "app_port": app_port,
                "debug_port": debug_port,
                "visual_feedback_ms": round(
                    click_received_to_raf_ms if click_received_to_raf_ms is not None else visual_feedback_ms,
                    3,
                ),
                "task_select_visible_ms": round(visual_feedback_ms, 3),
                "click_received_to_raf_ms": round(click_received_to_raf_ms, 3) if click_received_to_raf_ms is not None else None,
                "click_received_to_panel_ms": round(click_received_to_panel_ms, 3) if click_received_to_panel_ms is not None else None,
                "summary_ready_ms": round(summary_ready_ms, 3),
                "content_ready_ms": round(content_ready_ms, 3),
                "panel_switch_ms": round(panel_switch_ms, 3),
                "files_frames": files_frames,
                "terminal_frames": terminal_frames,
                "terminal_command_count": terminal_commands,
                "terminal_fixture_bounded_text_length": sum(len(item) for item in terminal_text),
                "long_task_over_50ms_count": len(observed["long_tasks"]),
                "long_task_details": observed["long_tasks"],
                "dom_nodes": observed["dom_nodes"],
                "heap": observed["heap"],
                "request_paths": observed["requests"],
                "request_timings": request_timings,
                "cold_files_data_ready_under_2000ms": content_ready_ms <= 2000,
                "click_to_visual_feedback_under_100ms": (
                    (click_received_to_panel_ms if click_received_to_panel_ms is not None else visual_feedback_ms) <= 100
                ),
            }
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        stop_known_process(process)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--fixture-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-root-parent", type=Path, required=True)
    parser.add_argument("--webview-root-parent", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--app-port", type=int, default=18876)
    parser.add_argument("--debug-port", type=int, default=9762)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.run_root_parent.mkdir(parents=True, exist_ok=True)
    args.webview_root_parent.mkdir(parents=True, exist_ok=True)
    results = []
    for index in range(1, args.runs + 1):
        result = run_once(
            executable=args.executable.resolve(),
            fixture_root=args.fixture_root.resolve(),
            run_root=(args.run_root_parent / f"run-{index:02d}").resolve(),
            webview_root=(args.webview_root_parent / f"webview-{index:02d}").resolve(),
            # The production UI currently targets its fixed Tauri sidecar port.
            # Runs are sequential, so reuse it after the known process is stopped.
            app_port=args.app_port,
            debug_port=args.debug_port + index - 1,
        )
        result["run_index"] = index
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    payload = {
        "schema_version": "1.0",
        "status": "PASS" if all(item["status"] == "PASS" for item in results) else "FAIL",
        "fixture_root": str(args.fixture_root.resolve()),
        "runs": results,
        "acceptance": {
            "run_count": len(results),
            "cold_files_data_ready_p95_ms_nearest_rank": _nearest_rank_p95(
                [item["content_ready_ms"] for item in results]
            ),
            "cold_files_data_ready_p95_ms_linear": _linear_p95(
                [item["content_ready_ms"] for item in results]
            ),
            "cold_files_data_ready_under_2000ms": all(
                item["cold_files_data_ready_under_2000ms"] for item in results
            ),
            "long_task_over_50ms_count_zero": all(
                item["long_task_over_50ms_count"] == 0 for item in results
            ),
            "click_to_visual_feedback_p95_ms_linear": _linear_p95(
                [item["visual_feedback_ms"] for item in results]
            ),
            "click_to_visual_feedback_p95_ms_nearest_rank": _nearest_rank_p95(
                [item["visual_feedback_ms"] for item in results]
            ),
            "panel_switch_p95_ms_linear": _linear_p95(
                [item["panel_switch_ms"] for item in results]
            ),
        },
    }
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
