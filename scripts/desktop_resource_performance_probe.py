from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright


def percentile(values: list[float], quantile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(len(ordered) * quantile) - 1))
    return round(ordered[index], 3)


def cdp_processes(cdp_url: str) -> list[dict[str, Any]]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(cdp_url)
        session = browser.new_browser_cdp_session()
        try:
            return list(session.send("SystemInfo.getProcessInfo")["processInfo"])
        finally:
            session.detach()
            browser.close()


def process_snapshot(pids: list[int]) -> list[dict[str, Any]]:
    encoded = ",".join(str(pid) for pid in pids)
    command = (
        f"$ids=@({encoded});"
        "$items=foreach($processId in $ids){"
        "$p=Get-Process -Id $processId -ErrorAction Stop;"
        "[pscustomobject]@{"
        "pid=$p.Id;name=$p.ProcessName;path=$p.Path;"
        "cpu_seconds=$p.CPU;working_set_bytes=$p.WorkingSet64;"
        "private_bytes=$p.PrivateMemorySize64;handles=$p.HandleCount;"
        "threads=$p.Threads.Count"
        "}"
        "};"
        "$items|ConvertTo-Json -Depth 3 -Compress"
    )
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            command,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    payload = json.loads(result.stdout)
    return payload if isinstance(payload, list) else [payload]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app-pid", type=int, required=True)
    parser.add_argument("--sidecar-pid", type=int, required=True)
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--settle-seconds", type=float, default=5.0)
    parser.add_argument("--sample-count", type=int, default=6)
    parser.add_argument("--sample-interval-seconds", type=float, default=2.0)
    args = parser.parse_args()

    output = args.output.resolve()
    if output.exists():
        raise FileExistsError(f"refusing to overwrite probe output: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    if args.sample_count < 2:
        raise ValueError("sample-count must be at least 2")

    time.sleep(args.settle_seconds)
    browser_before = cdp_processes(args.cdp_url)
    browser_pids = sorted({int(item["id"]) for item in browser_before})
    pids = [args.app_pid, args.sidecar_pid, *browser_pids]
    if len(set(pids)) != len(pids):
        raise RuntimeError(f"resource PID set contains duplicates: {pids}")

    snapshots: list[dict[str, Any]] = []
    for index in range(args.sample_count):
        started = time.perf_counter()
        items = process_snapshot(pids)
        snapshots.append(
            {
                "sample": index + 1,
                "monotonic": started,
                "processes": items,
                "working_set_bytes": sum(
                    int(item["working_set_bytes"]) for item in items
                ),
                "private_bytes": sum(int(item["private_bytes"]) for item in items),
                "handles": sum(int(item["handles"]) for item in items),
                "threads": sum(int(item["threads"]) for item in items),
            }
        )
        if index + 1 < args.sample_count:
            time.sleep(args.sample_interval_seconds)

    cpu_samples: list[float] = []
    for previous, current in zip(snapshots, snapshots[1:]):
        elapsed = float(current["monotonic"]) - float(previous["monotonic"])
        previous_cpu = sum(
            float(item["cpu_seconds"]) for item in previous["processes"]
        )
        current_cpu = sum(
            float(item["cpu_seconds"]) for item in current["processes"]
        )
        cpu_samples.append(max(0.0, (current_cpu - previous_cpu) / elapsed * 100))

    browser_after = cdp_processes(args.cdp_url)
    browser_after_pids = sorted({int(item["id"]) for item in browser_after})
    working_sets = [int(item["working_set_bytes"]) for item in snapshots]
    private_sets = [int(item["private_bytes"]) for item in snapshots]
    core_private_sets = [
        sum(
            int(item["private_bytes"])
            for item in snapshot["processes"]
            if item["pid"] in {args.app_pid, args.sidecar_pid}
            or item["pid"]
            == next(
                int(process["id"])
                for process in browser_before
                if process["type"] == "renderer"
            )
        )
        for snapshot in snapshots
    ]
    handles = [int(item["handles"]) for item in snapshots]
    threads = [int(item["threads"]) for item in snapshots]
    mib = 1024 * 1024
    payload = {
        "schema_version": "1.0",
        "pid_scope": {
            "app_pid": args.app_pid,
            "sidecar_pid": args.sidecar_pid,
            "webview_processes_before": browser_before,
            "webview_processes_after": browser_after,
            "exact_pids": pids,
            "full_process_scan_used": False,
            "wmi_queries": 0,
        },
        "sample_count": args.sample_count,
        "sample_interval_seconds": args.sample_interval_seconds,
        "cpu_percent": {
            "samples": [round(value, 3) for value in cpu_samples],
            "median": round(statistics.median(cpu_samples), 3),
            "p95": percentile(cpu_samples, 0.95),
            "max": round(max(cpu_samples), 3),
        },
        "working_set_mib": {
            "min": round(min(working_sets) / mib, 3),
            "max": round(max(working_sets) / mib, 3),
            "final": round(working_sets[-1] / mib, 3),
        },
        "private_memory_mib": {
            "min": round(min(private_sets) / mib, 3),
            "max": round(max(private_sets) / mib, 3),
            "final": round(private_sets[-1] / mib, 3),
        },
        "core_private_memory_mib": {
            "scope": "tauri_host_plus_python_sidecar_plus_ui_renderer",
            "min": round(min(core_private_sets) / mib, 3),
            "max": round(max(core_private_sets) / mib, 3),
            "final": round(core_private_sets[-1] / mib, 3),
        },
        "handles": {
            "initial": handles[0],
            "final": handles[-1],
            "delta": handles[-1] - handles[0],
            "max": max(handles),
        },
        "threads": {
            "initial": threads[0],
            "final": threads[-1],
            "delta": threads[-1] - threads[0],
            "max": max(threads),
        },
        "process_set_stable": browser_pids == browser_after_pids,
        "snapshots": snapshots,
    }
    payload["acceptance"] = {
        "idle_cpu_p95_under_2_percent": payload["cpu_percent"]["p95"] <= 2.0,
        "core_private_memory_under_220_mib": payload[
            "core_private_memory_mib"
        ]["max"]
        <= 220.0,
        "process_set_stable": payload["process_set_stable"],
        "handles_not_growing": payload["handles"]["delta"] <= 0,
        "threads_not_growing": payload["threads"]["delta"] <= 0,
        "wmi_queries_zero": payload["pid_scope"]["wmi_queries"] == 0,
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
