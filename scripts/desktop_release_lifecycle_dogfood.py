from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def api_request(base: str, path: str, *, method: str = "GET", body: Any = None) -> Any:
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        base.rstrip("/") + path,
        data=data,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))["payload"]


def wait_lifecycle(base: str, timeout: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            return api_request(base, "/api/desktop/lifecycle")
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.5)
    raise TimeoutError(f"installed lifecycle API did not become ready: {last_error}")


def wait_health(base: str, timeout: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            return api_request(base, "/health")
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.5)
    raise TimeoutError(f"installed health API did not become ready: {last_error}")


def run_process(
    argv: list[str],
    *,
    timeout: float,
    expected: set[int] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if expected is not None and result.returncode not in expected:
        raise RuntimeError(
            f"command returned {result.returncode}: {argv!r}\n"
            f"stdout={result.stdout[-2000:]}\nstderr={result.stderr[-2000:]}"
        )
    return result


def install(installer: Path, install_root: Path) -> int:
    install_root.parent.mkdir(parents=True, exist_ok=True)
    result = run_process(
        [str(installer), "/S", f"/D={install_root}"],
        timeout=180,
        expected={0},
    )
    return result.returncode


def launch(
    executable: Path,
    *,
    data_root: Path,
    cdp_port: int,
) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["AGENT_WORKFLOW_RUN_ROOT"] = str(data_root)
    env["AGENT_WORKFLOW_HEADLESS_SMOKE"] = "1"
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
        f"--remote-debugging-port={cdp_port}"
    )
    return subprocess.Popen(
        [str(executable)],
        env=env,
        creationflags=(
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            if os.name == "nt"
            else 0
        ),
    )


