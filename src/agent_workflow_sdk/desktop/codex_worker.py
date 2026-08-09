from __future__ import annotations

import argparse
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from agent_workflow_sdk.core.models import ContextPackage
from agent_workflow_sdk.runners.codex_python_executor import CodexPythonSdkExecutor


def _append(path: Path, event: str, *, started: float, payload: dict | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": event,
        "pid": os.getpid(),
        "thread_id": threading.get_ident(),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        **(payload or {}),
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument("--timeline", required=True)
    args = parser.parse_args()
    started = time.monotonic()
    request = json.loads(Path(args.request).read_text(encoding="utf-8"))
    timeline = Path(args.timeline)

    def diagnostic(event: str, values: dict) -> None:
        _append(timeline, event, started=started, payload={"diagnostics": values})

    _append(timeline, "conversation_runner_entered", started=started, payload={"task_id": request["task_id"]})
    context = ContextPackage.from_dict(request["context"])
    executor = CodexPythonSdkExecutor(
        codex_process_cwd=request["cwd"],
        codex_config_overrides=request["config"],
        thread_config=request.get("thread_config") or {},
        model=request["model"],
        reasoning_effort=request["reasoning_effort"],
        base_instructions=request["base_instructions"],
        sandbox=context.sandbox,
        diagnostic_callback=diagnostic,
    )
    try:
        answer = executor(request["prompt"], context)
        payload = {"ok": True, "text": answer, "diagnostics": executor.last_diagnostics}
        _append(timeline, "runner_returned", started=started, payload={"status": "completed"})
    except Exception as exc:
        payload = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "diagnostics": executor.last_diagnostics,
        }
        _append(timeline, "runner_returned", started=started, payload={"status": "failed", "error": payload["error"]})
    Path(args.result).write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
