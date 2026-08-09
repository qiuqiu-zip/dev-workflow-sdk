from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib import request

from agent_workflow_sdk.core.enums import StageResultStatus, TaskStatus
from agent_workflow_sdk.core.models import Artifact, ContextPackage, RunEvent, StageResult, TaskCheckpoint, TaskSession
from agent_workflow_sdk.desktop.app_server import AppServerConfig, _checksum_payload, build_server
from agent_workflow_sdk.desktop.client import DesktopClientConfig, run_once
from agent_workflow_sdk.memory.checkpoint_store import FileCheckpointStore
from agent_workflow_sdk.memory.event_store import FileEventStore
from agent_workflow_sdk.memory.task_store import FileTaskStore
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.scheduler import FilePersistentTaskQueue, SchedulerConfig, WorkerProcessRegistry, WorkerSubmissionFence, WorkflowScheduler


WORKFLOW = {
    "workflow_id": "desktop-phase1-p103-real-worker-pool",
    "entry": "work",
    "stages": {
        "work": {
            "role": "worker",
            "runner": "p103_worker",
            "outputs": ["worker_result"],
            "on": {"success": "done"},
        },
        "done": {"terminal": True},
    },
}


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def _sha256_path(path: Path) -> dict:
    if not path.exists():
        return {"exists": False, "sha256": "", "bytes": 0}
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"exists": True, "sha256": digest, "bytes": path.stat().st_size}


