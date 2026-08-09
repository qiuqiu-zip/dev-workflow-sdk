from __future__ import annotations

import argparse
import json
import statistics
import time
from collections import Counter
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright


def percentile(values: list[float], quantile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(len(ordered) * quantile) - 1))
    return round(ordered[index], 3)


def summary(values: list[float]) -> dict[str, float]:
    return {
        "count": len(values),
        "min_ms": round(min(values), 3) if values else 0.0,
        "median_ms": round(statistics.median(values), 3) if values else 0.0,
        "p95_ms": percentile(values, 0.95),
        "max_ms": round(max(values), 3) if values else 0.0,
    }


def next_paint(page: Page) -> None:
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )


def measure_input(page: Page, iterations: int) -> list[float]:
    composer = page.locator('[data-control-id="conversation.composer"]')
    page.evaluate(
        """
        () => {
          window.__awfInputProbeCleanup?.();
          const composer = document.querySelector('[data-control-id="conversation.composer"]');
          window.__awfInputLatencies = [];
          const onInput = () => {
            const started = performance.now();
            requestAnimationFrame(() => requestAnimationFrame(() => {
              window.__awfInputLatencies.push(performance.now() - started);
            }));
          };
          composer.addEventListener('input', onInput, {capture: true});
          window.__awfInputProbeCleanup = () => composer.removeEventListener('input', onInput, {capture: true});
        }
        """
    )
    values: list[float] = []
    for index in range(iterations):
        sample_index = page.evaluate("() => window.__awfInputLatencies.length")
        composer.fill(f"performance-probe-{index}")
        page.wait_for_function(
            "(index) => window.__awfInputLatencies.length > index",
            arg=sample_index,
            timeout=5_000,
        )
        values.append(
            float(
                page.evaluate(
                    "(index) => window.__awfInputLatencies[index]", sample_index
                )
            )
        )
        clear_index = page.evaluate("() => window.__awfInputLatencies.length")
        composer.fill("")
        page.wait_for_function(
            "(index) => window.__awfInputLatencies.length > index",
            arg=clear_index,
            timeout=5_000,
        )
    page.evaluate("() => window.__awfInputProbeCleanup?.()")
    return values


def measure_panel_switch(page: Page, iterations: int) -> list[float]:
    values: list[float] = []
    for _ in range(iterations):
        started = time.perf_counter()
        page.locator('[data-control-id="navigation.projects"]').click()
        page.locator('[data-control-id="projects.create.name"]').wait_for(
            state="visible", timeout=5_000
        )
        next_paint(page)
        values.append((time.perf_counter() - started) * 1000)

        started = time.perf_counter()
        page.locator('[data-control-id="navigation.conversations"]').click()
        page.locator('[data-control-id="conversation.composer"]').wait_for(
            state="visible", timeout=5_000
        )
        next_paint(page)
        values.append((time.perf_counter() - started) * 1000)
    return values


def measure_scroll(page: Page, frame_count: int) -> dict[str, Any]:
    return page.evaluate(
        """
        async ({frameCount}) => {
          const viewport = document.querySelector('.transcript');
          if (!viewport) return {available: false, frame_times_ms: []};
          const intervals = [];
          const workSamples = [];
          let previous = performance.now();
          for (let index = 0; index < frameCount; index += 1) {
            await new Promise(resolve => requestAnimationFrame(resolve));
            const now = performance.now();
            intervals.push(now - previous);
            previous = now;
            const workStarted = performance.now();
            const progress = index / Math.max(1, frameCount - 1);
            viewport.scrollTop = progress * Math.max(0, viewport.scrollHeight - viewport.clientHeight);
            void viewport.scrollTop;
            workSamples.push(performance.now() - workStarted);
          }
          return {
            available: true,
            frame_times_ms: workSamples,
            raf_intervals_ms: intervals,
            scroll_height: viewport.scrollHeight,
            client_height: viewport.clientHeight
          };
        }
        """,
        {"frameCount": frame_count},
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--scroll-frames", type=int, default=120)
    args = parser.parse_args()

    output = args.output.resolve()
    if output.exists():
        raise FileExistsError(f"refusing to overwrite existing probe output: {output}")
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
        page.locator('[data-control-id="navigation.conversations"]').wait_for(
            state="visible", timeout=20_000
        )
        page.locator('[data-control-id="navigation.conversations"]').click()
        page.locator('[data-control-id="conversation.composer"]').wait_for(
            state="visible", timeout=5_000
        )
        page.evaluate(
            """
            () => {
              window.__awfPerf = {longTasks: [], mutations: 0};
              try {
                new PerformanceObserver(list => {
                  for (const entry of list.getEntries()) {
                    window.__awfPerf.longTasks.push({
                      startTime: entry.startTime,
                      duration: entry.duration
                    });
                  }
                }).observe({entryTypes: ['longtask']});
              } catch (_) {}
              new MutationObserver(records => {
                window.__awfPerf.mutations += records.length;
              }).observe(document.body, {subtree: true, childList: true, attributes: true});
            }
            """
        )

        session = page.context.new_cdp_session(page)
        session.send("Performance.enable")
        input_values = measure_input(page, args.iterations)
        panel_values = measure_panel_switch(page, args.iterations)
        scroll = measure_scroll(page, args.scroll_frames)
        time.sleep(3)
        performance_metrics = session.send("Performance.getMetrics")
        dom_counters = session.send("Memory.getDOMCounters")
        heap_usage = session.send("Runtime.getHeapUsage")
        browser_version = session.send("Browser.getVersion")
        session.detach()

        frame_values = [
            float(item) for item in scroll.pop("frame_times_ms", []) if item is not None
        ]
        raf_intervals = [
            float(item) for item in scroll.pop("raf_intervals_ms", []) if item is not None
        ]
        dropped = [item for item in frame_values if item > 16.7]
        frontend = page.evaluate(
            """
            () => ({
              controls: document.querySelectorAll('[data-control-id]').length,
              uniqueControls: new Set([...document.querySelectorAll('[data-control-id]')].map(node => node.getAttribute('data-control-id'))).size,
              roleMessages: document.querySelectorAll('[data-message-author-role]').length,
              domNodes: document.querySelectorAll('*').length,
              longTasks: window.__awfPerf?.longTasks || [],
              mutations: window.__awfPerf?.mutations || 0,
              streamConnected: document.body.innerText.includes('实时更新已连接') || document.body.innerText.includes('Live updates connected')
            })
            """
        )
        browser.close()

    request_paths = Counter(
        url.split("127.0.0.1:18766", 1)[-1] if "127.0.0.1:18766" in url else url
        for url in requests
    )
    payload = {
        "schema_version": "1.1",
        "created_at_epoch": time.time(),
        "cdp_url": args.cdp_url,
        "browser_version": browser_version,
        "input_to_paint": summary(input_values),
        "panel_switch": summary(panel_values),
        "scroll": {
            **scroll,
            "frame_time": summary(frame_values),
            "dropped_frame_count": len(dropped),
            "dropped_frame_ratio": round(len(dropped) / len(frame_values), 4)
            if frame_values
            else 0.0,
            "raf_interval": summary(raf_intervals),
        },
        "frontend": frontend,
        "network": {
            "request_count": len(requests),
            "request_paths": dict(request_paths),
        },
        "performance_metrics": performance_metrics,
        "dom_counters": dom_counters,
        "heap_usage": heap_usage,
    }
    with output.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(json.dumps({"status": "PASS", "output": str(output), **payload}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
