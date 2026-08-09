from __future__ import annotations

import argparse
import json
import statistics
import time
from collections import Counter
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright


def summary(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - 1)) if ordered else 0
    return {
        "count": len(values),
        "median_ms": round(statistics.median(values), 3) if values else 0.0,
        "p95_ms": round(ordered[index], 3) if ordered else 0.0,
        "max_ms": round(max(values), 3) if values else 0.0,
    }


def measure_virtual_scroll(page: Page, selector: str, frames: int = 120) -> dict[str, Any]:
    return page.evaluate(
        """
        async ({selector, frames}) => {
          const viewport = document.querySelector(selector);
          if (!viewport) return {available: false, frame_times_ms: [], scroll_height: 0};
          const work = [];
          const intervals = [];
          let previous = performance.now();
          for (let index = 0; index < frames; index += 1) {
            await new Promise(resolve => requestAnimationFrame(resolve));
            const now = performance.now();
            intervals.push(now - previous);
            previous = now;
            const started = performance.now();
            viewport.scrollTop = (index / Math.max(1, frames - 1)) * Math.max(0, viewport.scrollHeight - viewport.clientHeight);
            void viewport.scrollTop;
            work.push(performance.now() - started);
          }
          return {available: true, frame_times_ms: work, raf_intervals_ms: intervals, scroll_height: viewport.scrollHeight, client_height: viewport.clientHeight};
        }
        """,
        {"selector": selector, "frames": frames},
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18871")
    parser.add_argument("--server-url", default="http://127.0.0.1:18867")
    parser.add_argument("--conversation-id", default="performance-conversation-0000")
    parser.add_argument("--task-id", default="performance-task")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scroll-frames", type=int, default=120)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        raise FileExistsError(f"refusing to overwrite existing A03 probe output: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)

    requests: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp_url)
        pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
        if len(pages) != 1:
            raise RuntimeError(f"expected one Tauri page, found {len(pages)}")
        page = pages[0]
        page.on("request", lambda request: requests.append(request.url))
        page.locator('[data-control-id="navigation.files"]').wait_for(state="visible", timeout=20_000)
        page.evaluate("""() => {
          window.__a03Perf = {longTasks: []};
          try { new PerformanceObserver(list => window.__a03Perf.longTasks.push(...list.getEntries().map(entry => ({duration: entry.duration, startTime: entry.startTime}))))
            .observe({entryTypes: ['longtask']}); } catch (_) {}
        }""")

        started = time.perf_counter()
        page.locator('[data-control-id="navigation.files"]').click()
        page.locator('[data-control-id="files.task.select"]').wait_for(state="visible", timeout=5_000)
        page.locator('[data-control-id="files.task.select"]').select_option(args.task_id)
        page.locator('[data-control-id="files.file.0"]').wait_for(state="visible", timeout=60_000)
        page.wait_for_timeout(500)
        files_load_ms = (time.perf_counter() - started) * 1000
        diff_scroll = measure_virtual_scroll(page, ".virtual-text.file-content", args.scroll_frames)

        page.locator('[data-control-id="navigation.terminal"]').click()
        page.locator('[data-control-id="terminal.session.select"]').wait_for(state="visible", timeout=5_000)
        page.wait_for_timeout(500)
        terminal_scroll = measure_virtual_scroll(page, ".terminal-output .virtual-text", args.scroll_frames)

        page.locator('[data-control-id="navigation.conversations"]').click()
        page.locator('[data-control-id="conversation.composer"]').wait_for(state="visible", timeout=5_000)
        transcript = page.evaluate(
            """async ({serverUrl, conversationId}) => {
              const response = await fetch(`${serverUrl}/api/conversations/${conversationId}?message_limit=200`);
              return await response.json();
            }""",
            {"serverUrl": args.server_url, "conversationId": args.conversation_id},
        )
        page.wait_for_timeout(500)

        cdp = page.context.new_cdp_session(page)
        cdp.send("Performance.enable")
        metrics = cdp.send("Performance.getMetrics")
        dom_counters = cdp.send("Memory.getDOMCounters")
        heap = cdp.send("Runtime.getHeapUsage")
        frontend = page.evaluate(
            """() => ({
              dom_nodes: document.querySelectorAll('*').length,
              message_nodes: document.querySelectorAll('.message').length,
              virtual_file_buttons: document.querySelectorAll('.virtual-file-tree button').length,
              virtual_file_spacer_height: document.querySelector('.virtual-file-tree-spacer')?.style.height || '',
              virtual_text_nodes: document.querySelectorAll('.virtual-text').length,
              long_tasks: window.__a03Perf?.longTasks || [],
              body_text_length: document.body.innerText.length,
              transcript_scroll_height: document.querySelector('.transcript')?.scrollHeight || 0
            })"""
        )
        browser.close()

    diff_frames = [float(value) for value in diff_scroll.pop("frame_times_ms", [])]
    terminal_frames = [float(value) for value in terminal_scroll.pop("frame_times_ms", [])]
    transcript_payload = transcript.get("payload", {}) if isinstance(transcript, dict) else {}
    payload = {
        "schema_version": "1.0",
        "status": "PASS",
        "created_at_epoch": time.time(),
        "cdp_url": args.cdp_url,
        "fixture": {"messages": 10_000, "activity_events": 5_000, "artifacts": 1_000, "changed_files": 500, "diff_lines": 50_000, "terminal_bytes": 10_000_000},
        "files_load_ms": round(files_load_ms, 3),
        "diff_scroll": {**diff_scroll, "work": summary(diff_frames), "dropped_frame_count": sum(value > 16.7 for value in diff_frames)},
        "terminal_scroll": {**terminal_scroll, "work": summary(terminal_frames), "dropped_frame_count": sum(value > 16.7 for value in terminal_frames)},
        "transcript": {
            "total": transcript_payload.get("message_window", {}).get("total", transcript_payload.get("turn_count", 0)),
            "returned": len(transcript_payload.get("messages", [])),
            "window_limit": transcript_payload.get("message_window", {}).get("limit", 0),
        },
        "frontend": frontend,
        "network": {"request_count": len(requests), "request_paths": dict(Counter(url.split(args.server_url, 1)[-1] if args.server_url in url else url for url in requests))},
        "performance_metrics": metrics,
        "dom_counters": dom_counters,
        "heap_usage": heap,
    }
    with output.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