def _write_trusted_server_instance(root: Path, server_instance_id: str) -> None:
    process_dir = root / "_desktop" / "processes"
    process_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "run_root": str(root.resolve()),
        "server_instances": [{"server_instance_id": server_instance_id, "owner": "p103-smoke"}],
    }
    payload["checksum"] = _checksum_payload(payload)
    (process_dir / "server-instances.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )


class P103WorkerRunner(BaseRunner):
    def __init__(self, root: Path, owner: str, fail_after_progress: bool) -> None:
        self.root = root
        self.owner = owner
        self.fail_after_progress = fail_after_progress

    def run(self, context: ContextPackage) -> StageResult:
        task = FileTaskStore(self.root).load(context.task_id)
        claim = task.metadata["scheduler_claim"]
        attempt_id = str(claim["attempt_id"])
        worker_instance_id = str(claim["worker_instance_id"])
        registry = WorkerProcessRegistry(self.root)
        runtime_executable = str(getattr(sys, "_base_executable", sys.executable) or sys.executable)
        registry.register_running(
            task_id=context.task_id,
            worker_id=self.owner,
            worker_instance_id=worker_instance_id,
            attempt_id=attempt_id,
            pid=os.getpid(),
            server_instance_id=str(claim["server_instance_id"]),
            lease_generation=claim["lease_generation"],
            queue_generation=claim["queue_generation"],
            argv=[runtime_executable, *sys.argv],
            executable=runtime_executable,
        )
        event_store = FileEventStore(self.root)
        event_store.append(
            RunEvent(
                task_id=context.task_id,
                stage_id=context.stage_id,
                stage_run_id=attempt_id,
                event_type="worker_stage_progress",
                message=f"{self.owner} running real scheduler stage",
                lifecycle_source="workflow_scheduler",
                metadata={
                "worker_id": self.owner,
                "lease_owner": claim["lease_owner"],
                "lease_generation": claim["lease_generation"],
                "queue_generation": claim["queue_generation"],
                "pid": os.getpid(),
                "worker_instance_id": worker_instance_id,
                },
            )
        )
        time.sleep(float(os.environ.get("P103_WORKER_SLEEP_SECONDS", "4")))
        if self.fail_after_progress:
            registry.mark_terminal(attempt_id, lifecycle_state="crashed", exit_code=88, exit_reason="forced_crash_after_progress")
            os._exit(88)
        return StageResult(
            task_id=context.task_id,
            stage_id=context.stage_id,
            status=StageResultStatus.SUCCESS,
            artifacts=[
                Artifact(
                    task_id=context.task_id,
                    artifact_id=f"{context.stage_id}-worker_result",
                    stage_id=context.stage_id,
                    name="worker_result",
                    kind="worker_result",
                    schema="worker_result",
                    content={"worker_id": self.owner, "pid": os.getpid()},
                )
            ],
            message=f"{self.owner} completed",
        )


def _run_worker(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    scheduler = WorkflowScheduler(
        root=root,
        workflow=WORKFLOW,
        runners={"p103_worker": P103WorkerRunner(root, args.owner, args.fail_after_progress)},
        config=SchedulerConfig(max_active_tasks=1, lease_seconds=args.lease_seconds, heartbeat_interval_seconds=1),
    )
    started = _utc()
    report = scheduler.run_until_idle(owner=args.owner)
    _write_json(
        Path(args.meta),
        {
            "owner": args.owner,
            "pid": os.getpid(),
            "started_at": started,
            "ended_at": _utc(),
            "command": sys.argv,
            "report": report.to_dict(),
        },
    )
    return 0


def _run_late_worker(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    claim = json.loads(Path(args.claim).read_text(encoding="utf-8"))
    fence = WorkerSubmissionFence(root)
    task = FileTaskStore(root).load(claim["task_id"])
    checkpoint_path = root / claim["task_id"] / "checkpoint.json"
    checkpoint_before = checkpoint_path.read_text(encoding="utf-8")
    artifact_dir = root / claim["task_id"] / "artifacts"
    artifacts_before = sorted(path.name for path in artifact_dir.glob("*.json")) if artifact_dir.exists() else []
    results = {}

    def state_hashes() -> dict:
        task_root = root / claim["task_id"]
        return {
            "queue_json": _sha256_path(root / "_scheduler" / "queue.json"),
            "task_json": _sha256_path(task_root / "task.json"),
            "checkpoint_json": _sha256_path(task_root / "checkpoint.json"),
            "artifact_manifest_jsonl": _sha256_path(task_root / "artifact-manifest.jsonl"),
            "artifact_commit_ledger_jsonl": _sha256_path(task_root / "artifact-commit-ledger.jsonl"),
            "artifact_receipt_worker_result": _sha256_path(task_root / "artifact-receipts" / "work-worker_result.json"),
            "late_worker_artifact_receipt": _sha256_path(task_root / "artifact-receipts" / "late-worker-a-artifact.json"),
            "late_worker_artifact": _sha256_path(task_root / "artifacts" / "late-worker-a-artifact.json"),
            "event_store_jsonl": _sha256_path(task_root / "events" / "events.jsonl"),
        }

    def attempt(name: str, func) -> None:
        before_hashes = state_hashes()
        before_event_ids = {event.event_id for event in FileEventStore(root).list(claim["task_id"])}
        try:
            func()
            rejected = False
            error = ""
        except Exception as exc:
            rejected = True
            error = str(exc)
        after_hashes = state_hashes()
        after_events = [event.to_dict() for event in FileEventStore(root).list(claim["task_id"])]
        new_events = [event for event in after_events if event.get("event_id") not in before_event_ids]
        changed_hashes = [
            key
            for key in before_hashes
            if before_hashes[key].get("sha256") != after_hashes[key].get("sha256")
            or before_hashes[key].get("exists") != after_hashes[key].get("exists")
        ]
        results[name] = {
            "rejected": rejected,
            "error": error,
            "before_hashes": before_hashes,
            "after_hashes": after_hashes,
            "changed_hashes": changed_hashes,
            "new_event_ids": [str(event.get("event_id") or "") for event in new_events],
            "new_events": new_events,
        }

    attempt("stage_result", lambda: fence.submit_stage_result(task, **claim))
    attempt("queue_complete", lambda: fence.mark_queue(status="completed", **claim))
    attempt(
        "checkpoint_update",
        lambda: fence.save_checkpoint(
            TaskCheckpoint(task_id=claim["task_id"], workflow_id=WORKFLOW["workflow_id"], current_stage="done", status=TaskStatus.COMPLETED),
            **claim,
        ),
    )
    attempt(
        "artifact_commit",
        lambda: fence.write_artifact(
            Artifact(
                task_id=claim["task_id"],
                artifact_id="late-worker-a-artifact",
                stage_id="work",
                name="late-worker-a-artifact",
                kind="late_worker",
                schema="worker_result",
                content={"worker_id": claim["worker_id"]},
            ),
            **claim,
        ),
    )
    checkpoint_after = checkpoint_path.read_text(encoding="utf-8")
    artifacts_after = sorted(path.name for path in artifact_dir.glob("*.json")) if artifact_dir.exists() else []
    events = [event.to_dict() for event in FileEventStore(root).list(claim["task_id"]) if event.event_type == "stale_worker_submission_rejected"]
    payload = {
        "pid": os.getpid(),
        "command": [sys.executable, *sys.argv],
        "started_at": args.started_at,
        "ended_at": _utc(),
        "claim": claim,
        "results": results,
        "all_rejected": all(item["rejected"] for item in results.values()),
        "checkpoint_unchanged": checkpoint_before == checkpoint_after,
        "artifact_store_unchanged": artifacts_before == artifacts_after,
        "rejection_event_count": len(events),
        "rejection_events": events,
    }
    _write_json(Path(args.meta), payload)
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if payload["all_rejected"] and payload["checkpoint_unchanged"] and payload["artifact_store_unchanged"] and len(events) >= 4 else 1


def _http_json(url: str) -> dict:
    with request.urlopen(url, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def _capture_sse(server_url: str, output_path: Path, stop_event: threading.Event) -> None:
    stream = {
        "first_stream_connected_at": _utc(),
        "first_stream_ended_at": "",
        "reconnect_started_at": "",
        "reconnect_ended_at": "",
        "reconnect_cursor": "",
        "events": [],
        "reconnect_events": [],
        "duplicate_count": 0,
        "error": "",
    }
    seen: set[str] = set()

    def read_stream(url: str, events_key: str, timeout: int) -> None:
        with request.urlopen(url, timeout=timeout) as response:
            current: dict[str, str] = {}
            for raw in response:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    if current:
                        event_id = current.get("id", "")
                        event_type = current.get("event", "")
                        data = current.get("data", "")
                        duplicate = bool(event_id and event_id in seen)
                        if event_id:
                            seen.add(event_id)
                        if duplicate:
                            stream["duplicate_count"] += 1
                        stream[events_key].append(
                            {
                                "callback_at": _utc(),
                                "event_id": event_id,
                                "event_type": event_type,
                                "duplicate": duplicate,
                                "data": data,
                                "data_excerpt": data[:800],
                            }
                        )
                        current = {}
                    continue
                if line.startswith("id:"):
                    current["id"] = line[3:].strip()
                elif line.startswith("event:"):
                    current["event"] = line[6:].strip()
                elif line.startswith("data:"):
                    current["data"] = current.get("data", "") + line[5:].strip()

    try:
        read_stream(server_url + "/api/events/stream?since=0&timeout=35", "events", 45)
        stream["first_stream_ended_at"] = _utc()
        event_ids = [item.get("event_id") for item in stream["events"] if item.get("event_id")]
        stream["reconnect_cursor"] = str(event_ids[-1]) if event_ids else "0"
        stream["reconnect_started_at"] = _utc()
        read_stream(server_url + f"/api/events/stream?since={stream['reconnect_cursor']}&timeout=2", "reconnect_events", 8)
    except Exception as exc:
        stream["error"] = str(exc)
    finally:
        if not stream["first_stream_ended_at"]:
            stream["first_stream_ended_at"] = _utc()
        stream["reconnect_ended_at"] = _utc()
        stream["callback_before_stream_end"] = all(
            str(item.get("callback_at") or "") < stream["first_stream_ended_at"]
            for item in stream["events"]
        )
        _write_json(output_path, stream)


def _snapshot(root: Path, server_url: str, name: str) -> dict:
    payload = _http_json(server_url + "/api/scheduler")["payload"]
    _write_json(root / "_evidence" / f"{name}.scheduler.json", payload)
    return payload


def _capture_desktop_window(path: Path, process_id: int | None = None, window_title: str = "Agent Workflow Desktop") -> dict:
    process_selector = (
        f"$proc = Get-Process -Id {process_id} -ErrorAction Stop"
        if process_id is not None
        else f"$proc = Get-Process | Where-Object {{ $_.MainWindowTitle -eq '{window_title}' }} | Select-Object -First 1"
    )
    script = rf"""
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class Win {{
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
}}
public struct RECT {{ public int Left; public int Top; public int Right; public int Bottom; }}
"@
{process_selector}
if (-not $proc) {{ throw 'Agent Workflow Desktop window not found' }}
if ($proc.MainWindowTitle -ne '{window_title}') {{ throw "unexpected window title: $($proc.MainWindowTitle)" }}
$rect = New-Object RECT
[Win]::SetForegroundWindow($proc.MainWindowHandle) | Out-Null
Start-Sleep -Milliseconds 500
[Win]::GetWindowRect($proc.MainWindowHandle, [ref]$rect) | Out-Null
$width = $rect.Right - $rect.Left
$height = $rect.Bottom - $rect.Top
$bmp = New-Object System.Drawing.Bitmap $width, $height
$graphics = [System.Drawing.Graphics]::FromImage($bmp)
$graphics.CopyFromScreen($rect.Left, $rect.Top, 0, 0, $bmp.Size)
$bmp.Save('{path}', [System.Drawing.Imaging.ImageFormat]::Png)
$graphics.Dispose()
$bmp.Dispose()
[Console]::WriteLine((@{{ path='{path}'; pid=$proc.Id; title=$proc.MainWindowTitle; left=$rect.Left; top=$rect.Top; width=$width; height=$height }} | ConvertTo-Json -Compress))
"""
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    if result.returncode != 0:
        return {"captured": False, "path": str(path), "returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
    payload = json.loads(result.stdout.strip())
    payload["captured"] = True
    return payload


def _read_json_retry(path: Path, attempts: int = 10) -> dict:
    for _ in range(attempts):
        if path.exists() and path.stat().st_size:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                time.sleep(0.1)
                continue
        time.sleep(0.1)
    return {}


def _wait_ui_snapshot(ui_snapshot_path: Path, output_path: Path, *, expected_status: str, expected_lease: str, attempts: int = 30) -> dict:
    latest = {}
    for _ in range(attempts):
        latest = _read_json_retry(ui_snapshot_path)
        rows = latest.get("scheduler_rows", [])
        if any(len(row) >= 5 and row[1] == expected_status and row[4] == expected_lease for row in rows):
            break
        time.sleep(0.2)
    _write_json(output_path, latest)
    return latest


def _desktop_once(root: Path, server_url: str, output_path: Path) -> dict:
    payload = run_once(DesktopClientConfig(run_root=root, server_url=server_url, initial_tab="Scheduler"))
    _write_json(output_path, payload)
    return payload


def _freeze_store_snapshot(root: Path, task_id: str, name: str) -> dict:
    evidence_dir = root / "_evidence"
    task_root = root / task_id
    sources = {
        "queue": root / "_scheduler" / "queue.json",
        "task": task_root / "task.json",
        "checkpoint": task_root / "checkpoint.json",
        "registry": root / "_scheduler" / "child-process-registry.json",
        "events": task_root / "events" / "events.jsonl",
    }
    frozen: dict[str, dict] = {}
    for label, source in sources.items():
        suffix = "jsonl" if source.suffix == ".jsonl" else "json"
        target = evidence_dir / f"{name}.{label}.{suffix}"
        if source.exists():
            shutil.copy2(source, target)
        frozen[label] = {
            "source": str(source.resolve()),
            "frozen_path": str(target.resolve()),
            **_sha256_path(target),
        }
    return frozen


def _record_state(
    evidence: dict,
    root: Path,
    server_url: str,
    name: str,
    ui_snapshot_path: Path,
    *,
    expected_status: str,
    expected_lease: str,
) -> dict:
    app = _snapshot(root, server_url, name)
    desktop = _desktop_once(root, server_url, root / "_evidence" / f"{name}.desktop-once.json")
    ui = _wait_ui_snapshot(
        ui_snapshot_path,
        root / "_evidence" / f"{name}.ui-snapshot.json",
        expected_status=expected_status,
        expected_lease=expected_lease,
    )
    evidence.setdefault("desktop_once", {})[name] = desktop
    evidence.setdefault("ui_snapshots", {})[name] = ui
    task_id = ""
    rows = app.get("queue_records", [])
    if rows:
        task_id = str(rows[0].get("task_id") or "")
    if task_id:
        evidence.setdefault("store_snapshots", {})[name] = _freeze_store_snapshot(root, task_id, name)
    return app


def _row_from_store_snapshot(store_snapshot: dict) -> dict:
    queue_path = store_snapshot.get("queue", {}).get("frozen_path", "")
    task_path = store_snapshot.get("task", {}).get("frozen_path", "")
    if not queue_path:
        return {}
    payload = json.loads(Path(queue_path).read_text(encoding="utf-8"))
    rows = payload.get("records", [])
    if not rows:
        return {}
    row = rows[0]
    task_payload = json.loads(Path(task_path).read_text(encoding="utf-8")) if task_path else {}
    lease_owner = str(row.get("lease_owner") or "")
    return {
        "task_id": str(row.get("task_id") or ""),
        "queue_status": str(row.get("status") or ""),
        "stage": str(task_payload.get("current_stage") or ""),
        "worker": lease_owner,
        "lease": "active" if lease_owner else "none",
        "attempts": str(row.get("attempts") or 0),
    }


def _row_from_scheduler(snapshot: dict) -> dict:
    rows = snapshot.get("queue_records", [])
    if not rows:
        return {}
    row = rows[0]
    task_id = str(row.get("task_id") or "")
    event_count = 0
    for event in snapshot.get("scheduler_events", []):
        if str(event.get("task_id") or "") == task_id:
            event_count += 1
    return {
        "task_id": task_id,
        "queue_status": str(row.get("status") or ""),
        "stage": str(row.get("current_stage") or ""),
        "worker": str(row.get("worker_id") or ""),
        "lease": str(row.get("lease_state") or ""),
        "attempts": str(row.get("attempts") or 0),
        "events": str(event_count),
    }


def _row_from_ui(snapshot: dict) -> dict:
    rows = snapshot.get("scheduler_rows", [])
    if not rows:
        return {}
    row = list(rows[0])
    while len(row) < 7:
        row.append("")
    return {
        "task_id": str(row[0]),
        "queue_status": str(row[1]),
        "stage": str(row[2]),
        "worker": str(row[3]),
        "lease": str(row[4]),
        "attempts": str(row[5]),
        "events": str(row[6]),
    }


def _write_comparison(root: Path, evidence: dict) -> dict:
    comparisons = []
    differences = []
    for name, app_snapshot in evidence.get("snapshots", {}).items():
        store_snapshot = evidence.get("store_snapshots", {}).get(name, {})
        store_ref = store_snapshot.get("queue", {}).get("frozen_path", "")
        store_value = _row_from_store_snapshot(store_snapshot)
        app_value = _row_from_scheduler(app_snapshot)
        desktop_value = _row_from_scheduler(evidence.get("desktop_once", {}).get(name, {}).get("scheduler", {}))
        ui_value = _row_from_ui(evidence.get("ui_snapshots", {}).get(name, {}))
        for field in ("task_id", "queue_status", "stage", "worker", "lease", "attempts"):
            equal = store_value.get(field) == app_value.get(field) == desktop_value.get(field) == ui_value.get(field)
            store_source = f"{name}.task.json" if field == "stage" else f"{name}.queue.json"
            item = {
                "snapshot": name,
                "path": field,
                "store_value": store_value.get(field, ""),
                "app_server_value": app_value.get(field, ""),
                "desktop_value": desktop_value.get(field, ""),
                "ui_value": ui_value.get(field, ""),
                "equal": equal,
                "source_ref": {
                    "store": store_source,
                    "app_server": f"{name}.scheduler.json",
                    "desktop": f"{name}.desktop-once.json",
                    "ui": f"{name}.ui-snapshot.json",
                },
            }
            comparisons.append(item)
            if not equal:
                differences.append(item)
    payload = {"comparisons": comparisons, "differences": differences, "changed_count": len(differences)}
    _write_json(root / "_evidence" / "five-point-comparison.json", payload)
    return payload


def _main(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    if root.exists():
        import shutil

        shutil.rmtree(root)
    root.mkdir(parents=True)
    _write_trusted_server_instance(root, "server-p103-a16")
    task_id = "common-park-p103-a15-real-worker"
    task = TaskSession(task_id=task_id, current_stage="work", metadata={"title": "P1-03 A15 real worker pool"})
    FileTaskStore(root).create(task)
    FileCheckpointStore(root).save(TaskCheckpoint(task_id=task_id, workflow_id=WORKFLOW["workflow_id"], current_stage="work", status=TaskStatus.PENDING))
    FilePersistentTaskQueue(root).enqueue(task, project_key="common-park", task_store=FileTaskStore(root))
    server = build_server(AppServerConfig(run_root=root, port=args.port))
    import threading

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server_url = f"http://127.0.0.1:{args.port}"
    evidence = {"run_root": str(root), "server_url": server_url, "snapshots": {}}
    sse_stop = threading.Event()
    sse_path = root / "_evidence" / "live-sse.json"
    sse_thread = threading.Thread(target=_capture_sse, args=(server_url, sse_path, sse_stop), daemon=True)
    sse_thread.start()
    ui_snapshot_path = root / "_evidence" / "scheduler-ui-snapshot.json"
    desktop_env = os.environ.copy()
    desktop_env["PYTHONPATH"] = str(Path.cwd() / "src")
    desktop_env["AGENT_WORKFLOW_DESKTOP_UI_SNAPSHOT_PATH"] = str(ui_snapshot_path)
    desktop_window_title = f"Agent Workflow Desktop P103 {args.port}"
    desktop_env["AGENT_WORKFLOW_DESKTOP_WINDOW_TITLE"] = desktop_window_title
    desktop_client_command = [sys.executable, "-m", "agent_workflow_sdk.desktop.client", "--run-root", str(root), "--server-url", server_url, "--initial-tab", "Scheduler"]
    desktop_client = subprocess.Popen(desktop_client_command, cwd=Path.cwd(), env=desktop_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    time.sleep(1.5)
    try:
        evidence["snapshots"]["01-queued"] = _record_state(evidence, root, server_url, "01-queued", ui_snapshot_path, expected_status="queued", expected_lease="none")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path.cwd() / "src")
        env["P103_WORKER_SLEEP_SECONDS"] = "5"
        env["AGENT_WORKFLOW_SCHEDULER_SERVER_INSTANCE_ID"] = "server-p103-a16"
        worker_a_out = root / "_evidence" / "worker-a.stdout.txt"
        worker_a_err = root / "_evidence" / "worker-a.stderr.txt"
        worker_a_meta = root / "_evidence" / "worker-a.meta.json"
        with worker_a_out.open("w", encoding="utf-8") as out, worker_a_err.open("w", encoding="utf-8") as err:
            worker_a_command = [sys.executable, __file__, "worker", "--root", str(root), "--owner", "worker-a", "--meta", str(worker_a_meta), "--fail-after-progress", "--lease-seconds", "2"]
            worker_a = subprocess.Popen(
                worker_a_command,
                cwd=Path.cwd(),
                env=env,
                stdout=out,
                stderr=err,
                text=True,
            )
            time.sleep(1.5)
            evidence["snapshots"]["02-running-a"] = _record_state(evidence, root, server_url, "02-running-a", ui_snapshot_path, expected_status="running", expected_lease="active")
            worker_a.wait(timeout=20)
        registry_a = json.loads((root / "_scheduler" / "child-process-registry.json").read_text(encoding="utf-8"))
        worker_a_record = next(item for item in registry_a["records"] if item["worker_id"] == "worker-a")
        late_claim = {
            "task_id": worker_a_record["task_id"],
            "worker_id": worker_a_record["worker_id"],
            "worker_instance_id": worker_a_record["worker_instance_id"],
            "attempt_id": worker_a_record["attempt_id"],
            "lease_generation": worker_a_record["lease_generation"],
            "queue_generation": worker_a_record["queue_generation"],
            "server_instance_id": worker_a_record["server_instance_id"],
        }
        late_claim_path = root / "_evidence" / "late-worker-a-claim.json"
        _write_json(late_claim_path, late_claim)
        _write_json(root / "_evidence" / "worker-a.parent-meta.json", {"command": worker_a_command, "pid": worker_a.pid, "returncode": worker_a.returncode, "stdout_path": str(worker_a_out), "stderr_path": str(worker_a_err), "meta_path": str(worker_a_meta), "ended_at": _utc(), "claim": late_claim})
        time.sleep(2.4)
        recovered_tasks = FilePersistentTaskQueue(root).recover_expired_leases()
        evidence["recovered_tasks_before_worker_b"] = recovered_tasks
        FileEventStore(root).append(
            RunEvent(
                task_id=task_id,
                stage_id="scheduler",
                stage_run_id="",
                event_type="lease_expired",
                message="expired lease recovered before worker-b claim",
                metadata={"worker_id": "worker-a"},
            )
        )
        evidence["snapshots"]["03-recovered-after-a"] = _record_state(evidence, root, server_url, "03-recovered-after-a", ui_snapshot_path, expected_status="queued", expected_lease="none")
        worker_b_out = root / "_evidence" / "worker-b.stdout.txt"
        worker_b_err = root / "_evidence" / "worker-b.stderr.txt"
        worker_b_meta = root / "_evidence" / "worker-b.meta.json"
        with worker_b_out.open("w", encoding="utf-8") as out, worker_b_err.open("w", encoding="utf-8") as err:
            worker_b_command = [sys.executable, __file__, "worker", "--root", str(root), "--owner", "worker-b", "--meta", str(worker_b_meta), "--lease-seconds", "10"]
            worker_b = subprocess.Popen(
                worker_b_command,
                cwd=Path.cwd(),
                env=env,
                stdout=out,
                stderr=err,
                text=True,
            )
            time.sleep(1.5)
            evidence["snapshots"]["04-running-b"] = _record_state(evidence, root, server_url, "04-running-b", ui_snapshot_path, expected_status="running", expected_lease="active")
            evidence["active_scheduler_ui_snapshot"] = evidence.get("ui_snapshots", {}).get("04-running-b", {})
            time.sleep(2.0)
            active_screenshot = root / "_evidence" / "active-scheduler-ui.png"
            evidence["active_scheduler_ui_screenshot"] = _capture_desktop_window(active_screenshot, window_title=desktop_window_title)
            late_out = root / "_evidence" / "late-worker-a.stdout.txt"
            late_err = root / "_evidence" / "late-worker-a.stderr.txt"
            late_meta = root / "_evidence" / "late-worker-a.meta.json"
            late_command = [sys.executable, __file__, "late-worker", "--root", str(root), "--claim", str(late_claim_path), "--meta", str(late_meta), "--started-at", _utc()]
            with late_out.open("w", encoding="utf-8") as late_stdout, late_err.open("w", encoding="utf-8") as late_stderr:
                late_worker = subprocess.Popen(late_command, cwd=Path.cwd(), env=env, stdout=late_stdout, stderr=late_stderr, text=True)
                late_worker.wait(timeout=20)
            worker_b.wait(timeout=30)
        _write_json(root / "_evidence" / "worker-b.parent-meta.json", {"command": worker_b_command, "pid": worker_b.pid, "returncode": worker_b.returncode, "stdout_path": str(worker_b_out), "stderr_path": str(worker_b_err), "meta_path": str(worker_b_meta), "ended_at": _utc()})
        _write_json(root / "_evidence" / "late-worker-a.parent-meta.json", {"command": late_command, "pid": late_worker.pid, "returncode": late_worker.returncode, "stdout_path": str(late_out), "stderr_path": str(late_err), "meta_path": str(late_meta), "ended_at": _utc(), "claim": late_claim})
        evidence["snapshots"]["05-completed"] = _record_state(evidence, root, server_url, "05-completed", ui_snapshot_path, expected_status="completed", expected_lease="none")
        time.sleep(1.0)
        evidence["completed_scheduler_ui_snapshot"] = _read_json_retry(ui_snapshot_path)
        task_final = FileTaskStore(root).load(task_id)
        queue_final = FilePersistentTaskQueue(root).list_records()[0]
        events = [event.to_dict() for event in FileEventStore(root).list(task_id)]
        evidence["worker_a_returncode"] = worker_a.returncode
        evidence["worker_b_returncode"] = worker_b.returncode
        evidence["late_worker_a_returncode"] = late_worker.returncode
        evidence["late_worker_a"] = json.loads(late_meta.read_text(encoding="utf-8"))
        sse_stop.set()
        sse_thread.join(timeout=25)
        evidence["live_sse"] = json.loads(sse_path.read_text(encoding="utf-8")) if sse_path.exists() else {}
        evidence["task"] = task_final.to_dict()
        evidence["queue"] = queue_final.to_dict()
        evidence["events"] = events
        sse_event_payloads = [
            json.loads(item.get("data") or "{}")
            for item in evidence.get("live_sse", {}).get("events", [])
            if item.get("event_type") == "run_event" and item.get("data")
        ]
        sse_callbacks_by_event_id = {
            json.loads(item.get("data") or "{}").get("event_id"): item.get("callback_at")
            for item in evidence.get("live_sse", {}).get("events", [])
            if item.get("event_type") == "run_event" and item.get("data")
        }
        sse_event_types = [str(item.get("event_type") or "") for item in sse_event_payloads]
        late_hash_valid = all(
            set(item.get("changed_hashes", [])) <= {"event_store_jsonl"}
            for item in evidence.get("late_worker_a", {}).get("results", {}).values()
        )
        evidence["comparison"] = _write_comparison(root, evidence)
        evidence["assertions"] = {
            "worker_a_crashed": worker_a.returncode == 88,
            "worker_b_completed": worker_b.returncode == 0,
            "late_worker_a_rejected": late_worker.returncode == 0 and evidence["late_worker_a"]["all_rejected"],
            "active_scheduler_ui_screenshot": bool(evidence.get("active_scheduler_ui_screenshot", {}).get("captured")),
            "active_scheduler_ui_has_running_active": any(
                len(row) >= 5 and row[1] == "running" and row[4] == "active"
                for row in evidence.get("active_scheduler_ui_snapshot", {}).get("scheduler_rows", [])
            ),
            "attempts_incremented": queue_final.attempts >= 2,
            "task_completed": task_final.status is TaskStatus.COMPLETED,
            "stage_runs_present": len(task_final.stage_runs) >= 1,
            "active_worker_snapshot_present": evidence["snapshots"]["02-running-a"]["active_worker_count"] == 1 or evidence["snapshots"]["04-running-b"]["active_worker_count"] == 1,
            "recovered_snapshot_before_worker_b": bool(recovered_tasks) and evidence["snapshots"]["03-recovered-after-a"]["queue_records"][0]["status"] == "queued",
            "live_sse_captured": bool(evidence.get("live_sse", {}).get("events")),
            "live_sse_has_late_rejections": sse_event_types.count("stale_worker_submission_rejected") >= 4,
            "live_sse_has_completed": "scheduler_task_completed" in sse_event_types,
            "live_sse_completed_before_stream_end": any(
                item.get("event_type") == "scheduler_task_completed"
                and str(sse_callbacks_by_event_id.get(item.get("event_id")) or "") < str(evidence.get("live_sse", {}).get("first_stream_ended_at") or "")
                for item in sse_event_payloads
            ),
            "live_sse_reconnect_duplicate_zero": evidence.get("live_sse", {}).get("duplicate_count") == 0 and "reconnect_cursor" in evidence.get("live_sse", {}),
            "store_snapshots_frozen_count": len(evidence.get("store_snapshots", {})) == 5,
            "store_snapshot_queue_refs_are_distinct": len({evidence.get("store_snapshots", {}).get(name, {}).get("queue", {}).get("frozen_path", "") for name in evidence.get("store_snapshots", {})}) == 5,
            "late_worker_hash_diff_only_events": late_hash_valid,
            "five_point_comparison_changed_count_zero": evidence["comparison"]["changed_count"] == 0,
        }
    finally:
        sse_stop.set()
        try:
            desktop_client.terminate()
            desktop_client.wait(timeout=5)
        except Exception:
            pass
        server.shutdown()
        server.server_close()
    _write_json(root / "_evidence" / "final-evidence.json", evidence)
    print(json.dumps(evidence["assertions"], indent=2, sort_keys=True))
    return 0 if all(evidence["assertions"].values()) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    main_parser = sub.add_parser("run")
    main_parser.add_argument("--root", required=True)
    main_parser.add_argument("--port", type=int, default=18835)
    worker = sub.add_parser("worker")
    worker.add_argument("--root", required=True)
    worker.add_argument("--owner", required=True)
    worker.add_argument("--meta", required=True)
    worker.add_argument("--fail-after-progress", action="store_true")
    worker.add_argument("--lease-seconds", type=int, default=10)
    late_worker = sub.add_parser("late-worker")
    late_worker.add_argument("--root", required=True)
    late_worker.add_argument("--claim", required=True)
    late_worker.add_argument("--meta", required=True)
    late_worker.add_argument("--started-at", required=True)
    args = parser.parse_args()
    if args.command == "worker":
        return _run_worker(args)
    if args.command == "late-worker":
        return _run_late_worker(args)
    return _main(args)


if __name__ == "__main__":
    raise SystemExit(main())
