from __future__ import annotations

import argparse
import json
import os
import queue
import threading
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib import request
from urllib.parse import urlparse
from urllib.error import URLError


@dataclass(slots=True)
class DesktopClientConfig:
    run_root: Path
    server_url: str = "http://127.0.0.1:8765"
    auto_start_server: bool = False
    seed_demo_task: bool = False
    detail_task_id: str = ""
    initial_tab: str = ""


class AppServerUnavailable(RuntimeError):
    pass


class AppServerScopeMismatch(RuntimeError):
    pass


class IncompatibleAppServer(RuntimeError):
    pass


def _is_loopback_url(server_url: str) -> bool:
    host = urlparse(server_url).hostname or ""
    return host in {"127.0.0.1", "localhost", "::1"}


def _read_json(url: str, *, timeout: float = 5.0) -> dict:
    with request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_task_list(server_url: str, *, request_id: str = "") -> dict:
    suffix = f"?request_id={request_id}" if request_id else ""
    return _read_json(server_url.rstrip("/") + "/api/tasks" + suffix)


def fetch_task_detail(server_url: str, task_id: str) -> dict:
    return _read_json(server_url.rstrip("/") + f"/api/tasks/{task_id}")


def fetch_event_replay(server_url: str, *, since: int = 0) -> dict:
    return _read_json(server_url.rstrip("/") + f"/api/events?since={since}")


def fetch_desktop_paths(server_url: str) -> dict:
    return _read_json(server_url.rstrip("/") + "/api/desktop/paths")


def fetch_projects(server_url: str) -> dict:
    return _read_json(server_url.rstrip("/") + "/api/projects")


def fetch_sessions(server_url: str) -> dict:
    return _read_json(server_url.rstrip("/") + "/api/sessions")


def fetch_conversations(server_url: str) -> dict:
    return _read_json(server_url.rstrip("/") + "/api/conversations")


def fetch_conversation_detail(server_url: str, conversation_id: str) -> dict:
    return _read_json(server_url.rstrip("/") + f"/api/conversations/{conversation_id}")


def post_json(server_url: str, path: str, payload: dict, *, timeout: float = 15.0) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = request.Request(
        server_url.rstrip("/") + path,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def create_conversation(server_url: str, *, conversation_id: str = "", message: str = "", idempotency_key: str = "") -> dict:
    payload = {"conversation_id": conversation_id, "message": message}
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key
    return post_json(server_url, "/api/conversations", payload, timeout=2.0)


def send_conversation_message(server_url: str, conversation_id: str, message: str, *, idempotency_key: str = "") -> dict:
    payload = {"message": message}
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key
    return post_json(server_url, f"/api/conversations/{conversation_id}/messages", payload, timeout=2.0)


def fetch_processes(server_url: str) -> dict:
    return _read_json(server_url.rstrip("/") + "/api/processes")


def fetch_scheduler(server_url: str) -> dict:
    return _read_json(server_url.rstrip("/") + "/api/scheduler")


def iter_sse_events(
    server_url: str,
    *,
    since: int = 0,
    timeout_seconds: float = 5.0,
    stop_event: threading.Event | None = None,
    received_event_ids: set[str] | None = None,
):
    session = SseStreamSession(
        server_url,
        since=since,
        timeout_seconds=timeout_seconds,
        stop_event=stop_event,
        received_event_ids=received_event_ids,
    )
    yield from session.events()


class SseStreamSession:
    def __init__(
        self,
        server_url: str,
        *,
        since: int = 0,
        timeout_seconds: float = 5.0,
        stop_event: threading.Event | None = None,
        received_event_ids: set[str] | None = None,
    ) -> None:
        self.server_url = server_url
        self.since = since
        self.timeout_seconds = timeout_seconds
        self.stop_event = stop_event or threading.Event()
        self.received_event_ids = received_event_ids
        self._response = None
        self._lock = threading.Lock()

    def close(self) -> None:
        self.stop_event.set()
        with self._lock:
            response = self._response
        if response is not None:
            response.close()

    def events(self):
        url = self.server_url.rstrip("/") + f"/api/events/stream?since={self.since}&timeout={self.timeout_seconds}"
        with request.urlopen(url, timeout=self.timeout_seconds + 2.0) as response:
            with self._lock:
                self._response = response
            try:
                yield from self._read_response(response)
            except Exception:
                if not self.stop_event.is_set():
                    raise
            finally:
                with self._lock:
                    self._response = None

    def _read_response(self, response):
        event_name = ""
        data_lines: list[str] = []
        while not self.stop_event.is_set():
            raw = response.readline()
            if not raw:
                break
            line = raw.decode("utf-8").rstrip("\r\n")
            if line == "":
                if event_name == "run_event" and data_lines:
                    payload = json.loads("\n".join(data_lines))
                    event_id = str(payload.get("event_id") or "")
                    if self.received_event_ids is not None and event_id:
                        if event_id in self.received_event_ids:
                            event_name = ""
                            data_lines = []
                            continue
                        self.received_event_ids.add(event_id)
                    yield payload
                event_name = ""
                data_lines = []
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())


