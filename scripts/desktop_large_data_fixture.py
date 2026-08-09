from __future__ import annotations

import argparse
import json
from pathlib import Path

from agent_workflow_sdk.core.enums import TaskStatus
from agent_workflow_sdk.core.models import RunEvent, TaskSession
from agent_workflow_sdk.memory.task_store import FileTaskStore


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--conversations", type=int, default=500)
    parser.add_argument("--messages", type=int, default=10_000)
    parser.add_argument("--events", type=int, default=5_000)
    args = parser.parse_args()

    root = args.root.resolve()
    if root.exists():
        raise FileExistsError(f"refusing to overwrite large-data fixture: {root}")
    root.mkdir(parents=True)
    chat_root = root / "chat_sessions"
    conversation_root = chat_root / "conversations"
    conversation_root.mkdir(parents=True)

    primary_id = "performance-conversation-0000"
    primary_dir = conversation_root / primary_id
    primary_dir.mkdir()
    transcript_path = primary_dir / "transcript.jsonl"
    with transcript_path.open("x", encoding="utf-8", newline="\n") as handle:
        for sequence in range(1, args.messages + 1):
            entry = {
                "conversation_id": primary_id,
                "created_at": "2026-07-24T00:00:00Z",
                "event_type": "assistant_message" if sequence % 2 == 0 else "user_message",
                "message": f"Performance transcript message {sequence}",
                "metadata": {},
                "project_id": "common-park",
                "role": "assistant" if sequence % 2 == 0 else "user",
                "sequence": sequence,
                "session_id": primary_id,
                "task_id": "performance-task",
                "turn_id": f"{primary_id}-{sequence:06d}",
            }
            handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")

    conversations = []
    for index in range(args.conversations):
        conversation_id = f"performance-conversation-{index:04d}"
        conversations.append(
            {
                "conversation_id": conversation_id,
                "session_id": conversation_id,
                "task_id": "performance-task" if index == 0 else "",
                "task_ids": ["performance-task"] if index == 0 else [],
                "project_id": "common-park",
                "title": f"Performance conversation {index:04d}",
                "status_bucket": "active",
                "pinned": False,
                "archived": False,
                "deleted": False,
                "transcript_turn_count": args.messages if index == 0 else 0,
                "backend_used": "codex" if index == 0 else "",
                "sdk_call_succeeded": index == 0,
                "updated_at": f"2026-07-24T00:{(args.conversations - index) % 60:02d}:00Z",
            }
        )
    chat_root.joinpath("conversation_registry.json").write_text(
        json.dumps(
            {"schema_version": "1.0", "conversations": conversations},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    task = TaskSession(
        task_id="performance-task",
        current_stage="performance_stress",
        status=TaskStatus.COMPLETED,
        metadata={
            "conversation_id": primary_id,
            "backend_used": "codex",
            "sdk_call_succeeded": True,
        },
    )
    FileTaskStore(root).save(task)
    event_path = root / task.task_id / "events" / "events.jsonl"
    event_path.parent.mkdir(parents=True)
    with event_path.open("x", encoding="utf-8", newline="\n") as handle:
        for index in range(1, args.events + 1):
            event = RunEvent(
                event_id=f"performance-event-{index:06d}",
                task_id=task.task_id,
                stage_id="performance_stress",
                stage_run_id="performance-stage-run",
                event_type="performance_progress",
                message=f"Performance event {index}",
                metadata={"conversation_id": primary_id, "index": index},
            )
            handle.write(json.dumps(event.to_dict(), sort_keys=True) + "\n")

    payload = {
        "root": str(root),
        "conversation_count": args.conversations,
        "primary_conversation_id": primary_id,
        "primary_message_count": args.messages,
        "event_count": args.events,
        "transcript_bytes": transcript_path.stat().st_size,
        "events_bytes": event_path.stat().st_size,
    }
    root.joinpath("fixture-manifest.json").write_text(
        json.dumps(payload, indent=2), encoding="utf-8"
    )
    print(json.dumps({"status": "PASS", **payload}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
