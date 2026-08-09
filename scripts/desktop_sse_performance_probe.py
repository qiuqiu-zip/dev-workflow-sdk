from __future__ import annotations

import argparse
import json
import re
import statistics
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from playwright.sync_api import sync_playwright


def percentile(values: list[float], quantile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(len(ordered) * quantile) - 1))
    return round(ordered[index], 3)


def summary(values: list[float]) -> dict[str, float | int]:
    return {
        "count": len(values),
        "min_ms": round(min(values), 3) if values else 0.0,
        "median_ms": round(statistics.median(values), 3) if values else 0.0,
        "p95_ms": percentile(values, 0.95),
        "max_ms": round(max(values), 3) if values else 0.0,
    }


def metric_map(payload: dict[str, Any]) -> dict[str, float]:
    return {
        str(item["name"]): float(item["value"])
        for item in payload.get("metrics", [])
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--task-id", default="performance-task")
    parser.add_argument("--conversation-id", default="performance-conversation-0000")
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--duration-seconds", type=float, default=60.0)
    parser.add_argument("--events-per-second", type=int, default=100)
    parser.add_argument("--batch-size", type=int, default=10)
    args = parser.parse_args()

    root = args.root.resolve()
    output = args.output.resolve()
    event_path = root / args.task_id / "events" / "events.jsonl"
    if output.exists():
        raise FileExistsError(f"refusing to overwrite probe output: {output}")
    if not event_path.is_file():
        raise FileNotFoundError(event_path)
    if args.events_per_second <= 0 or args.batch_size <= 0:
        raise ValueError("event rate and batch size must be positive")
    output.parent.mkdir(parents=True, exist_ok=True)

    run_token = uuid4().hex[:12]
    target_count = round(args.duration_seconds * args.events_per_second)
    interval = args.batch_size / args.events_per_second
    produced_at: dict[int, float] = {}
    writer_error: list[str] = []
    writer_done = threading.Event()

    def write_events() -> None:
        started = time.perf_counter()
        written = 0
        try:
            with event_path.open("a", encoding="utf-8", newline="\n") as handle:
                while written < target_count:
                    batch_started = time.perf_counter()
                    batch_end = min(target_count, written + args.batch_size)
                    created_at = datetime.now(timezone.utc).isoformat()
                    for index in range(written + 1, batch_end + 1):
                        produced_at[index] = time.perf_counter()
                        event = {
                            "event_id": f"sse-stress-{run_token}-{index:06d}",
                            "task_id": args.task_id,
                            "stage_id": "performance_stress",
                            "stage_run_id": f"sse-stress-{run_token}",
                            "event_type": "performance_progress",
                            "message": f"SSE stress {run_token} event {index}",
                            "lifecycle_event_type": "",
                            "lifecycle_version": "1",
                            "domain_stage": "",
                            "lifecycle_source": "desktop_sse_performance_probe",
                            "created_at": created_at,
                            "metadata": {
                                "conversation_id": args.conversation_id,
                                "stress_index": index,
                            },
                        }
                        handle.write(json.dumps(event, sort_keys=True) + "\n")
                    handle.flush()
                    written = batch_end
                    next_deadline = started + (written / args.events_per_second)
                    time.sleep(max(0.0, next_deadline - time.perf_counter()))
                    if time.perf_counter() - batch_started > max(1.0, interval * 5):
                        raise RuntimeError("event writer missed its bounded batch deadline")
        except Exception as exc:
            writer_error.append(f"{type(exc).__name__}: {exc}")
        finally:
            writer_done.set()

    observed_indices: set[int] = set()
    visible_latencies: list[float] = []
    requests: list[str] = []
    pattern = re.compile(rf"SSE stress {re.escape(run_token)} event (\d+)")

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
        search.wait_for(state="visible", timeout=20_000)
        search.fill(args.conversation_id)
        target_selector = (
            f'[data-control-id="conversation.{args.conversation_id}.select"]'
        )
        page.locator(target_selector).wait_for(state="visible", timeout=20_000)
        page.locator(target_selector).click()
        page.locator(".stream-status.connected").wait_for(
            state="visible", timeout=20_000
        )
        page.wait_for_timeout(1_000)
        page.evaluate(
            """
            () => {
              window.__awfSsePerf = {longTasks: [], mutations: 0};
              try {
                new PerformanceObserver(list => {
                  for (const entry of list.getEntries()) {
                    window.__awfSsePerf.longTasks.push({
                      startTime: entry.startTime,
                      duration: entry.duration
                    });
                  }
                }).observe({entryTypes: ['longtask']});
              } catch (_) {}
              new MutationObserver(records => {
                window.__awfSsePerf.mutations += records.length;
              }).observe(document.body, {subtree: true, childList: true, attributes: true});
            }
            """
        )
        session = page.context.new_cdp_session(page)
        session.send("Performance.enable")
        before_metrics = metric_map(session.send("Performance.getMetrics"))
        before_dom = session.send("Memory.getDOMCounters")
        before_heap = session.send("Runtime.getHeapUsage")

        writer = threading.Thread(target=write_events, name="awf-sse-writer")
        writer.start()
        started = time.perf_counter()
        deadline = started + args.duration_seconds + 20.0
        final_visible_at = 0.0
        while time.perf_counter() < deadline:
            if writer_error:
                raise RuntimeError(writer_error[0])
            # The empty activity panel intentionally renders a placeholder instead of
            # `.event-list`; read the panel so the first event can be observed without
            # making the probe depend on the first event already being rendered.
            activity_text = page.locator(".activity-panel").inner_text(timeout=2_000)
            for match in pattern.finditer(activity_text):
                index = int(match.group(1))
                if index in observed_indices or index not in produced_at:
                    continue
                observed_indices.add(index)
                visible_latencies.append(
                    (time.perf_counter() - produced_at[index]) * 1000
                )
                if index == target_count:
                    final_visible_at = time.perf_counter()
            if writer_done.is_set() and final_visible_at:
                break
            time.sleep(0.01)
        writer.join(timeout=5)
        if writer.is_alive():
            raise TimeoutError("event writer did not stop")
        if writer_error:
            raise RuntimeError(writer_error[0])
        if not final_visible_at:
            raise TimeoutError(
                f"final SSE event was not visible; observed max={max(observed_indices, default=0)}"
            )

        time.sleep(1)
        after_metrics = metric_map(session.send("Performance.getMetrics"))
        peak_dom = session.send("Memory.getDOMCounters")
        peak_heap = session.send("Runtime.getHeapUsage")
        session.send("HeapProfiler.collectGarbage")
        time.sleep(0.5)
        retained_dom = session.send("Memory.getDOMCounters")
        retained_heap = session.send("Runtime.getHeapUsage")
        frontend = page.evaluate(
            """
            () => ({
              longTasks: window.__awfSsePerf?.longTasks || [],
              mutations: window.__awfSsePerf?.mutations || 0,
              recentEventCount: document.querySelectorAll('.event-summary').length,
              streamConnected: Boolean(document.querySelector('.stream-status.connected'))
            })
            """
        )
        session.detach()
        browser.close()

    index_path = root / ".desktop-event-index.json"
    index_payload = json.loads(index_path.read_text(encoding="utf-8"))
    indexed = index_payload.get("event_seq_by_id", {})
    indexed_count = sum(
        1 for event_id in indexed if event_id.startswith(f"sse-stress-{run_token}-")
    )
    sse_requests = [
        url for url in requests if "/api/events/stream" in url
    ]
    final_visibility_ms = (final_visible_at - produced_at[target_count]) * 1000
    payload = {
        "schema_version": "1.0",
        "run_token": run_token,
        "duration_seconds": args.duration_seconds,
        "events_per_second": args.events_per_second,
        "target_event_count": target_count,
        "indexed_event_count": indexed_count,
        "observed_visible_samples": len(visible_latencies),
        "visible_latency": summary(visible_latencies),
        "final_event_visible_ms": round(final_visibility_ms, 3),
        "long_tasks": frontend["longTasks"],
        "long_task_count": len(frontend["longTasks"]),
        "mutations": frontend["mutations"],
        "recent_event_dom_count": frontend["recentEventCount"],
        "stream_connected_after": frontend["streamConnected"],
        "sse_request_count_during_probe": len(sse_requests),
        "dom_delta": {
            key: int(retained_dom.get(key, 0)) - int(before_dom.get(key, 0))
            for key in ("documents", "nodes", "jsEventListeners")
        },
        "peak_dom_delta": {
            key: int(peak_dom.get(key, 0)) - int(before_dom.get(key, 0))
            for key in ("documents", "nodes", "jsEventListeners")
        },
        "heap_used_delta": int(retained_heap["usedSize"])
        - int(before_heap["usedSize"]),
        "peak_heap_used_delta": int(peak_heap["usedSize"])
        - int(before_heap["usedSize"]),
        "task_duration_delta": round(
            after_metrics.get("TaskDuration", 0.0)
            - before_metrics.get("TaskDuration", 0.0),
            6,
        ),
        "script_duration_delta": round(
            after_metrics.get("ScriptDuration", 0.0)
            - before_metrics.get("ScriptDuration", 0.0),
            6,
        ),
        "acceptance": {
            "all_events_indexed": indexed_count == target_count,
            "final_event_visible": final_visibility_ms <= 100.0,
            "visible_latency_p95_under_100_ms": percentile(
                visible_latencies, 0.95
            )
            <= 100.0,
            "no_long_tasks": not frontend["longTasks"],
            "recent_event_dom_bounded": int(frontend["recentEventCount"]) <= 6,
            "stream_still_connected": bool(frontend["streamConnected"]),
        },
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