def read_event_stream(server_url: str, *, since: int = 0, timeout_seconds: float = 5.0) -> list[dict]:
    return list(iter_sse_events(server_url, since=since, timeout_seconds=timeout_seconds))


def start_app_server(config: DesktopClientConfig) -> subprocess.Popen:
    parsed_port = config.server_url.rsplit(":", 1)[-1]
    port = int(parsed_port) if parsed_port.isdigit() else 8765
    command = [
            sys.executable,
            "-m",
            "agent_workflow_sdk.desktop.app_server",
            "--run-root",
            str(config.run_root),
            "--port",
            str(port),
        ]
    if config.seed_demo_task:
        command.append("--seed-demo-task")
    return subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )


def stop_owned_server(server_process: subprocess.Popen | None) -> None:
    if server_process is None or server_process.poll() is not None:
        return
    server_process.terminate()
    try:
        server_process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        server_process.kill()
        server_process.wait(timeout=5)


def wait_for_server(server_url: str, *, run_root: Path, timeout_seconds: float = 10.0) -> dict:
    if not _is_loopback_url(server_url):
        raise AppServerScopeMismatch(f"SERVER_SCOPE_MISMATCH: server_url must be loopback: {server_url}")
    deadline = time.monotonic() + timeout_seconds
    last_error = ""
    while time.monotonic() < deadline:
        try:
            health = _read_json(server_url.rstrip("/") + "/health", timeout=1.0)
            payload = health.get("payload", {})
            if payload.get("server_name") != "agent_workflow_app_server":
                raise IncompatibleAppServer("INCOMPATIBLE_APP_SERVER: missing server_name")
            if payload.get("protocol_version") != "awf-desktop.v1":
                raise IncompatibleAppServer("INCOMPATIBLE_APP_SERVER: protocol mismatch")
            if payload.get("loopback_only") is not True:
                raise IncompatibleAppServer("INCOMPATIBLE_APP_SERVER: loopback_only missing")
            actual_root = Path(str(payload.get("run_root") or "")).resolve()
            expected_root = run_root.resolve()
            if actual_root != expected_root:
                raise AppServerScopeMismatch(
                    f"SERVER_SCOPE_MISMATCH: expected run_root {expected_root}, got {actual_root}"
                )
            return health
        except (OSError, URLError) as exc:
            last_error = str(exc)
            time.sleep(0.2)
    raise AppServerUnavailable(f"App Server did not become ready: {last_error}")


def run_once(config: DesktopClientConfig) -> dict:
    server_process: subprocess.Popen | None = None
    if config.auto_start_server:
        try:
            wait_for_server(config.server_url, run_root=config.run_root, timeout_seconds=1.0)
        except AppServerUnavailable:
            server_process = start_app_server(config)
    try:
        wait_for_server(config.server_url, run_root=config.run_root)
        response = fetch_task_list(config.server_url)
        tasks = response.get("payload", {}).get("tasks", [])
        payload = {
            "status": "ok",
            "server_url": config.server_url,
            "run_root": str(config.run_root),
            "task_count": len(tasks),
            "tasks": tasks,
            "desktop_paths": fetch_desktop_paths(config.server_url).get("payload", {}),
            "projects": fetch_projects(config.server_url).get("payload", {}),
            "sessions": fetch_sessions(config.server_url).get("payload", {}),
            "conversations": fetch_conversations(config.server_url).get("payload", {}),
            "processes": fetch_processes(config.server_url).get("payload", {}),
            "scheduler": fetch_scheduler(config.server_url).get("payload", {}),
            "app_server_started_by_client": server_process is not None,
        }
        if config.detail_task_id:
            payload["detail"] = fetch_task_detail(config.server_url, config.detail_task_id).get("payload", {})
        return payload
    finally:
        stop_owned_server(server_process)


