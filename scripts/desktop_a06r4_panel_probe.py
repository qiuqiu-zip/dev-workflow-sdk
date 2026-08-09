"""Bounded A06R4 panel-switch attribution probe for the Release desktop build."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import psutil
except ModuleNotFoundError:  # pragma: no cover - the probe reports unavailable metrics
    psutil = None

from playwright.sync_api import Page, sync_playwright

try:
    from desktop_a06r1_release_probe import api_json, prepare_run, stop_known_process, wait_json
except ModuleNotFoundError:
    from scripts.desktop_a06r1_release_probe import api_json, prepare_run, stop_known_process, wait_json

try:
    from desktop_a06r2_frame_gate_probe import percentile
except ModuleNotFoundError:
    from scripts.desktop_a06r2_frame_gate_probe import percentile


PANEL_SELECTORS = {
    "conversations": ".transcript",
    "files": ".files-workspace",
    "terminal": ".terminal-workspace",
    "approvals": ".approval-list",
    "settings": ".settings-form",
}

PAIR_CYCLES = (
    ("conversations", "files"),
    ("terminal", "files"),
    ("files", "approvals"),
    ("files", "settings"),
)


def install_switch_trace(page: Page) -> None:
    page.evaluate(
        """
        () => {
          const targetSelector = {
            conversations: '.transcript', files: '.files-workspace',
            terminal: '.terminal-workspace', approvals: '.approval-list',
            settings: '.settings-form'
          };
          const state = window.__a06r4 = {switches: [], active: null, long_tasks: []};
          try {
            new PerformanceObserver(list => state.long_tasks.push(
              ...list.getEntries().map(entry => ({startTime: entry.startTime, duration: entry.duration}))
            )).observe({entryTypes: ['longtask']});
          } catch (_) {}
          const now = () => performance.now();
          const visible = selector => {
            const node = document.querySelector(selector);
            if (!node) return false;
            const rect = node.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0 && getComputedStyle(node).display !== 'none';
          };
          const contentReady = target => {
            const selector = targetSelector[target];
            const node = document.querySelector(selector);
            if (!node || !visible(selector)) return false;
            if (target === 'settings') return !!node.querySelector('[data-control-id="settings.model"]');
            if (target === 'files') return !!node.querySelector('[data-control-id="files.task.select"]');
            return (node.textContent || '').trim().length > 0;
          };
          const finish = () => {
            const item = state.active;
            if (!item) return;
            const target = item.target;
            const selector = targetSelector[target];
            if (!item.panel_shell_at && visible(selector)) {
              item.panel_shell_at = now();
              performance.mark(`a06r4:${target}:panel-shell`);
            }
            if (!item.first_raf_after_commit_at && item.commit_at) {
              item.first_raf_after_commit_at = now();
            }
            if (!item.first_meaningful_content_at && contentReady(target)) {
              item.first_meaningful_content_at = now();
              performance.mark(`a06r4:${target}:meaningful-content`);
            }
            if (item.panel_shell_at && item.first_meaningful_content_at) {
              state.switches.push({...item, long_task_over_50ms_count: state.long_tasks.filter(entry =>
                entry.startTime >= item.click_at && entry.duration > 50).length,
                resources: performance.getEntriesByType('resource')
                .filter(entry => entry.name.includes('/api/') && entry.startTime >= item.click_at)
                .slice(-30).map(entry => ({name: entry.name, startTime: entry.startTime,
                  responseEnd: entry.responseEnd, duration: entry.duration}))});
              state.active = null;
              return;
            }
            requestAnimationFrame(finish);
          };
          document.addEventListener('pointerdown', event => {
            const button = event.target.closest?.('[data-control-id^="navigation."]');
            if (!button) return;
            const control = button.getAttribute('data-control-id') || '';
            state.active = {target: control.replace('navigation.', ''), pointerdown_at: now(),
              click_at: null, navigation_state_update_at: null, commit_at: null,
              first_raf_after_commit_at: null, panel_shell_at: null,
              first_meaningful_content_at: null};
          }, true);
          document.addEventListener('click', event => {
            const button = event.target.closest?.('[data-control-id^="navigation."]');
            if (!button || !state.active) return;
            state.active.click_at = now();
            state.active.navigation_state_update_at = now();
            const start = state.active.click_at;
            requestAnimationFrame(() => {
              if (!state.active || state.active.click_at !== start) return;
              const trace = window.__awfPerformanceTrace || {};
              state.active.commit_at = trace.last_commit_at || now();
              finish();
            });
          }, true);
        }
        """
    )


def reset_switch_trace(page: Page) -> None:
    page.evaluate(
        """
        () => {
          if (window.__a06r4) { window.__a06r4.active = null; window.__a06r4.switches = []; }
          const trace = window.__awfPerformanceTrace;
          if (trace) {
            trace.react_commit_count = 0;
            trace.react_commit_timestamps = [];
                trace.react_commit_durations_ms = [];
            trace.last_commit_at = null;
          }
          if (window.__a06r4) window.__a06r4.long_tasks = [];
        }
        """
    )


def known_process_metrics(root_pid: int) -> dict[str, Any]:
    """Inspect only the probe root and its descendants; never enumerate the system."""
    if psutil is None:
        return {"available": False, "reason": "psutil unavailable", "process_count": None}
    try:
        root = psutil.Process(root_pid)
        processes = [root, *root.children(recursive=True)]
        rows = []
        cpu_total = 0.0
        memory_total = 0
        for proc in processes:
            try:
                cpu = proc.cpu_percent(interval=0.05)
                memory = proc.memory_info().rss
                cpu_total += cpu
                memory_total += memory
                rows.append({"pid": proc.pid, "name": proc.name(), "cpu_percent": cpu, "rss_bytes": memory})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return {"available": True, "root_pid": root_pid, "process_count": len(rows),
                "cpu_percent_total": round(cpu_total, 3), "rss_bytes_total": memory_total,
                "processes": rows}
    except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
        return {"available": True, "root_pid": root_pid, "process_count": 0, "error": str(exc)}


def port_is_clear(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", port)) != 0


def wait_port_clear(port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_is_clear(port):
            return True
        time.sleep(0.1)
    return port_is_clear(port)


def switch_once(page: Page, target: str, source: str, index: int) -> dict[str, Any]:
    reset_switch_trace(page)
    target_selector = PANEL_SELECTORS[target]
    control = page.locator(f'[data-control-id="navigation.{target}"]')
    probe_started = time.perf_counter()
    click_started = time.perf_counter()
    try:
        control.click()
        click_returned = time.perf_counter()
        page.locator(target_selector).wait_for(state="visible", timeout=20_000)
        wait_returned = time.perf_counter()
    except Exception as exc:
        failed_at = time.perf_counter()
        diagnostic = page.evaluate(
            """() => ({href: location.href, body_tail: (document.body?.innerText || '').slice(-1200),
              active: window.__a06r4?.active || null, resources: performance.getEntriesByType('resource')
                .filter(entry => entry.name.includes('/api/')).slice(-15).map(entry => ({name: entry.name,
                  startTime: entry.startTime, responseEnd: entry.responseEnd, duration: entry.duration}))})"""
        )
        return {
            "source_panel": source,
            "target_panel": target,
            "sample_index": index,
            "error": f"{type(exc).__name__}: {exc}",
            "probe_wall_clock_switch_ms": round((failed_at - probe_started) * 1000, 3),
            "probe_overhead_ms": None,
            "browser_click_to_panel_shell_ms": None,
            "browser_click_to_meaningful_content_ms": None,
            "timeline_diagnostic": diagnostic,
            "unparsed_timeline": True,
        }
    deadline = time.monotonic() + 5.0
    timeline: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        candidate = page.evaluate(
            """() => {
              const state = window.__a06r4 || {};
              return state.switches?.length ? state.switches[state.switches.length - 1] : null;
            }"""
        )
        if candidate and candidate.get("target") == target:
            timeline = candidate
            break
        page.wait_for_timeout(25)
    probe_finished = time.perf_counter()
    timeline = timeline or page.evaluate(
        """() => ({unparsed: true, target: null, active: window.__a06r4?.active || null})"""
    )
    click_at = timeline.get("click_at")
    shell_at = timeline.get("panel_shell_at")
    meaningful_at = timeline.get("first_meaningful_content_at")
    browser_shell = round(shell_at - click_at, 3) if click_at is not None and shell_at is not None else None
    browser_meaningful = round(meaningful_at - click_at, 3) if click_at is not None and meaningful_at is not None else None
    probe_wall = round((probe_finished - probe_started) * 1000, 3)
    browser_reference = browser_meaningful if browser_meaningful is not None else browser_shell
    return {
        "source_panel": source,
        "target_panel": target,
        "sample_index": index,
        "playwright_call_start_end_ms": round((click_returned - click_started) * 1000, 3),
        "wait_for_selector_ms": round((wait_returned - click_returned) * 1000, 3),
        "probe_wall_clock_switch_ms": probe_wall,
        "probe_overhead_ms": round(max(0.0, probe_wall - (browser_reference or 0.0)), 3),
        "browser_click_to_panel_shell_ms": browser_shell,
        "browser_click_to_meaningful_content_ms": browser_meaningful,
        "pointerdown_timestamp": timeline.get("pointerdown_at"),
        "click_timestamp": click_at,
        "navigation_state_update_timestamp": timeline.get("navigation_state_update_at"),
        "react_commit_timestamp": timeline.get("commit_at"),
        "first_request_animation_frame_after_commit": timeline.get("first_raf_after_commit_at"),
        "target_panel_mount_timestamp": timeline.get("panel_shell_at"),
        "first_meaningful_content_timestamp": meaningful_at,
        "api_resources": timeline.get("resources", []),
        "unparsed_timeline": bool(timeline.get("unparsed")),
    }


def classify_sample(sample: dict[str, Any]) -> str:
    browser = sample.get("browser_click_to_panel_shell_ms")
    meaningful = sample.get("browser_click_to_meaningful_content_ms")
    api_max = max((float(item.get("duration", 0)) for item in sample.get("api_resources", [])), default=0.0)
    overhead = float(sample.get("probe_overhead_ms") or 0.0)
    if sample.get("unparsed_timeline"):
        return "UNCLASSIFIED"
    if meaningful is not None and api_max > 50 and meaningful >= api_max and meaningful - api_max <= 50:
        return "PRODUCT_API_OR_IO"
    if meaningful is not None and meaningful > 120:
        return "PRODUCT_UI_SCHEDULING"
    if browser is not None and browser <= 120 and overhead > 250:
        return "PLAYWRIGHT_CDP_PROBE_CONTAMINATION"
    if browser is not None and browser <= 120 and overhead > 100:
        return "WEBVIEW_HOST_CONTENTION"
    return "UNCLASSIFIED"


def run_once(executable: Path, fixture_root: Path, run_root: Path, webview_root: Path,
             app_port: int, debug_port: int, index: int) -> dict[str, Any]:
    prepare_run(fixture_root, run_root)
    env = os.environ.copy()
    env.update({
        "AGENT_WORKFLOW_APP_SERVER_PORT": str(app_port),
        "AGENT_WORKFLOW_RUN_ROOT": str(run_root),
        "AGENT_WORKFLOW_HEADLESS_SMOKE": "1",
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": f"--remote-debugging-port={debug_port}",
        "WEBVIEW2_USER_DATA_FOLDER": str(webview_root),
    })
    process = subprocess.Popen([str(executable)], cwd=str(executable.parents[4]), env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        wait_json(f"http://127.0.0.1:{app_port}/health", timeout=60.0)
        wait_json(f"http://127.0.0.1:{debug_port}/json/list", timeout=60.0)
        before = known_process_metrics(process.pid)
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{debug_port}")
            pages = []
            for _ in range(60):
                pages = [page for context in browser.contexts for page in context.pages
                         if page.url.startswith("http://tauri.localhost")]
                if pages:
                    break
                time.sleep(0.25)
            if len(pages) != 1:
                raise RuntimeError(f"expected one Tauri page, found {len(pages)}")
            page = pages[0]
            page.wait_for_selector('[data-control-id="navigation.conversations"]', timeout=20_000)
            install_switch_trace(page)
            page.locator('[data-control-id="navigation.conversations"]').click()
            page.locator(PANEL_SELECTORS["conversations"]).wait_for(state="visible", timeout=20_000)
            samples = []
            for source, target in PAIR_CYCLES:
                try:
                    page.locator(f'[data-control-id="navigation.{source}"]').click()
                    page.locator(PANEL_SELECTORS[source]).wait_for(state="visible", timeout=20_000)
                except Exception:
                    page.locator('[data-control-id="navigation.conversations"]').click()
                    page.locator(PANEL_SELECTORS["conversations"]).wait_for(state="visible", timeout=20_000)
                for cycle in range(5):
                    samples.append(switch_once(page, target, source, cycle))
                    samples.append(switch_once(page, source, target, cycle))
                    source_button = page.locator(f'[data-control-id="navigation.{source}"]')
                    if "active" not in (source_button.get_attribute("class") or ""):
                        page.locator('[data-control-id="navigation.conversations"]').click()
                        page.locator(PANEL_SELECTORS["conversations"]).wait_for(state="visible", timeout=20_000)
            browser.close()
        after = known_process_metrics(process.pid)
        for sample in samples:
            sample["classification"] = classify_sample(sample)
        elapsed = [float(s["probe_wall_clock_switch_ms"]) for s in samples
                   if s.get("probe_wall_clock_switch_ms") is not None]
        browser_values = [float(s["browser_click_to_meaningful_content_ms"])
                          for s in samples if s.get("browser_click_to_meaningful_content_ms") is not None]
        return {"run_index": index, "status": "PASS", "samples": samples,
                "probe_wall_clock_p95_ms": percentile(elapsed, linear=True),
                "browser_meaningful_p95_ms": percentile(browser_values, linear=True),
                "probe_wall_clock_max_ms": max(elapsed, default=0.0),
                "browser_meaningful_max_ms": max(browser_values, default=0.0),
                "before_process_metrics": before, "after_process_metrics": after,
                "target_count": len(pages), "cdp_session_count": 1}
    except Exception as exc:
        return {"run_index": index, "status": "FAIL", "error": f"{type(exc).__name__}: {exc}",
                "samples": [], "before_process_metrics": known_process_metrics(process.pid),
                "after_process_metrics": {}, "target_count": None, "cdp_session_count": None}
    finally:
        try:
            stop_known_process(process)
        except Exception:
            try:
                process.kill()
            except OSError:
                pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--fixture-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-root-parent", type=Path, required=True)
    parser.add_argument("--webview-root-parent", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--start-index", type=int, default=1)
    # The Release Tauri bundle intentionally uses the fixed local API base
    # 127.0.0.1:18766; runs remain isolated by process, WebView data and CDP port.
    parser.add_argument("--app-port", type=int, default=18766)
    parser.add_argument("--debug-port", type=int, default=9962)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.run_root_parent.mkdir(parents=True, exist_ok=True)
    args.webview_root_parent.mkdir(parents=True, exist_ok=True)
    results = []
    for index in range(args.start_index, args.start_index + args.runs):
        result = run_once(args.executable.resolve(), args.fixture_root.resolve(),
                          (args.run_root_parent / f"run-{index:02d}").resolve(),
                          (args.webview_root_parent / f"webview-{index:02d}").resolve(),
                          args.app_port,
                          args.debug_port + index - args.start_index, index)
        root_pid = ((result.get("before_process_metrics") or {}).get("root_pid"))
        result["cleanup_after_run"] = {
            "known_root_process_count": known_process_metrics(root_pid).get("process_count") if root_pid else None,
            "app_port_clear": wait_port_clear(args.app_port),
        }
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    samples = [sample for result in results for sample in result.get("samples", [])]
    browser_values = [float(s["browser_click_to_meaningful_content_ms"])
                      for s in samples if s.get("browser_click_to_meaningful_content_ms") is not None]
    probe_values = [float(s["probe_wall_clock_switch_ms"]) for s in samples
                    if s.get("probe_wall_clock_switch_ms") is not None]
    acceptance = {
        "run_count": len(results),
        "successful_runs": sum(result.get("status") == "PASS" for result in results),
        "sample_count": len(samples),
        "expected_sample_count": len(results) * len(PAIR_CYCLES) * 10,
        "browser_click_to_panel_shell_p95_ms": percentile(
            [float(s["browser_click_to_panel_shell_ms"]) for s in samples
             if s.get("browser_click_to_panel_shell_ms") is not None], linear=True),
        "browser_click_to_meaningful_content_p95_ms": percentile(browser_values, linear=True),
        "probe_wall_clock_switch_p95_ms": percentile(probe_values, linear=True),
        "probe_wall_clock_switch_max_ms": max(probe_values, default=0.0),
        "browser_panel_switch_over_250ms_count": sum(
            (s.get("browser_click_to_meaningful_content_ms") or 0) > 250 for s in samples),
        "unexplained_probe_wall_clock_over_250ms_count": sum(
            float(s.get("probe_wall_clock_switch_ms") or 0) > 250 and s.get("classification") == "UNCLASSIFIED"
            for s in samples),
        "unexplained_probe_wall_clock_over_500ms_count": sum(
            float(s.get("probe_wall_clock_switch_ms") or 0) > 500 and s.get("classification") == "UNCLASSIFIED"
            for s in samples),
        "file_list_load_timeout_count": sum("file" in result.get("error", "").lower() for result in results),
        "unparsed_timeline_count": sum(bool(s.get("unparsed_timeline")) for s in samples),
        "long_task_over_50ms_count": sum(int(s.get("long_task_over_50ms_count") or 0) for s in samples),
        "classifications": {name: sum(s.get("classification") == name for s in samples)
                            for name in ("PRODUCT_UI_SCHEDULING", "PRODUCT_API_OR_IO",
                                         "WEBVIEW_HOST_CONTENTION", "OS_PROCESS_DESCHEDULING",
                                         "PLAYWRIGHT_CDP_PROBE_CONTAMINATION", "UNCLASSIFIED")},
        "target_count_max": max((result.get("target_count") or 0 for result in results), default=0),
        "cdp_session_count_max": max((result.get("cdp_session_count") or 0 for result in results), default=0),
        "cleanup_root_process_count_max": max((result.get("cleanup_after_run", {}).get("known_root_process_count") or 0 for result in results), default=0),
        "cleanup_app_port_clear": all(result.get("cleanup_after_run", {}).get("app_port_clear") is True for result in results),
    }
    payload = {"schema_version": "1.0", "probe": "A06R4_PANEL_ATTRIBUTION", "status": "PASS" if (
        acceptance["successful_runs"] == acceptance["run_count"]
        and acceptance["sample_count"] == acceptance["expected_sample_count"]
        and acceptance["browser_click_to_panel_shell_p95_ms"] <= 100
        and acceptance["browser_click_to_meaningful_content_p95_ms"] <= 120
        and acceptance["browser_panel_switch_over_250ms_count"] == 0
        and acceptance["unexplained_probe_wall_clock_over_250ms_count"] == 0
        and acceptance["unexplained_probe_wall_clock_over_500ms_count"] == 0
        and acceptance["file_list_load_timeout_count"] == 0
        and acceptance["unparsed_timeline_count"] == 0
        and acceptance["long_task_over_50ms_count"] == 0
        and acceptance["cleanup_root_process_count_max"] == 0
        and acceptance["cleanup_app_port_clear"]
    ) else "FAIL", "acceptance": acceptance, "runs": results}
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
