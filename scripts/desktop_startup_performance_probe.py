from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import time
from pathlib import Path
from urllib import request

import websockets


def percentile(values: list[float], quantile: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(len(ordered) * quantile) - 1))
    return round(ordered[index], 3)


def summary(values: list[float]) -> dict[str, float]:
    return {
        "count": len(values),
        "min_ms": round(min(values), 3),
        "median_ms": round(statistics.median(values), 3),
        "p95_ms": percentile(values, 0.95),
        "max_ms": round(max(values), 3),
    }


def url_ready(url: str, timeout: float = 0.15) -> bool:
    try:
        with request.urlopen(url, timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def tauri_target(cdp_url: str, timeout: float = 0.15) -> dict | None:
    try:
        with request.urlopen(cdp_url + "/json/list", timeout=timeout) as response:
            targets = json.loads(response.read().decode("utf-8"))
        matches = [
            target
            for target in targets
            if str(target.get("url") or "").startswith("http://tauri.localhost")
        ]
        return matches[0] if len(matches) == 1 else None
    except Exception:
        return None


async def _composer_exists(websocket_url: str) -> bool:
    async with websockets.connect(
        websocket_url, open_timeout=0.2, close_timeout=0.2
    ) as connection:
        await connection.send(
            json.dumps(
                {
                    "id": 1,
                    "method": "Runtime.evaluate",
                    "params": {
                        "expression": "Boolean(document.querySelector('[data-control-id=\"conversation.composer\"]'))",
                        "returnByValue": True,
                    },
                }
            )
        )
        while True:
            response = json.loads(await asyncio.wait_for(connection.recv(), 0.2))
            if response.get("id") == 1:
                return bool(
                    response.get("result", {})
                    .get("result", {})
                    .get("value", False)
                )


def composer_ready(target: dict | None) -> bool:
    websocket_url = str((target or {}).get("webSocketDebuggerUrl") or "")
    if not websocket_url:
        return False
    try:
        return asyncio.run(_composer_exists(websocket_url))
    except Exception:
        return False


def stop_tree(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=10,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--health-url", default="http://127.0.0.1:18766/health")
    parser.add_argument("--cdp-url", default="http://127.0.0.1:18770")
    parser.add_argument("--run-root", type=Path)
    parser.add_argument("--webview-user-data-folder", type=Path)
    args = parser.parse_args()

    app = args.app.resolve()
    output = args.output.resolve()
    if output.exists():
        raise FileExistsError(f"refusing to overwrite startup probe output: {output}")
    if not app.is_file():
        raise FileNotFoundError(app)
    if url_ready(args.health_url):
        raise RuntimeError("desktop App Server was already running before startup probe")
    output.parent.mkdir(parents=True, exist_ok=True)

    samples: list[dict[str, float | int]] = []
    for iteration in range(args.iterations):
        environment = os.environ.copy()
        environment["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
            "--remote-debugging-port=18770"
        )
        if args.run_root is not None:
            environment["AGENT_WORKFLOW_RUN_ROOT"] = str(args.run_root.resolve())
        if args.webview_user_data_folder is not None:
            environment["WEBVIEW2_USER_DATA_FOLDER"] = str(
                args.webview_user_data_folder.resolve()
            )
        started = time.perf_counter()
        process = subprocess.Popen(
            [str(app)],
            cwd=str(app.parent),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        health_ms = 0.0
        target_ms = 0.0
        interactive_ms = 0.0
        try:
            deadline = started + 45
            while time.perf_counter() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(
                        f"desktop process exited during startup: {process.returncode}"
                    )
                elapsed_ms = (time.perf_counter() - started) * 1000
                if not health_ms and url_ready(args.health_url):
                    health_ms = elapsed_ms
                target = tauri_target(args.cdp_url)
                if not target_ms and target is not None:
                    target_ms = elapsed_ms
                if not interactive_ms and composer_ready(target):
                    interactive_ms = (time.perf_counter() - started) * 1000
                if health_ms and target_ms and interactive_ms:
                    break
                time.sleep(0.05)
            if not health_ms or not target_ms or not interactive_ms:
                raise TimeoutError(
                    f"startup readiness timeout: health={health_ms}, target={target_ms}, interactive={interactive_ms}"
                )
            samples.append(
                {
                    "iteration": iteration + 1,
                    "pid": process.pid,
                    "health_ms": round(health_ms, 3),
                    "target_ms": round(target_ms, 3),
                    "interactive_ms": round(interactive_ms, 3),
                }
            )
        finally:
            stop_tree(process.pid)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
            port_deadline = time.perf_counter() + 10
            while url_ready(args.health_url) and time.perf_counter() < port_deadline:
                time.sleep(0.05)
            if url_ready(args.health_url):
                raise RuntimeError("desktop App Server port remained active after cleanup")

    health_values = [float(sample["health_ms"]) for sample in samples]
    target_values = [float(sample["target_ms"]) for sample in samples]
    interactive_values = [float(sample["interactive_ms"]) for sample in samples]
    payload = {
        "schema_version": "1.0",
        "app": str(app),
        "run_root": str(args.run_root.resolve()) if args.run_root else None,
        "webview_user_data_folder": str(
            args.webview_user_data_folder.resolve()
        )
        if args.webview_user_data_folder
        else None,
        "samples": samples,
        "health": summary(health_values),
        "webview_target": summary(target_values),
        "interactive": summary(interactive_values),
        "cold_interactive_ms": interactive_values[0],
        "hot_interactive": summary(interactive_values[1:]),
        "cleanup_port_released": True,
    }
    with output.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(json.dumps({"status": "PASS", "output": str(output), **payload}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