def run_tk(config: DesktopClientConfig) -> int:
    import tkinter as tk
    from tkinter import ttk

    server_process: subprocess.Popen | None = None
    if config.auto_start_server:
        try:
            wait_for_server(config.server_url, run_root=config.run_root, timeout_seconds=1.0)
        except AppServerUnavailable:
            server_process = start_app_server(config)
    wait_for_server(config.server_url, run_root=config.run_root)

    root = tk.Tk()
    root.title(os.environ.get("AGENT_WORKFLOW_DESKTOP_WINDOW_TITLE", "Agent Workflow Desktop"))
    root.geometry("920x560")
    root.minsize(760, 420)
    if os.environ.get("AGENT_WORKFLOW_DESKTOP_TOPMOST") == "1":
        root.attributes("-topmost", True)

    toolbar = ttk.Frame(root, padding=8)
    toolbar.pack(fill="x")
    status_var = tk.StringVar(value=f"Connected: {config.server_url}")
    ttk.Label(toolbar, textvariable=status_var).pack(side="left")
    refresh_button = ttk.Button(toolbar, text="Refresh")
    refresh_button.pack(side="right")

    notebook = ttk.Notebook(root)
    notebook.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    task_frame = ttk.Frame(notebook)
    conversation_frame = ttk.Frame(notebook)
    project_frame = ttk.Frame(notebook)
    session_frame = ttk.Frame(notebook)
    process_frame = ttk.Frame(notebook)
    scheduler_frame = ttk.Frame(notebook)
    notebook.add(conversation_frame, text="Conversations")
    notebook.add(task_frame, text="Tasks")
    notebook.add(project_frame, text="Projects")
    notebook.add(session_frame, text="Sessions")
    notebook.add(process_frame, text="Processes")
    notebook.add(scheduler_frame, text="Scheduler")

    task_columns = ("task_id", "title", "status", "stage", "repair", "approval", "artifacts", "events")
    tree = ttk.Treeview(task_frame, columns=task_columns, show="headings")
    task_headings = {
        "task_id": "Task",
        "title": "Title",
        "status": "Status",
        "stage": "Stage",
        "repair": "Repair",
        "approval": "Approval",
        "artifacts": "Artifacts",
        "events": "Events",
    }
    task_widths = {
        "task_id": 190,
        "title": 240,
        "status": 90,
        "stage": 130,
        "repair": 100,
        "approval": 110,
        "artifacts": 80,
        "events": 80,
    }
    for column in task_columns:
        tree.heading(column, text=task_headings[column])
        tree.column(column, width=task_widths[column], stretch=column == "title")
    tree.pack(fill="both", expand=True)

    conversation_frame.columnconfigure(0, weight=1)
    conversation_frame.columnconfigure(1, weight=2)
    conversation_frame.rowconfigure(0, weight=1)
    conversation_frame.rowconfigure(1, weight=0)
    conversation_frame.rowconfigure(2, weight=0)

    conversation_tree = ttk.Treeview(
        conversation_frame,
        columns=("conversation_id", "task_id", "status", "turns"),
        show="headings",
        height=8,
    )
    for column, heading, width in (
        ("conversation_id", "Conversation", 190),
        ("task_id", "Task", 180),
        ("status", "Status", 90),
        ("turns", "Turns", 60),
    ):
        conversation_tree.heading(column, text=heading)
        conversation_tree.column(column, width=width, stretch=column == "conversation_id")
    conversation_tree.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

    transcript_text = tk.Text(conversation_frame, wrap="word", height=12)
    transcript_text.grid(row=0, column=1, sticky="nsew")
    conversation_status_var = tk.StringVar(value="Task: - | Parent: - | Status: - | Backend: -")
    ttk.Label(conversation_frame, textvariable=conversation_status_var).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))

    composer = ttk.Frame(conversation_frame)
    composer.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
    composer.columnconfigure(0, weight=1)
    message_text = tk.Text(composer, height=3, wrap="word")
    message_text.grid(row=0, column=0, sticky="ew", padx=(0, 6))
    send_button = ttk.Button(composer, text="Send")
    send_button.grid(row=0, column=1, sticky="ns", padx=(0, 4))
    new_button = ttk.Button(composer, text="New Conversation")
    new_button.grid(row=0, column=2, sticky="ns", padx=(0, 4))
    continue_button = ttk.Button(composer, text="Continue")
    continue_button.grid(row=0, column=3, sticky="ns")
    selected_conversation = tk.StringVar(value="")
    dogfood_log_path = os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_LOG_PATH", "")

    project_tree = ttk.Treeview(project_frame, columns=("project_id", "name", "workspaces"), show="headings")
    for column, heading, width in (("project_id", "Project", 220), ("name", "Name", 260), ("workspaces", "Workspaces", 120)):
        project_tree.heading(column, text=heading)
        project_tree.column(column, width=width, stretch=column == "name")
    project_tree.pack(fill="both", expand=True)

    session_tree = ttk.Treeview(
        session_frame,
        columns=("session_id", "project_id", "task_id", "status", "source_stores", "worktree"),
        show="headings",
    )
    for column, heading, width in (
        ("session_id", "Session", 180),
        ("project_id", "Project", 130),
        ("task_id", "Task", 170),
        ("status", "Status", 100),
        ("source_stores", "Sources", 210),
        ("worktree", "Worktree", 280),
    ):
        session_tree.heading(column, text=heading)
        session_tree.column(column, width=width, stretch=column == "worktree")
    session_tree.pack(fill="both", expand=True)

    process_tree = ttk.Treeview(process_frame, columns=("process_id", "pid", "status", "owner", "managed_by"), show="headings")
    for column, heading, width in (
        ("process_id", "Process", 180),
        ("pid", "PID", 100),
        ("status", "Status", 120),
        ("owner", "Owner", 160),
        ("managed_by", "Managed By", 260),
    ):
        process_tree.heading(column, text=heading)
        process_tree.column(column, width=width, stretch=column == "managed_by")
    process_tree.pack(fill="both", expand=True)

    scheduler_tree = ttk.Treeview(
        scheduler_frame,
        columns=("task_id", "queue_status", "stage", "worker", "lease", "attempts", "events"),
        show="headings",
    )
    for column, heading, width in (
        ("task_id", "Task", 190),
        ("queue_status", "Queue", 100),
        ("stage", "Stage", 150),
        ("worker", "Worker", 160),
        ("lease", "Lease", 120),
        ("attempts", "Attempts", 80),
        ("events", "Events", 80),
    ):
        scheduler_tree.heading(column, text=heading)
        scheduler_tree.column(column, width=width, stretch=column == "stage")
    scheduler_tree.pack(fill="both", expand=True)
    ui_snapshot_path = os.environ.get("AGENT_WORKFLOW_DESKTOP_UI_SNAPSHOT_PATH", "")
    ui_screenshot_dir = os.environ.get("AGENT_WORKFLOW_DESKTOP_UI_SCREENSHOT_DIR", "")
    ui_snapshot_sequence = 0

    event_queue: queue.Queue[dict] = queue.Queue()
    received_event_ids: set[str] = set()
    last_event_seq = 0

    def refresh() -> None:
        try:
            payload = fetch_task_list(config.server_url)
            tasks = payload.get("payload", {}).get("tasks", [])
            tree.delete(*tree.get_children())
            for task in tasks:
                tree.insert(
                    "",
                    "end",
                    values=(
                        task.get("task_id", ""),
                        task.get("title", ""),
                        task.get("status", ""),
                        task.get("current_stage", ""),
                        "required" if task.get("repair_required") else "",
                        task.get("approval_decision") or task.get("approval_state", ""),
                        task.get("artifact_count", 0),
                        task.get("event_count", 0),
                    ),
                )
            projects = fetch_projects(config.server_url).get("payload", {}).get("projects", [])
            project_tree.delete(*project_tree.get_children())
            for project in projects:
                project_tree.insert("", "end", values=(project.get("project_id", ""), project.get("name", ""), len(project.get("workspaces", []))))
            sessions = fetch_sessions(config.server_url).get("payload", {}).get("sessions", [])
            session_tree.delete(*session_tree.get_children())
            for session in sessions:
                session_tree.insert(
                    "",
                    "end",
                    values=(
                        session.get("session_id", ""),
                        session.get("project_id", ""),
                        session.get("task_id", ""),
                        session.get("status", ""),
                        ",".join(session.get("source_stores", [])),
                        session.get("worktree_path", "") or session.get("base_workspace", ""),
                    ),
                )
            conversations = fetch_conversations(config.server_url).get("payload", {}).get("conversations", [])
            current_selection = selected_conversation.get()
            conversation_tree.delete(*conversation_tree.get_children())
            for conversation in conversations:
                conversation_id = conversation.get("conversation_id", "")
                conversation_tree.insert(
                    "",
                    "end",
                    iid=conversation_id or None,
                    values=(
                        conversation_id,
                        conversation.get("task_id", ""),
                        conversation.get("status", ""),
                        conversation.get("turn_count", 0),
                    ),
                )
            if current_selection and current_selection in conversation_tree.get_children():
                conversation_tree.selection_set(current_selection)
                render_conversation(current_selection)
            elif conversations:
                first_id = conversations[0].get("conversation_id", "")
                if first_id:
                    selected_conversation.set(first_id)
                    conversation_tree.selection_set(first_id)
                    render_conversation(first_id)
            processes_payload = fetch_processes(config.server_url).get("payload", {})
            process_tree.delete(*process_tree.get_children())
            current_process = processes_payload.get("current", {})
            if current_process:
                process_tree.insert(
                    "",
                    "end",
                    values=(
                        current_process.get("process_id", ""),
                        current_process.get("pid", ""),
                        current_process.get("status", ""),
                        current_process.get("owner", ""),
                        current_process.get("managed_by", ""),
                    ),
                )
            for process in processes_payload.get("managed", []):
                process_tree.insert(
                    "",
                    "end",
                    values=(
                        process.get("process_id", ""),
                        process.get("pid", ""),
                        process.get("status", ""),
                        process.get("owner", ""),
                        process.get("managed_by", ""),
                    ),
                )
            scheduler_payload = fetch_scheduler(config.server_url).get("payload", {})
            scheduler_tree.delete(*scheduler_tree.get_children())
            event_count_by_task: dict[str, int] = {}
            for event in scheduler_payload.get("scheduler_events", []):
                task_id = str(event.get("task_id") or "")
                if task_id:
                    event_count_by_task[task_id] = event_count_by_task.get(task_id, 0) + 1
            for record in scheduler_payload.get("queue_records", []):
                task_id = str(record.get("task_id") or "")
                scheduler_tree.insert(
                    "",
                    "end",
                    values=(
                        task_id,
                        record.get("status", ""),
                        record.get("current_stage", ""),
                        record.get("worker_id", ""),
                        record.get("lease_state", ""),
                        record.get("attempts", 0),
                        event_count_by_task.get(task_id, 0),
                    ),
                )
            nonlocal_ui_rows = []
            for item_id in scheduler_tree.get_children():
                nonlocal_ui_rows.append(list(scheduler_tree.item(item_id, "values")))
            status_var.set(
                f"Connected: {config.server_url} - {len(tasks)} task(s), {len(projects)} project(s), {len(sessions)} session(s)"
            )
            root.update_idletasks()
            if ui_snapshot_path:
                nonlocal ui_snapshot_sequence
                ui_snapshot_sequence += 1
                snapshot_file = Path(ui_snapshot_path)
                snapshot_file.parent.mkdir(parents=True, exist_ok=True)
                snapshot_payload = {
                    "sequence": ui_snapshot_sequence,
                    "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "server_url": config.server_url,
                    "initial_tab": config.initial_tab,
                    "selected_tab": notebook.tab(notebook.select(), "text") if notebook.select() else "",
                    "status_text": status_var.get(),
                    "scheduler_columns": ["task_id", "queue_status", "stage", "worker", "lease", "attempts", "events"],
                    "scheduler_rows": nonlocal_ui_rows,
                    "conversation_count": len(conversations),
                    "selected_conversation_id": selected_conversation.get(),
                    "conversation_status_text": conversation_status_var.get(),
                    "transcript_preview": transcript_text.get("1.0", "end").strip()[-1000:],
                    "event_queue_size": event_queue.qsize(),
                    "received_event_count": len(received_event_ids),
                    "last_event_seq": last_event_seq,
                }
                tmp_snapshot_file = snapshot_file.with_suffix(snapshot_file.suffix + ".tmp")
                tmp_snapshot_file.write_text(json.dumps(snapshot_payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
                tmp_snapshot_file.replace(snapshot_file)
                if ui_screenshot_dir:
                    try:
                        screenshot_dir = Path(ui_screenshot_dir)
                        screenshot_dir.mkdir(parents=True, exist_ok=True)
                        x = root.winfo_rootx()
                        y = root.winfo_rooty()
                        w = root.winfo_width()
                        h = root.winfo_height()
                        screenshot_path = screenshot_dir / f"desktop-ui-{ui_snapshot_sequence:03d}.png"
                        if sys.platform != "win32":
                            raise RuntimeError("PNG screenshot is only implemented for win32 dogfood")
                        ps = (
                            "Add-Type -AssemblyName System.Drawing;"
                            f"$bmp=New-Object System.Drawing.Bitmap({max(1, w)},{max(1, h)});"
                            "$g=[System.Drawing.Graphics]::FromImage($bmp);"
                            f"$g.CopyFromScreen({x},{y},0,0,$bmp.Size);"
                            f"$bmp.Save('{str(screenshot_path)}',[System.Drawing.Imaging.ImageFormat]::Png);"
                            "$g.Dispose();$bmp.Dispose();"
                        )
                        subprocess.run(["powershell", "-NoProfile", "-Command", ps], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                    except Exception as exc:
                        append_dogfood_log("ui_screenshot_failed", sequence=ui_snapshot_sequence, error=f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            status_var.set(f"Connection error: {exc}")

    def render_conversation(conversation_id: str) -> None:
        try:
            detail = fetch_conversation_detail(config.server_url, conversation_id).get("payload", {})
            transcript_text.configure(state="normal")
            transcript_text.delete("1.0", "end")
            for message in detail.get("messages", []):
                role = str(message.get("role") or "").upper()
                text = str(message.get("message") or "")
                task_id = str(message.get("task_id") or "")
                transcript_text.insert("end", f"{role} [{task_id}]: {text}\n\n")
            transcript_text.configure(state="disabled")
            selected_conversation.set(conversation_id)
            task = detail.get("task") if isinstance(detail.get("task"), dict) else {}
            conversation_status_var.set(
                "Project: common-park"
                + " | QA Worktree: "
                + str(task.get("report_path") or "-")
                + " | Conversation: "
                + str(conversation_id)
                + " | Current Task: "
                + str(detail.get("task_id") or "-")
                + " | Parent: "
                + str(detail.get("parent_task_id") or "-")
                + " | Queue/Status: "
                + str(task.get("current_stage") or task.get("status") or "-")
                + " | Backend: "
                + str(detail.get("backend_used") or "-")
                + " | Workspace Write: "
                + ("true" if task.get("workspace_write_performed") else "false")
                + " | Artifact/Diff: "
                + str(task.get("diff_ref") or "-")
                + " | Error: none"
            )
        except Exception as exc:
            status_var.set(f"Conversation error: {exc}")

    def selected_or_new_conversation_id() -> str:
        current = selected_conversation.get()
        if current:
            return current
        return f"desktop-{int(time.time())}"

    def send_current_message() -> None:
        message = message_text.get("1.0", "end").strip()
        if not message:
            status_var.set("Message is empty")
            return
        conversation_id = selected_or_new_conversation_id()
        idempotency_key = f"{conversation_id}-{int(time.time() * 1000)}"
        send_button.configure(state="disabled")
        message_text.delete("1.0", "end")
        status_var.set("Conversation send: submitting")
        conversation_status_var.set(
            "Task: - | Parent: - | Status: submitting | Backend: pending"
        )

        def send_worker() -> None:
            try:
                started_at = time.perf_counter()
                append_dogfood_log("conversation_send_http_started", conversation_id=conversation_id, idempotency_key=idempotency_key)
                if selected_conversation.get():
                    payload = send_conversation_message(config.server_url, conversation_id, message, idempotency_key=idempotency_key)
                else:
                    payload = create_conversation(config.server_url, conversation_id=conversation_id, message=message, idempotency_key=idempotency_key)
                elapsed_seconds = time.perf_counter() - started_at
                accepted = payload.get("payload", {})
                append_dogfood_log(
                    "conversation_send_http_accepted",
                    conversation_id=accepted.get("conversation_id", conversation_id),
                    idempotency_key=idempotency_key,
                    elapsed_seconds=elapsed_seconds,
                    task_id=accepted.get("task_id", ""),
                    parent_task_id=accepted.get("parent_task_id", ""),
                    queue_status=accepted.get("queue_status", ""),
                    accepted=bool(accepted.get("accepted", False)),
                    status_url=accepted.get("status_url", ""),
                )
                def apply_success() -> None:
                    selected_conversation.set(accepted.get("conversation_id", conversation_id))
                    conversation_status_var.set(
                        "Task: "
                        + str(accepted.get("task_id") or "-")
                        + " | Parent: "
                        + str(accepted.get("parent_task_id") or "-")
                        + " | Status: "
                        + str(accepted.get("queue_status") or "accepted")
                        + " | Backend: queued"
                    )
                    status_var.set("Conversation send: accepted")
                    send_button.configure(state="normal")
                    refresh()
                root.after(0, apply_success)
            except Exception as exc:
                error_text = f"{type(exc).__name__}: {exc}"
                append_dogfood_log("conversation_send_http_error", conversation_id=conversation_id, idempotency_key=idempotency_key, error=error_text)
                def apply_error() -> None:
                    status_var.set(f"Send failed: {error_text}")
                    send_button.configure(state="normal")
                root.after(0, apply_error)

        threading.Thread(target=send_worker, daemon=True).start()

    def append_dogfood_log(event: str, **values) -> None:
        if not dogfood_log_path:
            return
        path = Path(dogfood_log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"event": event, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **values}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")

    def start_env_dogfood() -> None:
        raw = os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_MESSAGES", "")
        if not raw:
            return
        turn_timeout_seconds = float(os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_TURN_TIMEOUT_SECONDS", "60"))
        no_progress_timeout_seconds = float(os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_NO_PROGRESS_TIMEOUT_SECONDS", "20"))
        inter_turn_delay_ms = int(float(os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_INTER_TURN_DELAY_SECONDS", "0.25")) * 1000)
        poll_interval_ms = max(250, int(float(os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_POLL_INTERVAL_SECONDS", "0.5")) * 1000))
        try:
            messages = json.loads(raw)
        except json.JSONDecodeError as exc:
            append_dogfood_log("dogfood_config_error", error=str(exc))
            return
        if not isinstance(messages, list) or not messages:
            append_dogfood_log("dogfood_config_error", error="messages must be a non-empty list")
            return

        def drive(index: int = 0) -> None:
            if index >= len(messages):
                append_dogfood_log("dogfood_complete", conversation_id=selected_conversation.get())
                if os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_EXIT_ON_COMPLETE") == "1":
                    exit_delay_ms = int(float(os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_EXIT_DELAY_MS", "250")))
                    root.after(exit_delay_ms, on_close)
                return
            message = str(messages[index])
            append_dogfood_log("composer_fill_started", index=index + 1, conversation_id=selected_conversation.get())
            message_text.configure(state="normal")
            message_text.delete("1.0", "end")
            message_text.insert("1.0", message)
            root.update_idletasks()
            append_dogfood_log("send_button_invoke_started", index=index + 1, ui_responsive=True)
            send_button.invoke()
            append_dogfood_log("send_button_invoke_returned", index=index + 1, send_button_state=str(send_button.cget("state")))

            progress = {"signature": "", "changed_at": time.monotonic()}
            responsiveness_logged = {"done": False}

            def wait_for_turn(deadline: float) -> None:
                conversation_id = selected_conversation.get()
                if conversation_id:
                    try:
                        if not responsiveness_logged["done"]:
                            current_tab = notebook.tab(notebook.select(), "text") if notebook.select() else ""
                            tabs = list(notebook.tabs())
                            if len(tabs) > 1:
                                notebook.select(tabs[1])
                                root.update_idletasks()
                                notebook.select(tabs[0])
                                root.update_idletasks()
                            transcript_text.yview_moveto(1.0)
                            message_text.focus_set()
                            root.update_idletasks()
                            append_dogfood_log(
                                "desktop_responsiveness_probe",
                                index=index + 1,
                                tab_before=current_tab,
                                tab_switch_ok=True,
                                transcript_scroll_ok=True,
                                composer_focus_ok=root.focus_get() is message_text,
                                send_button_state=str(send_button.cget("state")),
                            )
                            responsiveness_logged["done"] = True
                        detail = fetch_conversation_detail(config.server_url, conversation_id).get("payload", {})
                        roles = [entry.get("role") for entry in detail.get("messages", [])]
                        task_payload = detail.get("task", {}) if isinstance(detail.get("task"), dict) else {}
                        report_path = str(task_payload.get("report_path") or "")
                        report_sha = ""
                        if report_path and Path(report_path).exists():
                            import hashlib

                            report_sha = hashlib.sha256(Path(report_path).read_bytes()).hexdigest()
                        signature = json.dumps(
                            {
                                "roles": roles,
                                "status": task_payload.get("status", ""),
                                "stage": task_payload.get("current_stage", ""),
                                "report_sha": report_sha,
                                "last_event_seq": last_event_seq,
                            },
                            sort_keys=True,
                        )
                        if signature != progress["signature"]:
                            progress["signature"] = signature
                            progress["changed_at"] = time.monotonic()
                        append_dogfood_log(
                            "desktop_refresh_probe",
                            index=index + 1,
                            conversation_id=conversation_id,
                            roles=roles,
                            status=task_payload.get("status", ""),
                            current_stage=task_payload.get("current_stage", ""),
                            report_path=report_path,
                            report_sha256=report_sha,
                            no_progress_seconds=round(time.monotonic() - progress["changed_at"], 3),
                            last_event_seq=last_event_seq,
                        )
                        if len([role for role in roles if role == "assistant"]) >= index + 1 and task_payload.get("status") == "completed":
                            append_dogfood_log("turn_completed", index=index + 1, conversation_id=conversation_id)
                            root.after(inter_turn_delay_ms, lambda: drive(index + 1))
                            return
                        if task_payload.get("status") == "failed":
                            append_dogfood_log(
                                "turn_failed_terminal",
                                index=index + 1,
                                conversation_id=conversation_id,
                                error=str(task_payload.get("scheduler_error") or task_payload.get("error") or ""),
                            )
                            if os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_EXIT_ON_TIMEOUT") == "1":
                                root.after(250, on_close)
                            return
                    except Exception as exc:
                        append_dogfood_log("desktop_refresh_probe_error", index=index + 1, error=f"{type(exc).__name__}: {exc}")
                if time.monotonic() > deadline:
                    append_dogfood_log("turn_wait_timeout", index=index + 1, conversation_id=conversation_id)
                    if os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_EXIT_ON_TIMEOUT") == "1":
                        root.after(250, on_close)
                    return
                if no_progress_timeout_seconds > 0 and time.monotonic() - progress["changed_at"] > no_progress_timeout_seconds:
                    append_dogfood_log(
                        "turn_no_progress_timeout",
                        index=index + 1,
                        conversation_id=conversation_id,
                        no_progress_timeout_seconds=no_progress_timeout_seconds,
                    )
                    if os.environ.get("AGENT_WORKFLOW_DESKTOP_DOGFOOD_EXIT_ON_TIMEOUT") == "1":
                        root.after(250, on_close)
                    return
                root.after(poll_interval_ms, lambda: wait_for_turn(deadline))

            root.after(poll_interval_ms, lambda: wait_for_turn(time.monotonic() + turn_timeout_seconds))

        root.after(500, drive)

    def new_conversation() -> None:
        try:
            payload = create_conversation(config.server_url)
            conversation_id = payload.get("payload", {}).get("conversation_id", "")
            selected_conversation.set(conversation_id)
            refresh()
        except Exception as exc:
            status_var.set(f"New conversation failed: {exc}")

    def on_conversation_select(_event=None) -> None:
        selection = conversation_tree.selection()
        if selection:
            render_conversation(str(selection[0]))

    conversation_tree.bind("<<TreeviewSelect>>", on_conversation_select)
    send_button.configure(command=send_current_message)
    new_button.configure(command=new_conversation)
    continue_button.configure(command=lambda: render_conversation(selected_or_new_conversation_id()))
    refresh_button.configure(command=refresh)
    if config.initial_tab:
        for tab_id in notebook.tabs():
            if notebook.tab(tab_id, "text").lower() == config.initial_tab.lower():
                notebook.select(tab_id)
                break
    refresh()
    start_env_dogfood()
    stop_event_stream = threading.Event()
    stream_session_lock = threading.Lock()
    current_stream_session: SseStreamSession | None = None

    def event_stream_loop() -> None:
        nonlocal current_stream_session, last_event_seq
        while not stop_event_stream.is_set():
            session: SseStreamSession | None = None
            try:
                root.after(0, lambda: status_var.set(f"Connected: {config.server_url}"))
                session = SseStreamSession(
                    config.server_url,
                    since=last_event_seq,
                    timeout_seconds=2.0,
                    stop_event=stop_event_stream,
                    received_event_ids=received_event_ids,
                )
                with stream_session_lock:
                    current_stream_session = session
                for event in session.events():
                    last_event_seq = max(last_event_seq, int(event.get("event_seq") or last_event_seq))
                    append_dogfood_log(
                        "sse_event_received",
                        event_seq=event.get("event_seq"),
                        event_type=event.get("event"),
                        task_id=event.get("task_id"),
                        stage_id=event.get("stage_id"),
                        conversation_id=event.get("conversation_id"),
                    )
                    event_queue.put(event)
                    root.after(0, refresh)
            except Exception:
                if not stop_event_stream.is_set():
                    root.after(0, lambda: status_var.set(f"Reconnecting: {config.server_url}"))
                    time.sleep(1.0)
            finally:
                with stream_session_lock:
                    if current_stream_session is session:
                        current_stream_session = None

    stream_thread = threading.Thread(target=event_stream_loop, daemon=True)
    stream_thread.start()

    def on_close() -> None:
        stop_event_stream.set()
        with stream_session_lock:
            session = current_stream_session
        if session is not None:
            session.close()
        stream_thread.join(timeout=3)
        stop_owned_server(server_process)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Agent Workflow Phase 1 Desktop client.")
    parser.add_argument("--run-root", required=True)
    parser.add_argument("--server-url", default="http://127.0.0.1:8765")
    parser.add_argument("--auto-start-server", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--task-id")
    parser.add_argument("--initial-tab", choices=["Conversations", "Tasks", "Projects", "Sessions", "Processes", "Scheduler"])
    args = parser.parse_args(argv)
    config = DesktopClientConfig(
        run_root=Path(args.run_root),
        server_url=args.server_url,
        auto_start_server=bool(args.auto_start_server),
        detail_task_id=args.task_id or "",
        initial_tab=args.initial_tab or "",
    )
    if args.once:
        payload = run_once(config)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Connected to {payload['server_url']}; tasks={payload['task_count']}")
        return 0
    return run_tk(config)


if __name__ == "__main__":
    raise SystemExit(main())
