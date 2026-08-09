from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.core.models import RunEvent, TaskSession
from agent_workflow_sdk.memory.task_store import FileTaskStore


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a read-only A03 desktop stress fixture.")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--messages", type=int, default=10_000)
    parser.add_argument("--activity-events", type=int, default=5_000)
    parser.add_argument("--artifacts", type=int, default=1_000)
    parser.add_argument("--changed-files", type=int, default=500)
    parser.add_argument("--diff-lines", type=int, default=50_000)
    parser.add_argument("--terminal-bytes", type=int, default=10_000_000)
    args = parser.parse_args()

    root = args.root.resolve()
    if root.exists():
        raise FileExistsError(f"refusing to overwrite A03 fixture: {root}")
    root.mkdir(parents=True)

    task_id = "performance-task"
    conversation_id = "performance-conversation-0000"
    chat_root = root / "chat_sessions"
    transcript_dir = chat_root / "conversations" / conversation_id
    transcript_dir.mkdir(parents=True)
    with (transcript_dir / "transcript.jsonl").open("x", encoding="utf-8", newline="\n") as handle:
        for sequence in range(1, args.messages + 1):
            handle.write(json.dumps({
                "conversation_id": conversation_id,
                "created_at": "2026-07-24T00:00:00Z",
                "event_type": "assistant_message" if sequence % 2 == 0 else "user_message",
                "message": f"A03 transcript message {sequence}",
                "metadata": {},
                "project_id": "common-park",
                "role": "assistant" if sequence % 2 == 0 else "user",
                "sequence": sequence,
                "session_id": conversation_id,
                "task_id": task_id,
                "turn_id": f"{conversation_id}-{sequence:06d}",
            }, ensure_ascii=False, sort_keys=True) + "\n")

    workspace_root = root / "a03-workspace"
    workspace_root.mkdir()
    subprocess.run(["git", "-C", str(workspace_root), "init", "--quiet"], check=False, capture_output=True)
    for index in range(args.changed_files):
        path = workspace_root / "changed" / f"file-{index:04d}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"A03 changed file {index}\n", encoding="utf-8")

    diff_path = root / task_id / "a03-large.diff"
    diff_path.parent.mkdir(parents=True, exist_ok=True)
    with diff_path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write("diff --git a/a03-large.txt b/a03-large.txt\n")
        for index in range(args.diff_lines):
            handle.write(f"+A03 diff line {index:06d}\n")

    event_path = root / task_id / "events" / "events.jsonl"
    event_path.parent.mkdir(parents=True, exist_ok=True)
    with event_path.open("x", encoding="utf-8", newline="\n") as handle:
        for index in range(args.activity_events):
            handle.write(json.dumps(RunEvent(
                task_id=task_id,
                stage_id="performance_stress",
                stage_run_id="performance-stage-run",
                event_type="activity_progress",
                message=f"A03 activity event {index}",
                lifecycle_event_type="activity_progress",
                lifecycle_source="desktop_a03_large_data_fixture",
                event_id=f"a03-activity-{index:06d}",
                created_at="2026-07-24T00:00:00Z",
                metadata={"activity_index": index},
            ).to_dict(), ensure_ascii=False, sort_keys=True) + "\n")

    terminal_root = root / "_desktop" / "data"
    _write_json(terminal_root / "terminal-sessions.json", {
        "schema_version": 1,
        "sessions": [{
            "terminal_id": "terminal-a03",
            "project_id": "common-park",
            "cwd": str(workspace_root),
            "status": "idle",
            "created_at": "2026-07-24T00:00:00Z",
            "updated_at": "2026-07-24T00:00:00Z",
            "commands": [{
                "command_id": "command-a03",
                "command": "generate-large-output",
                "status": "completed",
                "stdout": ("A03 terminal output\n" * max(1, args.terminal_bytes // 21))[:args.terminal_bytes],
                "stderr": "",
                "exit_code": 0,
                "created_at": "2026-07-24T00:00:00Z",
                "ended_at": "2026-07-24T00:01:00Z",
            }],
        }],
    })

    artifact_dir = root / task_id / "artifacts"
    receipt_dir = root / task_id / "artifact-receipts"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    receipt_dir.mkdir(parents=True, exist_ok=True)
    for index in range(args.artifacts):
        artifact_id = f"a03-artifact-{index:04d}"
        artifact = {
            "task_id": task_id,
            "artifact_id": artifact_id,
            "stage_id": "performance_stress",
            "name": f"Artifact {index:04d}",
            "kind": "changed_file_record",
            "schema": "a03_large_data_fixture",
            "metadata": {},
            "content": {"index": index, "path": f"changed/file-{index % max(1, args.changed_files):04d}.txt"},
        }
        artifact_path = artifact_dir / f"{artifact_id}.json"
        artifact_text = json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True)
        artifact_path.write_text(artifact_text, encoding="utf-8")
        _write_json(receipt_dir / f"{artifact_id}.json", {
            "task_id": task_id,
            "artifact_id": artifact_id,
            "artifact_path": str(artifact_path),
            "artifact_file_sha256": hashlib.sha256(artifact_text.encode("utf-8")).hexdigest(),
            "receipt_sha256": f"a03-fixture-{index:04d}",
        })

    registry = [{
        "conversation_id": conversation_id,
        "session_id": conversation_id,
        "task_id": task_id,
        "task_ids": [task_id],
        "project_id": "common-park",
        "title": "A03 large data performance fixture",
        "status_bucket": "active",
        "pinned": False,
        "archived": False,
        "deleted": False,
        "transcript_turn_count": args.messages,
        "updated_at": "2026-07-24T00:00:00Z",
    }]
    _write_json(chat_root / "conversation_registry.json", {"schema_version": "1.0", "conversations": registry})

    task = TaskSession(task_id=task_id, current_stage="performance_stress", status=TaskStatus.COMPLETED, metadata={
        "conversation_id": conversation_id,
        "project_id": "common-park",
        "workspace_root": str(workspace_root),
        "diff_ref": str(diff_path),
        "report_path": "",
        "title": "A03 large data performance fixture",
    })
    FileTaskStore(root).save(task)
    manifest = {
        "status": "PASS",
        "root": str(root),
        "messages": args.messages,
        "activity_events": args.activity_events,
        "artifacts": args.artifacts,
        "changed_files": args.changed_files,
        "diff_lines": args.diff_lines,
        "terminal_bytes": args.terminal_bytes,
        "workspace_root": str(workspace_root),
        "diff_path": str(diff_path),
    }
    _write_json(root / "a03-fixture-manifest.json", manifest)
    print(json.dumps(manifest, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
