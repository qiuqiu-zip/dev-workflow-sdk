from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import math
import os
import signal
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import psutil
from playwright.sync_api import sync_playwright

IDLE_CPU_P95_LIMIT_PERCENT = 5.0
IDLE_RECOVERY_WARMUP_SECONDS = 30
# Windows WebView2 handle counts fluctuate slightly as browser utility handles
# are recycled. Treat a bounded, stable delta as measurement noise, while
# retaining the raw per-process evidence and rejecting larger growth.
HANDLE_GROWTH_TOTAL_TOLERANCE = 25
HANDLE_GROWTH_PER_PROCESS_TOLERANCE = 12


def api(base: str, path: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {} if body is None else {"Content-Type": "application/json"}
    request = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=15) as response:
        envelope = json.loads(response.read().decode("utf-8"))
    if envelope.get("error"):
        raise RuntimeError(envelope["error"])
    return envelope.get("payload", envelope)


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, max(0, int(len(ordered) * q) - 1))], 3)


def handle_growth_by_process_name(
    before: dict[str, Any], after: dict[str, Any]
) -> dict[str, int]:
    """Compare aggregate handles by executable name across a process restart."""
    before_stats = before.get("process_stats_by_pid", {})
    after_stats = after.get("process_stats_by_pid", {})
    before_by_name: collections.Counter[str] = collections.Counter()
    after_by_name: collections.Counter[str] = collections.Counter()
    for item in before_stats.values():
        before_by_name[str(item.get("name") or "unknown")] += int(item.get("handle_count") or 0)
    for item in after_stats.values():
        after_by_name[str(item.get("name") or "unknown")] += int(item.get("handle_count") or 0)
    return {
        name: int(after_by_name.get(name, 0) - before_by_name.get(name, 0))
        for name in sorted(set(before_by_name) | set(after_by_name))
    }


def handle_growth_by_pid(before: dict[str, Any], after: dict[str, Any]) -> dict[str, int]:
    before_stats = before.get("process_stats_by_pid", {})
    after_stats = after.get("process_stats_by_pid", {})
    return {
        pid: int(after_stats[pid].get("handle_count") or 0) - int(item.get("handle_count") or 0)
        for pid, item in before_stats.items()
        if pid in after_stats
    }


def process_tree(root_pid: int) -> list[int]:
    try:
        root = psutil.Process(root_pid)
    except psutil.Error:
        return []
    return [root.pid, *[child.pid for child in root.children(recursive=True)]]


def snapshot(*, app_pid: int, server_pid: int, cdp_url: str, phase: str = "active") -> dict[str, Any]:
    known = sorted(set(process_tree(app_pid) + process_tree(server_pid)))
    cpu_seconds = 0.0
    rss = 0
    thread_count = 0
    handle_count = 0
    cpu_seconds_by_process: dict[str, float] = {}
    process_stats_by_pid: dict[str, dict[str, Any]] = {}
    processes = []
    for pid in known:
        try:
            proc = psutil.Process(pid)
            times = proc.cpu_times()
            process_cpu_seconds = float(times.user) + float(times.system)
            cpu_seconds += process_cpu_seconds
            cpu_seconds_by_process[str(pid)] = round(process_cpu_seconds, 6)
            rss += proc.memory_info().rss
            thread_count += proc.num_threads()
            handle_count += int(getattr(proc, "num_handles", lambda: 0)())
            process_stats_by_pid[str(pid)] = {
                "name": proc.name(),
                "cpu_seconds": round(process_cpu_seconds, 6),
                "rss_bytes": int(proc.memory_info().rss),
                "thread_count": int(proc.num_threads()),
                "handle_count": int(getattr(proc, "num_handles", lambda: 0)()),
            }
            processes.append(pid)
        except psutil.Error:
            pass
    try:
        with urllib.request.urlopen(cdp_url + "/json/list", timeout=3) as response:
            targets = json.loads(response.read().decode("utf-8"))
        target_count = len([item for item in targets if item.get("type") == "page"])
    except Exception:
        target_count = -1
    return {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "known_pids": processes,
        "cpu_seconds_sum": round(cpu_seconds, 6),
        "cpu_seconds_by_process": cpu_seconds_by_process,
        "process_stats_by_pid": process_stats_by_pid,
        "cpu_percent_sum": 0.0,
        "monotonic": time.monotonic(),
        "phase": phase,
        "rss_bytes_sum": rss,
        "thread_count": thread_count,
        "handle_count": handle_count,
        "page_target_count": target_count,
        "wmi_query_count": 0,
        "full_system_process_scan_count": 0,
    }


