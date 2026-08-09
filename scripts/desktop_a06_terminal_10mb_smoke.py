"""Run the approved terminal path against an isolated 10 MB streaming fixture."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from agent_workflow_sdk.desktop.control_service import DesktopControlService


TOTAL_BYTES = 10_000_000
CHUNK_BYTES = 10_000


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="awf-a06-terminal-") as temp:
        root = Path(temp)
        workspace = root / "workspace"
        workspace.mkdir()
        subprocess.run(["git", "-C", str(workspace), "init", "-q"], check=True)
        generator = workspace / "emit_a06_10mb.py"
        generator.write_text(
            "import sys, time\n"
            f"chunk = 'A06-' * {CHUNK_BYTES // 4}\n"
            f"for _ in range({TOTAL_BYTES // CHUNK_BYTES}):\n"
            "    sys.stdout.write(chunk)\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.001)\n",
            encoding="utf-8",
        )

        service = DesktopControlService(root)
        service.create_project(
            {"project_id": "a06-isolated", "name": "A06 isolated terminal", "root": str(workspace)}
        )
        terminal = service.create_terminal({"project_id": "a06-isolated"})["session"]
        command_text = f"{sys.executable} {generator.name}"
        pending = service.request_terminal_command(
            terminal["terminal_id"], {"command": command_text}
        )
        approval_id = pending["approval"]["approval_id"]
        assert pending["approval"]["state"] == "pending"
        started = time.perf_counter()
        resolved = service.resolve_approval(approval_id, decision="approve")
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        command = resolved["result"]["command"]

        evidence = {
            "status": "PASS",
            "isolated_workspace": str(workspace),
            "approval_id": approval_id,
            "approval_state": resolved["approval"]["state"],
            "command": command_text,
            "exit_code": command["exit_code"],
            "status_after_approval": command["status"],
            "generated_bytes": TOTAL_BYTES,
            "received_stdout_bytes": command["stdout_bytes"],
            "stdout_tail_bytes": len(command["stdout"].encode("utf-8")),
            "output_loss_count": command["output_loss_count"],
            "output_order_error_count": command["output_order_error_count"],
            "terminal_buffer_is_bounded": command["terminal_buffer_is_bounded"],
            "bounded_preview_limit": 20_000,
            "elapsed_ms": elapsed_ms,
            "pending_approval_before_resolve": True,
            "no_production_workspace": True,
        }
        if not (
            evidence["approval_state"] == "approved"
            and evidence["status_after_approval"] == "completed"
            and evidence["exit_code"] == 0
            and evidence["received_stdout_bytes"] == TOTAL_BYTES
            and evidence["output_loss_count"] == 0
            and evidence["output_order_error_count"] == 0
            and evidence["terminal_buffer_is_bounded"] is True
        ):
            evidence["status"] = "FAIL"
        print(json.dumps(evidence, ensure_ascii=False))
        return 0 if evidence["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
