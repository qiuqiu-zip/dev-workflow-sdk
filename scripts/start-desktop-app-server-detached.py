from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    argv = [
        sys.executable,
        "-m",
        "agent_workflow_sdk.desktop.app_server",
        "--run-root",
        ".awf-desktop-ui",
        "--host",
        "127.0.0.1",
        "--port",
        "18766",
    ]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log_out = root / f".awf-desktop-ui-app-server-{stamp}.out"
    log_err = root / f".awf-desktop-ui-app-server-{stamp}.err"
    stdout = log_out.open("ab")
    stderr = log_err.open("ab")
    process = subprocess.Popen(
        argv,
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        close_fds=True,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    stdout.close()
    stderr.close()
    print(process.pid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