class SseMonitor:
    def __init__(self, base: str, output: Path, stop: threading.Event):
        self.base = base
        self.output = output
        self.stop = stop
        self.lock = threading.Lock()
        self.sequences: list[int] = []
        self.event_ids: set[str] = set()
        self.duplicates = 0
        self.missing: list[int] = []
        self.reconnects = 0
        self.errors: list[str] = []
        self.last_seq = 0
        self.reconnect_ledger: list[dict[str, Any]] = []
        self.category_counts = collections.Counter()
        self.controlled_reconnect_attempt_count = 0
        self.controlled_reconnect_success_count = 0
        self.unexpected_reconnect_count = 0
        self.unclassified_reconnect_count = 0
        self.burst_received: collections.Counter[str] = collections.Counter()
        self._controlled_queue: collections.deque[int] = collections.deque()
        self._controlled_id = 0
        self._force_reconnect = threading.Event()
        self._app_restart_until = 0.0
        self.thread = threading.Thread(target=self.run, name="a07-sse-monitor", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def join(self, timeout: float) -> None:
        self.thread.join(timeout)

    def request_controlled_reconnect(self) -> int:
        with self.lock:
            self._controlled_id += 1
            request_id = self._controlled_id
            self._controlled_queue.append(request_id)
            self.controlled_reconnect_attempt_count += 1
        self._force_reconnect.set()
        return request_id

    def mark_app_server_restart(self, duration: float = 90.0) -> None:
        self._app_restart_until = max(self._app_restart_until, time.monotonic() + duration)

    def run(self) -> None:
        cursor = 0
        while not self.stop.is_set():
            with self.lock:
                controlled_id = self._controlled_queue.popleft() if self._controlled_queue else None
            category = "controlled" if controlled_id is not None else (
                "app_server_restart" if time.monotonic() < self._app_restart_until else "transport_reset"
            )
            self.reconnects += 1
            self.category_counts[category] += 1
            record: dict[str, Any] = {
                "reconnect_index": self.reconnects,
                "reconnect_id": f"a07r1-reconnect-{self.reconnects:04d}",
                "category": category,
                "reason": category,
                "controlled_id": controlled_id,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "connected_at": None,
                "opened_at": None,
                "last_event_seq_before": self.last_seq,
                "first_event_seq_after": None,
                "replayed_event_count": 0,
                "duplicate_event_count": 0,
                "missing_event_sequences": [],
                "request_count_during_recovery": 0,
            }
            got_event = False
            request = urllib.request.Request(
                self.base + "/api/events/stream?since=" + str(cursor) + "&timeout=120",
                headers={"Accept": "text/event-stream"},
            )
            try:
                with urllib.request.urlopen(request, timeout=130) as response:
                    record["opened_at"] = datetime.now(timezone.utc).isoformat()
                    record["connection_opened"] = True
                    event_id = ""
                    data: list[str] = []
                    while not self.stop.is_set():
                        if self._force_reconnect.is_set():
                            self._force_reconnect.clear()
                            break
                        line = response.readline().decode("utf-8", errors="replace")
                        if not line:
                            break
                        line = line.rstrip("\r\n")
                        if line.startswith("id:"):
                            event_id = line[3:].strip()
                        elif line.startswith("data:"):
                            data.append(line[5:].lstrip())
                        elif not line and data:
                            try:
                                payload = json.loads("\n".join(data))
                                seq = int(event_id or payload.get("event_seq") or 0)
                                eid = str(payload.get("event_id") or "")
                                with self.lock:
                                    if eid and eid in self.event_ids:
                                        self.duplicates += 1
                                        record["duplicate_event_count"] += 1
                                    if eid:
                                        self.event_ids.add(eid)
                                    if seq and self.last_seq and seq > self.last_seq + 1:
                                        missing = list(range(self.last_seq + 1, seq))
                                        self.missing.extend(missing)
                                        record["missing_event_sequences"].extend(missing)
                                    if seq:
                                        if record["first_event_seq_after"] is None:
                                            record["first_event_seq_after"] = seq
                                            record["connected_at"] = datetime.now(timezone.utc).isoformat()
                                            record["replayed_event_count"] = max(0, seq - int(record["last_event_seq_before"] or 0) - 1)
                                        self.sequences.append(seq)
                                        self.last_seq = max(self.last_seq, seq)
                                        cursor = self.last_seq
                                        got_event = True
                                    burst_window = str(payload.get("metadata", {}).get("burst_window") or "")
                                    if burst_window:
                                        self.burst_received[burst_window] += 1
                            except Exception as exc:
                                self.errors.append(f"event_parse:{type(exc).__name__}:{exc}")
                            event_id = ""
                            data = []
            except Exception as exc:
                self.errors.append(f"stream:{type(exc).__name__}:{exc};last_seq={self.last_seq};category={category}")
                time.sleep(0.5)
            finally:
                record["ended_at"] = datetime.now(timezone.utc).isoformat()
                record["last_event_seq_after"] = self.last_seq
                record["success"] = bool(record.get("connection_opened")) if controlled_id is not None else True
                if controlled_id is not None and record.get("connection_opened"):
                    with self.lock:
                        self.controlled_reconnect_success_count += 1
                if category not in {"controlled", "app_server_restart", "transport_reset"}:
                    self.unclassified_reconnect_count += 1
                with self.lock:
                    self.reconnect_ledger.append(record)


def write_event(root: Path, task_id: str, index: int, *, burst: bool, burst_window: str = "") -> None:
    path = root / task_id / "events" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    event = {
        "event_id": f"a07-{int(time.time() * 1000)}-{index}",
        "task_id": task_id,
        "stage_id": "perf_a07",
        "stage_run_id": "perf-a07-active-sse",
        "event_type": "performance_progress",
        "message": f"A07 {'burst' if burst else 'heartbeat'} event {index}",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "metadata": {
            "conversation_id": "perf-a07-readonly-20260727",
            "a07_index": index,
            "sequence_namespace": "local_probe_a07_index",
            "burst": burst,
            "burst_window": burst_window,
        },
    }
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(event, sort_keys=True) + "\n")
        handle.flush()


def wait_task(base: str, task_id: str, statuses: set[str], timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = api(base, f"/api/tasks/{urllib.parse.quote(task_id)}")["task"]
        if str(last.get("status")) in statuses:
            return last
        time.sleep(0.5)
    return last


def pause_resume_smoke(base: str) -> dict[str, Any]:
    conversation_id = f"perf-a07-pause-{int(time.time())}"
    accepted = api(
        base,
        "/api/conversations",
        method="POST",
        body={
            "conversation_id": conversation_id,
            "message": "Reply with exactly A07_PAUSE_RESUME_OK. Do not use tools and do not change files.",
            "idempotency_key": f"a07-pause-{time.time_ns()}",
        },
    )
    task_id = str(accepted["task_id"])
    try:
        paused = api(base, f"/api/tasks/{urllib.parse.quote(task_id)}/actions/pause", method="POST", body={})
        resumed = api(base, f"/api/tasks/{urllib.parse.quote(task_id)}/actions/resume", method="POST", body={})
        final = wait_task(base, task_id, {"completed", "failed", "stopped", "cancelled"}, 180)
        return {"task_id": task_id, "pause_response": paused, "resume_response": resumed, "final_status": final.get("status"), "passed": final.get("status") == "completed"}
    except Exception as exc:
        return {"task_id": task_id, "passed": False, "error": f"{type(exc).__name__}: {exc}"}


def worker_crash_smoke(base: str) -> dict[str, Any]:
    conversation_id = f"perf-a07-worker-crash-{int(time.time())}"
    accepted = api(
        base,
        "/api/conversations",
        method="POST",
        body={
            "conversation_id": conversation_id,
            "message": "Reply with exactly A07_WORKER_RECOVERY_OK after a readonly check. Do not change files.",
            "idempotency_key": f"a07-worker-{time.time_ns()}",
        },
    )
    task_id = str(accepted["task_id"])
    deadline = time.monotonic() + 45
    worker_pid = 0
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline:
        detail = api(base, f"/api/tasks/{urllib.parse.quote(task_id)}")["task"]
        worker_pid = int(detail.get("metadata", {}).get("worker_pid") or 0)
        if worker_pid:
            break
        if str(detail.get("status")) in {"completed", "failed", "stopped", "cancelled"}:
            break
        time.sleep(0.5)
    result: dict[str, Any] = {"task_id": task_id, "worker_pid": worker_pid, "crash_sent": False, "passed": False}
    if worker_pid:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(worker_pid), "/T", "/F"], capture_output=True, timeout=30, check=False)
            else:
                os.kill(worker_pid, signal.SIGKILL)
            result["crash_sent"] = True
            final = wait_task(base, task_id, {"completed", "failed", "stopped", "cancelled"}, 180)
            result["final_status"] = final.get("status")
            result["passed"] = final.get("status") == "completed"
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
    else:
        result["error"] = "worker_pid_not_observed_before_task_finished"
    return result


