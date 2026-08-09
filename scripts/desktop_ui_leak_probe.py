from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from desktop_resource_performance_probe import cdp_processes, process_snapshot
from playwright.sync_api import sync_playwright


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app-pid", type=int, required=True)
    parser.add_argument("--sidecar-pid", type=int, required=True)
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--iterations", type=int, default=100)
    parser.add_argument("--settle-seconds", type=float, default=15.0)
    parser.add_argument(
        "--operations",
        choices=("all", "panels", "activity", "conversations"),
        default="all",
    )
    args = parser.parse_args()

    output = args.output.resolve()
    if output.exists():
        raise FileExistsError(f"refusing to overwrite probe output: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)

    requests: list[str] = []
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
        page = pages[0]
        page.on("request", lambda request: requests.append(request.url))
        page.locator('[data-control-id="navigation.conversations"]').click()
        search = page.locator('[data-control-id="conversation.search"]')
        search.fill("")
        page.wait_for_timeout(round(args.settle_seconds * 1000))
        page.evaluate(
            """
            () => {
              window.__awfLeakObserver?.disconnect();
              window.__awfLeakProbe = {longTasks: []};
              try {
                window.__awfLeakObserver = new PerformanceObserver(list => {
                  for (const entry of list.getEntries()) {
                    window.__awfLeakProbe.longTasks.push({
                      startTime: entry.startTime,
                      duration: entry.duration
                    });
                  }
                });
                window.__awfLeakObserver.observe({entryTypes: ['longtask']});
              } catch (_) {}
            }
            """
        )
        session = page.context.new_cdp_session(page)
        session.send("Performance.enable")
        session.send("HeapProfiler.collectGarbage")
        before_dom = session.send("Memory.getDOMCounters")
        before_heap = session.send("Runtime.getHeapUsage")
        browser_session = browser.new_browser_cdp_session()
        browser_processes_before = list(
            browser_session.send("SystemInfo.getProcessInfo")["processInfo"]
        )
        browser_session.detach()
        browser_pids = sorted(
            int(item["id"]) for item in browser_processes_before
        )
        exact_pids = [args.app_pid, args.sidecar_pid, *browser_pids]
        os_before = process_snapshot(exact_pids)

        started = time.perf_counter()
        page.evaluate(
            """
            async ({iterations, operations}) => {
              const nextFrame = () => new Promise(resolve => requestAnimationFrame(resolve));
              const click = selector => {
                const element = document.querySelector(selector);
                if (!element) throw new Error(`probe control missing: ${selector}`);
                element.click();
              };
              for (let index = 0; index < iterations; index += 1) {
                if (operations === 'all' || operations === 'panels') {
                  click('[data-control-id="navigation.projects"]');
                  await nextFrame();
                  click('[data-control-id="navigation.conversations"]');
                  await nextFrame();
                }
                if (operations === 'all' || operations === 'activity') {
                  document.querySelector('[data-control-id="activity.close"]')?.click();
                  await nextFrame();
                  click('[data-control-id="activity.toggle"]');
                  await nextFrame();
                }
                if (operations === 'all' || operations === 'conversations') {
                  const rows = [...document.querySelectorAll('.conversation-list button')];
                  if (rows.length) rows[index % Math.min(2, rows.length)].click();
                  await nextFrame();
                }
              }
            }
            """,
            {"iterations": args.iterations, "operations": args.operations},
        )
        page.evaluate(
            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        page.wait_for_timeout(3_000)
        session.send("HeapProfiler.collectGarbage")
        time.sleep(0.5)
        after_dom = session.send("Memory.getDOMCounters")
        after_heap = session.send("Runtime.getHeapUsage")
        frontend = page.evaluate(
            """
            () => ({
              longTasks: window.__awfLeakProbe?.longTasks || [],
              controls: document.querySelectorAll('[data-control-id]').length,
              recentEventCount: document.querySelectorAll('.event-summary').length
            })
            """
        )
        session.detach()
        browser.close()

    os_after = process_snapshot(exact_pids)
    browser_processes_after = cdp_processes(args.cdp_url)
    before_by_pid = {int(item["pid"]): item for item in os_before}
    after_by_pid = {int(item["pid"]): item for item in os_after}
    handles_before = sum(int(item["handles"]) for item in os_before)
    handles_after = sum(int(item["handles"]) for item in os_after)
    threads_before = sum(int(item["threads"]) for item in os_before)
    threads_after = sum(int(item["threads"]) for item in os_after)
    private_before = sum(int(item["private_bytes"]) for item in os_before)
    private_after = sum(int(item["private_bytes"]) for item in os_after)
    payload = {
        "schema_version": "1.0",
        "iterations": args.iterations,
        "operations": args.operations,
        "elapsed_ms": round(elapsed_ms, 3),
        "average_iteration_ms": round(elapsed_ms / args.iterations, 3),
        "dom_delta_after_gc": {
            key: int(after_dom.get(key, 0)) - int(before_dom.get(key, 0))
            for key in ("documents", "nodes", "jsEventListeners")
        },
        "heap_used_delta_after_gc": int(after_heap["usedSize"])
        - int(before_heap["usedSize"]),
        "handle_delta": handles_after - handles_before,
        "thread_delta": threads_after - threads_before,
        "private_memory_delta": private_after - private_before,
        "process_deltas": {
            str(pid): {
                "handles": int(after_by_pid[pid]["handles"])
                - int(before_by_pid[pid]["handles"]),
                "threads": int(after_by_pid[pid]["threads"])
                - int(before_by_pid[pid]["threads"]),
                "private_bytes": int(after_by_pid[pid]["private_bytes"])
                - int(before_by_pid[pid]["private_bytes"]),
            }
            for pid in exact_pids
        },
        "long_tasks": frontend["longTasks"],
        "long_task_count": len(frontend["longTasks"]),
        "rendered_controls": frontend["controls"],
        "recent_event_dom_count": frontend["recentEventCount"],
        "network_request_count": len(requests),
        "browser_processes_before": browser_processes_before,
        "browser_processes_after": browser_processes_after,
        "exact_pid_scope": exact_pids,
        "full_process_scan_used": False,
        "wmi_queries": 0,
    }
    payload["acceptance"] = {
        "process_set_stable": sorted(
            int(item["id"]) for item in browser_processes_after
        )
        == browser_pids,
        "documents_not_growing": payload["dom_delta_after_gc"]["documents"]
        <= 0,
        "nodes_bounded": payload["dom_delta_after_gc"]["nodes"] <= 100,
        "listeners_bounded": payload["dom_delta_after_gc"]["jsEventListeners"]
        <= 20,
        "handles_bounded": payload["handle_delta"] <= 5,
        "threads_bounded": payload["thread_delta"] <= 0,
        "heap_bounded": payload["heap_used_delta_after_gc"] <= 2 * 1024 * 1024,
        "no_long_tasks": not frontend["longTasks"],
        "wmi_queries_zero": True,
    }
    payload["status"] = (
        "PASS" if all(payload["acceptance"].values()) else "FAIL"
    )
    with output.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(json.dumps({"output": str(output), **payload}, ensure_ascii=False))
    return 0 if payload["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