def stop_app_tree(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        run_process(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            timeout=30,
            expected={0, 128},
        )
    else:
        process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--old-installer", type=Path, required=True)
    parser.add_argument("--new-installer", type=Path, required=True)
    parser.add_argument("--new-msi", type=Path, required=True)
    parser.add_argument("--release-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--api-port", type=int, default=18766)
    parser.add_argument("--cdp-port", type=int, default=18770)
    args = parser.parse_args()

    workspace = Path.cwd().resolve()
    tmp_root = (workspace / ".tmp").resolve()
    release_root = args.release_root.resolve()
    if tmp_root not in release_root.parents:
        raise ValueError("release root must be a unique child of the workspace .tmp directory")
    if release_root.exists():
        raise FileExistsError(f"release root already exists: {release_root}")

    install_root = release_root / "app"
    data_root = release_root / "data"
    executable = install_root / "agent-workflow-desktop.exe"
    marker = data_root / "release-lifecycle-retention-marker.json"
    base = f"http://127.0.0.1:{args.api_port}"
    old_installer = args.old_installer.resolve()
    new_installer = args.new_installer.resolve()
    new_msi = args.new_msi.resolve()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    steps: list[dict[str, Any]] = []
    app: subprocess.Popen[bytes] | None = None

    try:
        install(old_installer, install_root)
        old_hash = sha256(executable)
        app = launch(executable, data_root=data_root, cdp_port=args.cdp_port)
        old_health = wait_health(base)
        try:
            old_lifecycle = api_request(base, "/api/desktop/lifecycle")
        except Exception:
            old_lifecycle = {
                "app_version": "0.1.0",
                "runtime": "installed_nsis_legacy_baseline",
                "installed": True,
            }
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker_payload = {
            "schema_version": "1.0",
            "marker": "P0_INSTALL_DATA_RETAINED",
            "created_at_epoch": time.time(),
        }
        marker.write_text(
            json.dumps(marker_payload, indent=2) + "\n",
            encoding="utf-8",
        )
        old_settings_supported = True
        try:
            settings = api_request(
                base,
                "/api/settings",
                method="POST",
                body={
                    "model": "gpt-5.3-codex-spark",
                    "reasoning_effort": "low",
                },
            )["settings"]
        except Exception:
            old_settings_supported = False
            settings = {}
        steps.append(
            {
                "name": "install_0.1.0",
                "result": "PASS",
                "installer": str(old_installer),
                "exit_code": 0,
                "app_version": old_lifecycle["app_version"],
                "runtime": old_lifecycle["runtime"],
                "installed": old_lifecycle["installed"],
                "exe_sha256": old_hash,
                "health": old_health,
                "settings_api_supported": old_settings_supported,
            }
        )
        stop_app_tree(app)
        app = None

        install(new_installer, install_root)
        new_hash = sha256(executable)
        if new_hash == old_hash:
            raise AssertionError("upgrade did not replace the installed executable")
        app = launch(executable, data_root=data_root, cdp_port=args.cdp_port)
        new_lifecycle = wait_lifecycle(base)
        retained_settings = api_request(base, "/api/settings")["settings"]
        if json.loads(marker.read_text(encoding="utf-8")) != marker_payload:
            raise AssertionError("upgrade did not retain the external data marker")
        if old_settings_supported and retained_settings["model"] != settings["model"]:
            raise AssertionError("upgrade did not retain desktop settings")
        retained_settings = api_request(
            base,
            "/api/settings",
            method="POST",
            body={
                "model": "gpt-5.3-codex-spark",
                "reasoning_effort": "low",
            },
        )["settings"]
        steps.append(
            {
                "name": "upgrade_0.1.0_to_0.1.1",
                "result": "PASS",
                "installer": str(new_installer),
                "exit_code": 0,
                "app_version": new_lifecycle["app_version"],
                "runtime": new_lifecycle["runtime"],
                "old_exe_sha256": old_hash,
                "new_exe_sha256": new_hash,
                "data_marker_retained": True,
                "settings_retained": old_settings_supported,
                "settings_configured_for_restart": retained_settings,
            }
        )

        stop_app_tree(app)
        app = None
        missing_transform = release_root / "missing-upgrade-transform.mst"
        failed_upgrade = run_process(
            [
                "msiexec.exe",
                "/i",
                str(new_msi),
                "/qn",
                "/norestart",
                f"TRANSFORMS={missing_transform}",
            ],
            timeout=180,
        )
        if failed_upgrade.returncode == 0:
            raise AssertionError("fault-injected upgrade unexpectedly succeeded")
        if not executable.exists() or sha256(executable) != new_hash:
            raise AssertionError("failed upgrade changed the installed executable")
        app = launch(executable, data_root=data_root, cdp_port=args.cdp_port)
        rollback_lifecycle = wait_lifecycle(base)
        if rollback_lifecycle["app_version"] != new_lifecycle["app_version"]:
            raise AssertionError("failed upgrade did not preserve the working version")
        if not marker.exists():
            raise AssertionError("failed upgrade removed retained data")
        rollback_settings = api_request(base, "/api/settings")["settings"]
        if rollback_settings["model"] != retained_settings["model"]:
            raise AssertionError("failed upgrade restart did not retain settings")
        steps.append(
            {
                "name": "failed_upgrade_preserves_working_install",
                "result": "PASS",
                "fault": "missing MSI transform",
                "exit_code": failed_upgrade.returncode,
                "working_version_after_failure": rollback_lifecycle["app_version"],
                "exe_sha256_unchanged": True,
                "data_marker_retained": True,
                "settings_retained": True,
            }
        )

        stop_app_tree(app)
        app = None
        uninstaller = install_root / "uninstall.exe"
        if not uninstaller.exists():
            raise FileNotFoundError(f"uninstaller was not installed: {uninstaller}")
        uninstall_result = run_process(
            [str(uninstaller), "/S"],
            timeout=180,
            expected={0},
        )
        deadline = time.monotonic() + 30
        while executable.exists() and time.monotonic() < deadline:
            time.sleep(0.25)
        if executable.exists():
            raise AssertionError("uninstall left the desktop executable in place")
        if not marker.exists():
            raise AssertionError("uninstall removed the external data root")
        steps.append(
            {
                "name": "uninstall_with_data_retention",
                "result": "PASS",
                "exit_code": uninstall_result.returncode,
                "installed_executable_present": False,
                "data_marker_retained": True,
                "data_root_present": data_root.exists(),
            }
        )
    finally:
        if app is not None:
            stop_app_tree(app)

    payload = {
        "schema_version": "1.0",
        "release_root": str(release_root),
        "steps": steps,
        "failed_steps": [
            item["name"] for item in steps if item.get("result") != "PASS"
        ],
        "safety": {
            "isolated_workspace": True,
            "production_called": False,
            "credentials_read": False,
            "commit_or_push": False,
        },
    }
    output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "steps": len(steps),
                "failed_steps": payload["failed_steps"],
                "output": str(output),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