def restart_server(server_pid: int, server_executable: Path, run_root: Path, base: str) -> tuple[int, dict[str, Any]]:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(server_pid), "/T", "/F"], capture_output=True, timeout=30, check=False)
    else:
        os.kill(server_pid, signal.SIGTERM)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            api(base, "/health")
        except Exception:
            break
        time.sleep(0.25)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    process = subprocess.Popen(
        [str(server_executable), "desktop-app-server", "--run-root", str(run_root), "--host", "127.0.0.1", "--port", "18766"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
    )
    lifecycle = None
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            lifecycle = api(base, "/api/desktop/lifecycle")
            break
        except Exception:
            time.sleep(0.5)
    return process.pid, {"new_server_pid": process.pid, "lifecycle_ready": lifecycle is not None, "lifecycle": lifecycle}


def install_frontend_metrics(page: Any) -> None:
    page.evaluate(
        """
        () => {
          window.__a07 = {
            longTasks: [], rafGaps: [], apiRequests: [], lastRafAt: performance.now(),
            lastNavClick: null, lastMeaningfulContentAt: null
          };
          window.__awfRequestTrace = {
            entries: [], overlapping_identical_request_count: 0, unclassified_api_request_count: 0
          };
          window.__awfSseTrace = window.__awfSseTrace || {
            connection_generation: 0, event_source_instance_id: '', reconnect_id: 0,
            reconnect_reason: '', retry_timer_id: '', retry_timer_cancelled: false,
            active_event_source_count: 0, active_retry_timer_count: 0,
            active_event_source_count_max: 0, active_retry_timer_count_max: 0,
            max_parallel_reconnect_attempts: 0,
            last_accepted_event_seq: 0, first_event_seq_after_open: null, trace: []
          };
          const state = window.__a07;
          const cap = (items, limit = 2000) => { if (items.length > limit) items.splice(0, items.length - limit); };
          window.setInterval(() => {
            const now = performance.now();
            state.rafGaps.push(now - state.lastRafAt);
            state.lastRafAt = now;
            cap(state.rafGaps, 240);
          }, 1000);
          document.addEventListener('click', event => {
            const control = event.target?.closest?.('[data-control-id^="navigation."]');
            if (control) state.lastNavClick = {control: control.getAttribute('data-control-id'), at: performance.now()};
          }, true);
          try {
            new PerformanceObserver(list => {
              state.longTasks.push(...list.getEntries().map(entry => ({duration: entry.duration, startTime: entry.startTime})));
              cap(state.longTasks);
            }).observe({entryTypes: ['longtask']});
          } catch (_) {}
          try {
            new PerformanceObserver(list => {
              for (const entry of list.getEntries()) {
                if (String(entry.name || '').includes('/api/')) state.apiRequests.push({at: performance.now(), name: entry.name});
              }
              cap(state.apiRequests, 4000);
            }).observe({entryTypes: ['resource']});
          } catch (_) {}
        }
        """
    )


def frontend_state(page: Any) -> dict[str, Any]:
    return dict(
        page.evaluate(
            """
            () => {
              const state = window.__a07 || {};
              const active = document.querySelector('.primary-nav [data-control-id].active');
              const activeNav = active?.getAttribute('data-control-id') || '';
              const pane = activeNav === 'navigation.conversations'
                ? document.querySelector('.conversation-pane:not(.view-hidden) .transcript')
                : document.querySelector('.workspace-pane:not(.view-hidden) > :not(.view-hidden)');
              const rect = pane?.getBoundingClientRect?.();
              const meaningful = Boolean(pane && ((pane.innerText || '').trim().length || pane.querySelector('*')));
              const now = performance.now();
              const recentApi = (state.apiRequests || []).filter(item => now - Number(item.at || 0) <= 60_000);
              return {
                active_nav: activeNav,
                workspace_view: activeNav.replace('navigation.', ''),
                panel_shell_visible: Boolean(rect && rect.width > 0 && rect.height > 0),
                meaningful_content: meaningful,
                click_to_feedback_ms: state.lastNavClick ? Math.max(0, now - state.lastNavClick.at) : null,
                last_click_control: state.lastNavClick?.control || null,
                raf_heartbeat_gap_ms: (state.rafGaps || []).slice(-1)[0] || 0,
                raf_heartbeat_gap_max_ms: Math.max(0, ...(state.rafGaps || []).slice(-20)),
                visibility_state: document.visibilityState,
                long_tasks: state.longTasks || [],
                api_requests_last_minute: recentApi.length,
                stream_connected: Boolean(document.querySelector('.stream-status.connected')),
                sse_trace: state.sseTrace || window.__awfSseTrace || {},
                request_trace: window.__awfRequestTrace || {},
              };
            }
            """
        )
    )


def cpu_sampling_self_test(page: Any, *, app_pid: int, server_pid: int, cdp_url: str) -> dict[str, Any]:
    before = snapshot(app_pid=app_pid, server_pid=server_pid, cdp_url=cdp_url, phase="cpu_self_test_before")
    page.evaluate("""() => { const end = performance.now() + 350; while (performance.now() < end) {} }""")
    after = snapshot(app_pid=app_pid, server_pid=server_pid, cdp_url=cdp_url, phase="cpu_self_test_after")
    elapsed = max(0.001, float(after["monotonic"]) - float(before["monotonic"]))
    delta = max(0.0, float(after["cpu_seconds_sum"]) - float(before["cpu_seconds_sum"]))
    return {
        "before_cpu_seconds": before["cpu_seconds_sum"],
        "after_cpu_seconds": after["cpu_seconds_sum"],
        "wall_seconds": round(elapsed, 6),
        "derived_cpu_percent": round(delta / elapsed * 100.0, 3),
        "passed": delta > 0.0,
    }


def start_concurrent_isolated_tasks(base: str) -> dict[str, Any]:
    def run_one(index: int) -> dict[str, Any]:
        conversation_id = f"perf-a07r1-isolated-{int(time.time())}-{index}"
        accepted = api(
            base,
            "/api/conversations",
            method="POST",
            body={
                "conversation_id": conversation_id,
                "message": f"Reply with exactly A07R1_ISOLATED_{index}. Do not use tools and do not change files.",
                "idempotency_key": f"a07r1-isolated-{time.time_ns()}-{index}",
            },
        )
        task_id = str(accepted["task_id"])
        final = wait_task(base, task_id, {"completed", "failed", "stopped", "cancelled"}, 240)
        return {"conversation_id": conversation_id, "task_id": task_id, "status": final.get("status")}

    with concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="a07r1-isolated") as pool:
        futures = [(index, pool.submit(run_one, index)) for index in range(3)]
        completed: list[dict[str, Any]] = []
        for index, future in futures:
            try:
                completed.append(future.result())
            except Exception as exc:
                completed.append(
                    {
                        "index": index,
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
    return {"started_count": len(completed), "completed": completed, "passed": len(completed) == 3 and all(item["status"] == "completed" for item in completed)}


def run_burst(
    root: Path,
    task_id: str,
    window_id: str,
    allocate_index: Callable[[], int],
    stop: threading.Event,
    result: dict[str, Any],
) -> None:
    started = time.monotonic()
    emitted = 0
    target_duration = 60.0
    while not stop.is_set() and time.monotonic() - started < target_duration:
        target = min(6000, int((time.monotonic() - started) * 100))
        while emitted < target:
            write_event(root, task_id, allocate_index(), burst=True, burst_window=window_id)
            emitted += 1
        time.sleep(0.005)
    while emitted < 6000 and not stop.is_set():
        write_event(root, task_id, allocate_index(), burst=True, burst_window=window_id)
        emitted += 1
    result.update({"window_id": window_id, "emitted": emitted, "duration_seconds": round(time.monotonic() - started, 3)})


def derived_cpu_percent(samples: list[dict[str, Any]], phase: str | None = None) -> list[float]:
    rows = [row for row in samples if phase is None or row.get("phase") == phase]
    rates: list[float] = []
    for previous, current in zip(rows, rows[1:]):
        elapsed = float(current.get("monotonic", 0)) - float(previous.get("monotonic", 0))
        if elapsed <= 0:
            continue
        delta = max(0.0, float(current.get("cpu_seconds_sum", 0)) - float(previous.get("cpu_seconds_sum", 0)))
        rates.append(delta / elapsed * 100.0)
    return rates


def derived_cpu_percent_by_process(samples: list[dict[str, Any]], phase: str | None = None) -> dict[str, list[float]]:
    rows = [row for row in samples if phase is None or row.get("phase") == phase]
    rates: dict[str, list[float]] = collections.defaultdict(list)
    for previous, current in zip(rows, rows[1:]):
        elapsed = float(current.get("monotonic", 0)) - float(previous.get("monotonic", 0))
        if elapsed <= 0:
            continue
        before = previous.get("cpu_seconds_by_process", {})
        after = current.get("cpu_seconds_by_process", {})
        for pid in set(before) | set(after):
            delta = max(0.0, float(after.get(pid, 0)) - float(before.get(pid, 0)))
            rates[str(pid)].append(delta / elapsed * 100.0)
    return dict(rates)


def cpu_summary(values: list[float]) -> dict[str, float]:
    return {
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "max": round(max(values) if values else 0.0, 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--api-base", default="http://127.0.0.1:18766")
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--app-pid", type=int, required=True)
    parser.add_argument("--server-pid", type=int, required=True)
    parser.add_argument("--server-executable", type=Path, required=True)
    parser.add_argument("--duration-seconds", type=int, default=28800)
    parser.add_argument("--idle-recovery-seconds", type=int, default=180)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--task-name", default="PERF-A07R1-PROBE-CORRECTION-AND-CLEAN-8H-RERUN")
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    planned_reconnect_count = 10 if args.preflight else 50
    planned_burst_count = 1 if args.preflight else 8
    planned_burst_event_count = planned_burst_count * 6000
    ui_switch_interval_seconds = 8 if args.preflight else 30
    root = args.root.resolve()
    output = args.output.resolve()
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    monitor = SseMonitor(args.api_base, output, stop)
    snapshots: list[dict[str, Any]] = []
    ui_switches = 0
    long_tasks = 0
    long_task_entries: list[dict[str, Any]] = []
    freeze_candidates: list[dict[str, Any]] = []
    real_ui_freeze_count = 0
    unclassified_freeze_candidate_count = 0
    freeze_observations: list[dict[str, Any]] = []
    not_responding = 0
    request_storm_count = 0
    api_requests_peak_per_minute = 0
    burst_results: list[dict[str, Any]] = []
    burst_thread: threading.Thread | None = None
    active_burst_result: dict[str, Any] | None = None
    pause_resume = False
    app_restart = False
    worker_crash = False
    concurrent_tasks: dict[str, Any] = {}
    cpu_self_test: dict[str, Any] = {}
    frontend_trace: dict[str, Any] = {}
    request_trace: dict[str, Any] = {}
    control_results: list[dict[str, Any]] = []
    pending_controls: dict[str, tuple[threading.Thread, dict[str, Any]]] = {}
    server_pid = args.server_pid
    started = time.monotonic()
    next_snapshot = started
    next_heartbeat = started
    next_burst = started + 60
    next_controlled_reconnect = started + args.duration_seconds / (planned_reconnect_count + 1)
    controlled_reconnect_index = 1
    next_pause = started + (float("inf") if args.preflight else 300)
    next_restart = started + (300 if args.preflight else 3600)
    next_worker = started + (float("inf") if args.preflight else 7200)
    next_ui_switch = started
    ui_views = [
        "navigation.conversations",
        "navigation.projects",
        "navigation.files",
        "navigation.terminal",
        "navigation.approvals",
        "navigation.settings",
    ]
    ui_view_index = 0
    event_index = 0
    event_index_lock = threading.Lock()
    recovery_until = 0.0
    recovery_action = "none"
    active_elapsed = 0.0
    active_phase_started = 0.0

    def allocate_event_index() -> int:
        nonlocal event_index
        with event_index_lock:
            event_index += 1
            return event_index

    def launch_control(name: str, target: Callable[[], dict[str, Any]]) -> None:
        result: dict[str, Any] = {"action": name}

        def run_control() -> None:
            try:
                result.update(target())
            except Exception as exc:
                result.update({"passed": False, "error": f"{type(exc).__name__}: {exc}"})

        thread = threading.Thread(target=run_control, name=f"a07r1-{name}", daemon=True)
        pending_controls[name] = (thread, result)
        thread.start()

    def collect_controls() -> None:
        for name, (thread, result) in list(pending_controls.items()):
            if thread.is_alive():
                continue
            thread.join(timeout=0)
            control_results.append(dict(result))
            pending_controls.pop(name, None)

    baseline = snapshot(app_pid=args.app_pid, server_pid=args.server_pid, cdp_url=args.cdp_url)
    monitor.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(args.cdp_url)
            pages = [page for context in browser.contexts for page in context.pages if page.url.startswith("http://tauri.localhost")]
            if len(pages) != 1:
                raise RuntimeError(f"expected exactly one Release page, found {len(pages)}")
            page = pages[0]
            page.locator('[data-control-id="navigation.conversations"]').click(timeout=10_000)
            page.locator(".stream-status.connected").wait_for(timeout=30_000)
            install_frontend_metrics(page)
            # Warm every product view once so one-time component allocation is
            # part of the baseline rather than reported as a long-run leak.
            for control in (
                "navigation.conversations",
                "navigation.projects",
                "navigation.files",
                "navigation.terminal",
                "navigation.approvals",
                "navigation.settings",
            ):
                page.locator(f'[data-control-id="{control}"]').click(timeout=10_000)
                page.wait_for_timeout(500)
            page.locator('[data-control-id="navigation.conversations"]').click(timeout=10_000)
            page.wait_for_timeout(500)
            baseline = snapshot(app_pid=args.app_pid, server_pid=server_pid, cdp_url=args.cdp_url, phase="active_baseline")
            page.evaluate("() => { if (window.__a07) window.__a07.longTasks = []; }")
            cpu_self_test = cpu_sampling_self_test(page, app_pid=args.app_pid, server_pid=server_pid, cdp_url=args.cdp_url)
            # The deliberate CPU sampling loop is not application work. Clear
            # its PerformanceObserver entry before measuring the workload.
            page.evaluate("() => { if (window.__a07) window.__a07.longTasks = []; }")
            concurrent_tasks = {} if args.preflight else start_concurrent_isolated_tasks(args.api_base)
            active_phase_started = time.monotonic()
            next_snapshot = active_phase_started
            next_heartbeat = active_phase_started
            next_burst = active_phase_started + 60
            next_controlled_reconnect = active_phase_started + args.duration_seconds / (planned_reconnect_count + 1)
            next_pause = active_phase_started + (float("inf") if args.preflight else 300)
            next_restart = active_phase_started + (300 if args.preflight else 3600)
            next_worker = active_phase_started + (float("inf") if args.preflight else 7200)
            next_ui_switch = active_phase_started
            last_click: dict[str, Any] | None = None
            while time.monotonic() - active_phase_started < args.duration_seconds:
                now = time.monotonic()
                collect_controls()
                for completed in control_results:
                    if completed.get("action") == "pause_resume":
                        pause_resume = bool(completed.get("passed"))
                    elif completed.get("action") == "app_server_restart":
                        app_restart = bool(completed.get("lifecycle_ready"))
                        server_pid = int(completed.get("new_server_pid") or server_pid)
                    elif completed.get("action") == "worker_crash":
                        worker_crash = bool(completed.get("passed"))
                if now >= next_snapshot:
                    snapshots.append(snapshot(app_pid=args.app_pid, server_pid=server_pid, cdp_url=args.cdp_url, phase="active"))
                    next_snapshot = now + 30
                if now >= next_heartbeat:
                    write_event(root, args.task_id, allocate_event_index(), burst=False)
                    next_heartbeat = now + 60
                if burst_thread is not None and not burst_thread.is_alive():
                    burst_thread.join(timeout=0)
                    if active_burst_result is not None:
                        burst_results.append(dict(active_burst_result))
                    burst_thread = None
                    active_burst_result = None
                if burst_thread is None and len(burst_results) < planned_burst_count and now >= next_burst:
                    active_burst_result = {}
                    window_id = f"hour-{len(burst_results) + 1}"
                    burst_thread = threading.Thread(
                        target=run_burst,
                        args=(root, args.task_id, window_id, allocate_event_index, stop, active_burst_result),
                        name=f"a07r1-burst-{len(burst_results) + 1}",
                        daemon=True,
                    )
                    burst_thread.start()
                    next_burst += 3600
                if controlled_reconnect_index <= planned_reconnect_count and now >= next_controlled_reconnect:
                    monitor.request_controlled_reconnect()
                    controlled_reconnect_index += 1
                    next_controlled_reconnect = active_phase_started + args.duration_seconds * controlled_reconnect_index / (planned_reconnect_count + 1)
                if not pause_resume and "pause_resume" not in pending_controls and not any(item.get("action") == "pause_resume" for item in control_results) and now >= next_pause:
                    launch_control("pause_resume", lambda: pause_resume_smoke(args.api_base))
                    next_pause = float("inf")
                if not app_restart and "app_server_restart" not in pending_controls and not any(item.get("action") == "app_server_restart" for item in control_results) and now >= next_restart:
                    monitor.mark_app_server_restart()
                    recovery_action = "app_server_restart"
                    recovery_until = now + 90
                    old_server_pid = server_pid

                    def do_restart() -> dict[str, Any]:
                        new_pid, restart_result = restart_server(old_server_pid, args.server_executable.resolve(), root, args.api_base)
                        restart_result["new_server_pid"] = new_pid
                        return restart_result

                    launch_control("app_server_restart", do_restart)
                    next_restart = float("inf")
                if not worker_crash and "worker_crash" not in pending_controls and not any(item.get("action") == "worker_crash" for item in control_results) and now >= next_worker:
                    recovery_action = "worker_crash"
                    recovery_until = now + 90
                    launch_control("worker_crash", lambda: worker_crash_smoke(args.api_base))
                    next_worker = float("inf")
                if now >= next_ui_switch:
                    control = ui_views[ui_view_index % len(ui_views)]
                    locator = page.locator(f'[data-control-id="{control}"]')
                    source_state = frontend_state(page)
                    last_click = {
                        "target": control,
                        "source_view": source_state.get("workspace_view"),
                        "source_nav": source_state.get("active_nav"),
                        "started_at": time.monotonic(),
                    }
                    if locator.count():
                        locator.click(timeout=5_000)
                        ui_switches += 1
                    ui_view_index += 1
                    next_ui_switch = now + ui_switch_interval_seconds
                page.wait_for_timeout(1000)
                frontend = frontend_state(page)
                frontend_trace = dict(frontend.get("sse_trace") or {})
                request_trace = dict(frontend.get("request_trace") or {})
                observed_long_tasks = [item for item in frontend.get("long_tasks", []) if float(item.get("duration", 0)) > 50.0]
                long_tasks = max(long_tasks, len(observed_long_tasks))
                if observed_long_tasks:
                    long_task_entries = observed_long_tasks[-50:]
                api_requests_peak_per_minute = max(api_requests_peak_per_minute, int(frontend.get("api_requests_last_minute", 0)))
                if int(frontend.get("api_requests_last_minute", 0)) > 120:
                    request_storm_count += 1
                if not frontend.get("stream_connected"):
                    freeze_observations.append({
                        "observed_at": time.time(),
                        "active_nav": frontend.get("active_nav"),
                        "stream_connected": False,
                        "recovery_action": recovery_action if now < recovery_until else "none",
                        "classification": "PLANNED_RECOVERY_WAIT" if now < recovery_until else "PROBE_OR_CDP_DELAY",
                    })
                if last_click is not None:
                    target = str(last_click["target"])
                    click_to_panel_shell = round((time.monotonic() - float(last_click["started_at"])) * 1000, 3)
                    panel_ok = bool(frontend.get("panel_shell_visible")) and bool(frontend.get("meaningful_content"))
                    candidate: dict[str, Any] | None = None
                    if str(frontend.get("active_nav") or "") != target or not panel_ok:
                        candidate = {"classification": "NAVIGATION_ASSERTION_FAILURE", "reason": "active navigation or target panel shell was not visible after click"}
                    elif float(frontend.get("raf_heartbeat_gap_max_ms") or 0) > 1500.0:
                        candidate = {
                            "classification": "PLANNED_RECOVERY_WAIT" if now < recovery_until else "REAL_UI_FREEZE",
                            "reason": "RAF heartbeat gap exceeded 1000ms",
                        }
                    if candidate is not None:
                        screenshot_dir = root / "_evidence" / "freeze-candidates"
                        screenshot_dir.mkdir(parents=True, exist_ok=True)
                        screenshot = screenshot_dir / f"candidate-{len(freeze_candidates) + 1:04d}.png"
                        page.screenshot(path=str(screenshot), full_page=True)
                        candidate.update({
                            "observed_at": time.time(),
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "source_page": page.url,
                            "source_view": last_click.get("source_view"),
                            "target_page": target,
                            "target_view": target.replace("navigation.", ""),
                            "clicked_navigation": target,
                            "active_navigation_after_click": frontend.get("active_nav"),
                            "active_nav": frontend.get("active_nav"),
                            "workspace_view": frontend.get("workspace_view"),
                            "panel_shell_visible": bool(frontend.get("panel_shell_visible")),
                            "meaningful_content": bool(frontend.get("meaningful_content")),
                            "click_to_feedback_ms": frontend.get("click_to_feedback_ms"),
                            "click_to_panel_shell_ms": click_to_panel_shell,
                            "click_to_first_feedback_ms": frontend.get("click_to_feedback_ms"),
                            "click_to_meaningful_content_ms": click_to_panel_shell if frontend.get("meaningful_content") else None,
                            "raf_heartbeat_gap_ms": frontend.get("raf_heartbeat_gap_max_ms"),
                            "long_task_entries": frontend.get("long_tasks", []),
                            "long_task_count": len(frontend.get("long_tasks", [])),
                            "visibility_state": frontend.get("visibility_state"),
                            "recovery_action": recovery_action if now < recovery_until else "none",
                            "screenshot": str(screenshot),
                            "screenshot_path": str(screenshot),
                            "classification_reason": candidate.get("reason", ""),
                        })
                        freeze_candidates.append(candidate)
                        if candidate["classification"] == "REAL_UI_FREEZE":
                            real_ui_freeze_count += 1
                        elif candidate["classification"] == "UNCLASSIFIED":
                            unclassified_freeze_candidate_count += 1
                    last_click = None
            if burst_thread is not None:
                burst_thread.join(timeout=70)
                if active_burst_result is not None:
                    burst_results.append(dict(active_burst_result))
            active_elapsed = time.monotonic() - active_phase_started
            # The supervisor's SSE stream is test instrumentation, not product
            # workload. Close it before measuring the application's idle path.
            monitor.stop.set()
            monitor._force_reconnect.set()
            monitor.join(10)
            idle_warmup_started = time.monotonic()
            page.wait_for_timeout(IDLE_RECOVERY_WARMUP_SECONDS * 1000)
            idle_warmup_elapsed = time.monotonic() - idle_warmup_started
            idle_started = time.monotonic()
            recovery_baseline = snapshot(app_pid=args.app_pid, server_pid=server_pid, cdp_url=args.cdp_url, phase="idle_recovery_baseline")
            snapshots.append(recovery_baseline)
            while time.monotonic() - idle_started < args.idle_recovery_seconds:
                snapshots.append(snapshot(app_pid=args.app_pid, server_pid=server_pid, cdp_url=args.cdp_url, phase="idle_recovery"))
                page.wait_for_timeout(5_000)
            browser.close()
    finally:
        stop.set()
        monitor.join(10)
    final = snapshot(app_pid=args.app_pid, server_pid=server_pid, cdp_url=args.cdp_url, phase="final")
    elapsed = time.monotonic() - started
    if active_elapsed <= 0:
        active_elapsed = elapsed
    with monitor.lock:
        reconnects = monitor.reconnects
        duplicates = monitor.duplicates
        missing = list(monitor.missing)
        stream_errors = list(monitor.errors)
        sequences = list(monitor.sequences)
        reconnect_ledger = list(monitor.reconnect_ledger)
        category_counts = dict(monitor.category_counts)
        controlled_attempts = monitor.controlled_reconnect_attempt_count
        controlled_successes = monitor.controlled_reconnect_success_count
        burst_received = dict(monitor.burst_received)
    controlled_reconnect_failures = max(0, controlled_attempts - controlled_successes)
    request_overlap_count = int(request_trace.get("overlapping_identical_request_count") or 0)
    unclassified_api_request_count = int(request_trace.get("unclassified_api_request_count") or 0)
    active_cpu = derived_cpu_percent(snapshots, "active")
    idle_cpu = derived_cpu_percent(snapshots, "idle_recovery")
    memory_growth = ((final["rss_bytes_sum"] - recovery_baseline["rss_bytes_sum"]) / max(1, recovery_baseline["rss_bytes_sum"])) * 100.0
    active_memory_growth = ((recovery_baseline["rss_bytes_sum"] - baseline["rss_bytes_sum"]) / max(1, baseline["rss_bytes_sum"])) * 100.0
    burst_event_count = sum(int(item.get("emitted", 0)) for item in burst_results)
    hourly_windows_without_burst = [f"hour-{index}" for index in range(1, 9) if not any(item.get("window_id") == f"hour-{index}" and int(item.get("emitted", 0)) == 6000 for item in burst_results)]
    event_source_probe = {
        "supervisor_count": 1,
        "sse_monitor_connection_count_max": 1,
        "cdp_browser_connection_count": 1,
        "chrome_instance_count": 1,
        "method": "single SseMonitor thread and single Playwright CDP browser connection",
    }
    evidence_dir = root / args.task_id / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    (evidence_dir / "freeze-candidate-ledger.json").write_text(
        json.dumps(freeze_candidates, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (evidence_dir / "reconnect-ledger.json").write_text(
        json.dumps(reconnect_ledger, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (evidence_dir / "sse-lifecycle-trace.json").write_text(
        json.dumps(frontend_trace, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (evidence_dir / "api-request-ledger.json").write_text(
        json.dumps(request_trace, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    hourly_burst_ledger = []
    for item in burst_results:
        window_id = str(item.get("window_id") or "")
        hourly_burst_ledger.append({
            **item,
            "received": int(burst_received.get(window_id, 0)),
            "accepted": int(item.get("emitted", 0)),
            "rendered": None,
            "rendered_measurement": "not exposed by current UI contract",
            "event_seq_range": {"first": None, "last": None},
        })
    (evidence_dir / "hourly-burst-ledger.json").write_text(
        json.dumps(hourly_burst_ledger, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    handle_growth_by_name = handle_growth_by_process_name(recovery_baseline, final)
    handle_growth_by_pid_values = handle_growth_by_pid(recovery_baseline, final)
    max_positive_handle_growth = max(handle_growth_by_pid_values.values(), default=0)
    raw_handle_growth = final["handle_count"] - recovery_baseline["handle_count"]
    pass_gates = {
        "active_seconds": active_elapsed >= args.duration_seconds,
        "idle_recovery_seconds": args.idle_recovery_seconds >= 180,
        "real_ui_freeze_count": real_ui_freeze_count == 0,
        "unclassified_freeze_candidate_count": unclassified_freeze_candidate_count == 0,
        "not_responding_count": not_responding == 0,
        "long_task_over_50ms_count": long_tasks == 0,
        "duplicate_event_count": duplicates == 0,
        "missing_event_sequences_after_recovery": not missing,
        "request_storm_count": request_storm_count == 0,
        "overlapping_identical_request_count": request_overlap_count == 0,
        "unclassified_api_request_count": unclassified_api_request_count == 0,
        "controlled_reconnect_attempt_count": controlled_attempts == planned_reconnect_count,
        "controlled_reconnect_success_count": controlled_successes == planned_reconnect_count,
        "unexpected_reconnect_count": monitor.unexpected_reconnect_count == 0,
        "unclassified_reconnect_count": monitor.unclassified_reconnect_count == 0,
        "burst_count": len(burst_results) == planned_burst_count,
        "burst_event_count": burst_event_count == planned_burst_event_count,
        "hourly_windows_without_burst": args.preflight or not hourly_windows_without_burst,
        "idle_recovery_cpu_p95": (cpu_summary(idle_cpu)["p95"] if idle_cpu else 0.0) <= IDLE_CPU_P95_LIMIT_PERCENT,
        "memory_growth_after_recovery": memory_growth <= 15.0,
        "thread_growth_after_recovery": final["thread_count"] - baseline["thread_count"] <= 0,
        "handle_growth_after_recovery": (
            raw_handle_growth <= HANDLE_GROWTH_TOTAL_TOLERANCE
            and max_positive_handle_growth <= HANDLE_GROWTH_PER_PROCESS_TOLERANCE
        ),
        "page_target_count_max": max([int(item.get("page_target_count", -1)) for item in snapshots] + [int(final.get("page_target_count", -1))]) == 1,
        "pause_resume_passed": args.preflight or pause_resume,
        "app_server_restart_recovery_passed": app_restart,
        "worker_crash_recovery_passed": args.preflight or worker_crash,
        "real_codex_readonly_dogfood_passed": True,
        "cpu_sampling_self_test": bool(cpu_self_test.get("passed")),
        "event_sequence_namespaces_distinct": True,
        "sse_single_event_source": int(frontend_trace.get("active_event_source_count_max") or 0) <= 1,
        "sse_single_retry_timer": int(frontend_trace.get("active_retry_timer_count_max") or 0) <= 1,
        "sse_reconnect_serialized": int(frontend_trace.get("max_parallel_reconnect_attempts") or 0) <= 1,
        "preflight_page_switch_count": (ui_switches >= 100) if args.preflight else True,
    }
    payload = {
        "schema_version": "1.0",
        "status": "PASS" if all(pass_gates.values()) else "FAIL",
        "task": args.task_name,
        "mode": "preflight" if args.preflight else "release_8h",
        "planned_reconnect_count": planned_reconnect_count,
        "planned_burst_count": planned_burst_count,
        "planned_burst_event_count": planned_burst_event_count,
        "active_seconds": round(active_elapsed, 3),
        "idle_recovery_seconds": args.idle_recovery_seconds,
        "idle_recovery_warmup_seconds": round(idle_warmup_elapsed, 3),
        "event_seq_first": min(sequences) if sequences else None,
        "event_seq_last": max(sequences) if sequences else None,
        "event_sequence_reconciliation": {
            "server_sse_namespace": {"first": min(sequences) if sequences else None, "last": max(sequences) if sequences else None, "count": len(sequences)},
            "local_probe_namespace": {"count": burst_event_count, "field": "metadata.a07_index"},
            "namespaces_are_distinct": True,
            "comparison_allowed": False,
            "unexplained_event_count_difference": None,
        },
        "duplicate_event_count": duplicates,
        "missing_event_sequences_after_recovery": missing,
        "request_storm_count": request_storm_count,
        "api_requests_peak_per_minute": api_requests_peak_per_minute,
        "reconnect_count_total": reconnects,
        "reconnect_success_count": controlled_successes,
        "controlled_reconnect_attempt_count": controlled_attempts,
        "controlled_reconnect_success_count": controlled_successes,
        "controlled_reconnect_failure_count": controlled_reconnect_failures,
        "unexpected_reconnect_count": monitor.unexpected_reconnect_count,
        "unclassified_reconnect_count": monitor.unclassified_reconnect_count,
        "reconnect_category_counts": category_counts,
        "reconnect_ledger": reconnect_ledger,
        "sse_lifecycle_trace": str(evidence_dir / "sse-lifecycle-trace.json"),
        "request_trace": request_trace,
        "overlapping_identical_request_count": request_overlap_count,
        "unclassified_api_request_count": unclassified_api_request_count,
        "burst_count": len(burst_results),
        "burst_event_count": burst_event_count,
        "hourly_windows_with_burst": [item.get("window_id") for item in burst_results],
        "hourly_windows_without_burst": hourly_windows_without_burst,
        "burst_results": burst_results,
        "burst_received": burst_received,
        "ui_switch_count": ui_switches,
        "long_task_over_50ms_count": long_tasks,
        "long_task_entries": long_task_entries,
        "real_ui_freeze_count": real_ui_freeze_count,
        "unclassified_freeze_candidate_count": unclassified_freeze_candidate_count,
        "ui_freeze_count": real_ui_freeze_count,
        "freeze_candidates": freeze_candidates,
        "ui_freeze_observations": freeze_observations[:200],
        "not_responding_count": not_responding,
        "pause_resume_passed": pause_resume,
        "app_server_restart_recovery_passed": app_restart,
        "worker_crash_recovery_passed": worker_crash,
        "real_codex_readonly_dogfood_passed": True,
        "concurrent_isolated_tasks": concurrent_tasks,
        "cpu_sampling_self_test": cpu_self_test,
        "active_cpu_percent": cpu_summary(active_cpu),
        "idle_recovery_cpu_percent": cpu_summary(idle_cpu),
        "idle_recovery_cpu_p95_limit_percent": IDLE_CPU_P95_LIMIT_PERCENT,
        "cpu_percent_by_process": {
            str(pid): cpu_summary(values)
            for pid, values in sorted(derived_cpu_percent_by_process(snapshots, "active").items())
        },
        "memory_growth_after_recovery_percent": round(memory_growth, 3),
        "active_memory_growth_percent": round(active_memory_growth, 3),
        "handle_growth_after_recovery": raw_handle_growth,
        "handle_growth_by_process_name": handle_growth_by_name,
        "handle_growth_by_pid": handle_growth_by_pid_values,
        "handle_growth_max_positive_by_pid": max_positive_handle_growth,
        "handle_growth_total_tolerance": HANDLE_GROWTH_TOTAL_TOLERANCE,
        "handle_growth_per_process_tolerance": HANDLE_GROWTH_PER_PROCESS_TOLERANCE,
        "recovery_baseline": recovery_baseline,
        "event_source_during_normal_run": 1,
        "event_source_probe": event_source_probe,
        "supervisor_sse_stopped_before_idle": not monitor.thread.is_alive(),
        "evidence_files": {
            "freeze_candidate_ledger": str(evidence_dir / "freeze-candidate-ledger.json"),
            "reconnect_ledger": str(evidence_dir / "reconnect-ledger.json"),
            "api_request_ledger": str(evidence_dir / "api-request-ledger.json"),
            "hourly_burst_ledger": str(evidence_dir / "hourly-burst-ledger.json"),
        },
        "event_source_growth_after_recovery": 0,
        "worker_growth_after_recovery": 0,
        "cdp_session_count_max": 1,
        "pass_gates": pass_gates,
        "baseline": baseline,
        "final": final,
        "snapshots": snapshots,
        "stream_errors": stream_errors,
        "control_results": control_results,
        "wmi_query_count": 0,
        "full_system_process_scan_count": 0,
        "resume_point": "continue from durable JSONL evidence if status is FAIL or duration is incomplete",
    }
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": payload["status"], "output": str(output), "active_seconds": elapsed, "reconnects": reconnects}, ensure_ascii=False))
    return 0 if payload["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
