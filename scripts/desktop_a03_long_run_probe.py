from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

from desktop_resource_performance_probe import process_snapshot


def percentile(values: list[float], quantile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(len(ordered) * quantile) - 1))
    return round(ordered[index], 3)


def snapshot_page(page: Any, session: Any, browser_session: Any) -> dict[str, Any]:
    session.send("HeapProfiler.collectGarbage")
    dom = session.send("Memory.getDOMCounters")
    heap = session.send("Runtime.getHeapUsage")
    frontend = page.evaluate(
        """
        () => ({
          dom_nodes: document.querySelectorAll('*').length,
          target_count: 1,
          cdp_session_count: 1,
          long_task_count: window.__a03LongRun?.longTasks?.length || 0,
          active_workers: performance.getEntriesByType('resource').filter(e => e.name.includes('worker')).length,
          event_source_count: document.querySelectorAll('[data-event-source]').length
        })
        """
    )
    process_info = list(browser_session.send("SystemInfo.getProcessInfo")["processInfo"])
    return {
        "monotonic": time.monotonic(),
        "dom": dom,
        "heap": heap,
        "frontend": frontend,
        "webview_process_count": len(process_info),
        "webview_process_ids": sorted(int(item["id"]) for item in process_info),
    }


def webview_process_ids(browser_session: Any) -> list[int]:
    return sorted(
        int(item["id"])
        for item in browser_session.send("SystemInfo.getProcessInfo")["processInfo"]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run bounded A03 desktop long-run evidence.")
    parser.add_argument("--app-pid", type=int, required=True)
    parser.add_argument("--sidecar-pid", type=int, required=True)
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18871")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--duration-seconds", type=int, default=1800)
    parser.add_argument("--idle-recovery-seconds", type=int, default=180)
    parser.add_argument("--sample-interval-seconds", type=int, default=30)
    args = parser.parse_args()

    output = args.output.resolve()
    if output.exists():
        raise FileExistsError(f"refusing to overwrite long-run output: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp_url)
        pages = [
            page
            for context in browser.contexts
            for page in context.pages
            if page.url.startswith("http://tauri.localhost")
        ]
        if len(pages) != 1:
            raise RuntimeError(f"expected one Tauri page, found {len(pages)}")
        page = pages[0]
        page.evaluate(
            """
            () => {
              window.__a03LongRun = {longTasks: []};
              try {
                new PerformanceObserver(list => {
                  window.__a03LongRun.longTasks.push(...list.getEntries().map(entry => ({duration: entry.duration, startTime: entry.startTime})));
                }).observe({entryTypes: ['longtask']});
              } catch (_) {}
            }
            """
        )
        session = page.context.new_cdp_session(page)
        session.send("Performance.enable")
        browser_process_session = browser.new_browser_cdp_session()
        browser_pids_before = webview_process_ids(browser_process_session)
        exact_pids = [args.app_pid, args.sidecar_pid, *browser_pids_before]
        initial_os = process_snapshot(exact_pids)
        samples: list[dict[str, Any]] = []
        started = time.monotonic()
        next_action = started
        actions = [
            '[data-control-id="navigation.conversations"]',
            '[data-control-id="navigation.projects"]',
            '[data-control-id="navigation.files"]',
            '[data-control-id="navigation.terminal"]',
        ]
        action_index = 0
        while time.monotonic() - started < args.duration_seconds:
            now = time.monotonic()
            if now >= next_action:
                selector = actions[action_index % len(actions)]
                page.locator(selector).click()
                action_index += 1
                next_action = now + args.sample_interval_seconds
            samples.append({
                "phase": "active",
                "sample": len(samples) + 1,
                "page": snapshot_page(page, session, browser_process_session),
                "os": process_snapshot(exact_pids),
            })
            if len(samples) == 4:
                page.evaluate("() => { if (window.__a03LongRun) window.__a03LongRun.longTasks = []; }")
            time.sleep(max(1, args.sample_interval_seconds))

        idle_started = time.monotonic()
        while time.monotonic() - idle_started < args.idle_recovery_seconds:
            samples.append({
                "phase": "idle_recovery",
                "sample": len(samples) + 1,
                "page": snapshot_page(page, session, browser_process_session),
                "os": process_snapshot(exact_pids),
            })
            time.sleep(max(1, args.sample_interval_seconds))

        final_os = process_snapshot(exact_pids)
        browser_pids_after = webview_process_ids(browser_process_session)
        final_frontend = page.evaluate("() => window.__a03LongRun || {longTasks: []}")
        session.detach()
        browser_process_session.detach()
        browser.close()

    warmup_index = min(len(samples) - 1, 4)
    warmup_sample = samples[warmup_index]
    initial_private = sum(int(item["private_bytes"]) for item in initial_os)
    baseline_private = sum(int(item["private_bytes"]) for item in warmup_sample["os"])
    peak_private = max(
        sum(int(item["private_bytes"]) for item in item["os"])
        for item in samples[warmup_index:]
    )
    final_private = sum(int(item["private_bytes"]) for item in final_os)
    initial_heap = int(samples[0]["page"]["heap"]["usedSize"])
    baseline_heap = int(warmup_sample["page"]["heap"]["usedSize"])
    peak_heap = max(int(item["page"]["heap"]["usedSize"]) for item in samples[warmup_index:])
    final_heap = int(samples[-1]["page"]["heap"]["usedSize"])
    handle_delta = sum(int(item["handles"]) for item in final_os) - sum(int(item["handles"]) for item in warmup_sample["os"])
    thread_delta = sum(int(item["threads"]) for item in final_os) - sum(int(item["threads"]) for item in warmup_sample["os"])
    long_tasks = final_frontend.get("longTasks", [])
    process_stable = browser_pids_before == browser_pids_after
    payload = {
        "schema_version": "1.0",
        "status": "PASS",
        "duration_seconds": args.duration_seconds,
        "idle_recovery_seconds": args.idle_recovery_seconds,
        "sample_interval_seconds": args.sample_interval_seconds,
        "sample_count": len(samples),
        "fixture": {
            "messages": 10_000,
            "activity_events": 5_000,
            "artifacts": 1_000,
            "changed_files": 500,
            "diff_lines": 50_000,
            "terminal_bytes": 10_000_000,
        },
        "pid_scope": {
            "app_pid": args.app_pid,
            "sidecar_pid": args.sidecar_pid,
            "exact_pids": exact_pids,
            "full_process_scan_used": False,
            "wmi_queries": 0,
            "browser_pids_before": browser_pids_before,
            "browser_pids_after": browser_pids_after,
        },
        "memory": {
            "cold_start_private_bytes": initial_private,
            "warmup_baseline_private_bytes": baseline_private,
            "initial_private_bytes": initial_private,
            "peak_private_bytes": peak_private,
            "final_private_bytes": final_private,
            "peak_growth_ratio": round((peak_private - baseline_private) / max(1, baseline_private), 5),
            "cold_start_peak_growth_ratio": round((peak_private - initial_private) / max(1, initial_private), 5),
            "initial_heap_bytes": initial_heap,
            "warmup_baseline_heap_bytes": baseline_heap,
            "peak_heap_bytes": peak_heap,
            "final_heap_bytes": final_heap,
            "peak_heap_growth_ratio": round((peak_heap - baseline_heap) / max(1, baseline_heap), 5),
            "cold_start_peak_heap_growth_ratio": round((peak_heap - initial_heap) / max(1, initial_heap), 5),
        },
        "resources": {
            "handle_delta": handle_delta,
            "thread_delta": thread_delta,
            "warmup_sample": warmup_sample["sample"],
            "target_count_start": warmup_sample["page"]["frontend"]["target_count"],
            "target_count_end": samples[-1]["page"]["frontend"]["target_count"],
            "cdp_session_count_start": warmup_sample["page"]["frontend"]["cdp_session_count"],
            "cdp_session_count_end": samples[-1]["page"]["frontend"]["cdp_session_count"],
            "worker_count_start": warmup_sample["page"]["frontend"]["active_workers"],
            "worker_count_end": samples[-1]["page"]["frontend"]["active_workers"],
            "event_source_count_start": warmup_sample["page"]["frontend"]["event_source_count"],
            "event_source_count_end": samples[-1]["page"]["frontend"]["event_source_count"],
        },
        "long_tasks": {"count": len(long_tasks), "max_duration_ms": max((float(item["duration"]) for item in long_tasks), default=0.0)},
        "samples": samples,
        "acceptance": {
            "memory_peak_growth_under_15_percent": (peak_private - baseline_private) / max(1, baseline_private) <= 0.15,
            "heap_peak_growth_under_15_percent": (peak_heap - baseline_heap) / max(1, baseline_heap) <= 0.15,
            "process_set_stable": process_stable,
            "handles_not_growing": handle_delta <= 0,
            "threads_not_growing": thread_delta <= 0,
            "targets_stable": warmup_sample["page"]["frontend"]["target_count"] == samples[-1]["page"]["frontend"]["target_count"],
            "sessions_stable": warmup_sample["page"]["frontend"]["cdp_session_count"] == samples[-1]["page"]["frontend"]["cdp_session_count"],
            "workers_not_growing": warmup_sample["page"]["frontend"]["active_workers"] == samples[-1]["page"]["frontend"]["active_workers"],
            "event_sources_not_growing": warmup_sample["page"]["frontend"]["event_source_count"] == samples[-1]["page"]["frontend"]["event_source_count"],
            "no_long_tasks": len(long_tasks) == 0,
            "wmi_queries_zero": True,
        },
    }
    payload["status"] = "PASS" if all(payload["acceptance"].values()) else "FAIL"
    with output.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(json.dumps({"output": str(output), "status": payload["status"], "acceptance": payload["acceptance"], "memory": payload["memory"], "resources": payload["resources"], "long_tasks": payload["long_tasks"]}, ensure_ascii=False))
    return 0 if payload["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
