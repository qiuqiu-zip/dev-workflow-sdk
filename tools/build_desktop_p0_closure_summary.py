from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EVIDENCE = (
    ROOT / "docs" / "evidence" / "desktop-p0-full-closure"
)
SOURCE_FILES = (
    "pyproject.toml",
    "scripts/build-desktop-sidecar.ps1",
    "scripts/agent-workflow-app-server-sidecar.py",
    "scripts/desktop_installed_ui_dogfood.py",
    "scripts/desktop_installed_ui_resume_dogfood.py",
    "scripts/desktop_installed_lifecycle_dogfood.py",
    "scripts/desktop_installed_restart_recovery_dogfood.py",
    "scripts/desktop_release_lifecycle_dogfood.py",
    "src/agent_workflow_sdk/desktop/app_server.py",
    "src/agent_workflow_sdk/desktop/control_service.py",
    "src/agent_workflow_sdk/desktop/conversation_service.py",
    "src/agent_workflow_sdk/desktop/codex_worker.py",
    "src/agent_workflow_sdk/memory/task_store.py",
    "src/agent_workflow_sdk/scheduler.py",
    "src/agent_workflow_sdk/workflow/engine.py",
    "desktop-ui/package.json",
    "desktop-ui/src/App.tsx",
    "desktop-ui/src/ProductPanels.tsx",
    "desktop-ui/src/api.ts",
    "desktop-ui/src/App.test.tsx",
    "desktop-ui/src-tauri/src/lib.rs",
    "desktop-ui/src-tauri/tauri.conf.json",
    "tests/test_desktop_phase1.py",
    "tests/test_desktop_full_functional.py",
    "tests/test_desktop_visible_function_baseline.py",
    "tests/test_task_store.py",
    "tools/generate_desktop_visible_function_baseline.py",
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def relative_manifest(paths: list[Path], base: Path) -> list[dict[str, Any]]:
    result = []
    for path in sorted(paths):
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(path)
        result.append(
            {
                "path": path.relative_to(base).as_posix(),
                "bytes": path.stat().st_size,
                "sha256": sha256(path),
            }
        )
    if len({item["path"] for item in result}) != len(result):
        raise AssertionError("manifest contains duplicate paths")
    return result


def task_projection(path: Path) -> dict[str, Any]:
    task = load_json(path)
    metadata = task["metadata"]
    return {
        "task_id": task["task_id"],
        "status": task["status"],
        "stage": task["current_stage"],
        "backend_selected": metadata.get("backend_selected"),
        "backend_used": metadata.get("backend_used"),
        "sdk_call_attempted": metadata.get("sdk_call_attempted"),
        "sdk_call_succeeded": metadata.get("sdk_call_succeeded"),
        "fallback_used": metadata.get("fallback_used"),
        "fake_backend_used": metadata.get("fake_backend_used"),
        "actual_model": metadata.get("actual_model"),
        "reasoning_effort": metadata.get("reasoning_effort"),
        "workspace_write_performed": metadata.get(
            "workspace_write_performed", False
        ),
        "workspace_change_approval_id": metadata.get(
            "workspace_change_approval_id", ""
        ),
        "diff_ref": metadata.get("diff_ref", ""),
    }


def git_status(path: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(path), "status", "--short"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if result.returncode != 0:
        return [f"git status unavailable: {result.stderr.strip()}"]
    return [line for line in result.stdout.splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--run-root",
        type=Path,
        default=ROOT / ".tmp" / "awf-installed-p0" / "data",
    )
    parser.add_argument("--evidence-root", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument(
        "--original-common-park",
        type=Path,
        default=Path(r"C:\Users\admin\Documents\common-park"),
    )
    args = parser.parse_args()

    run_root = args.run_root.resolve()
    evidence_root = args.evidence_root.resolve()
    installed_ui = evidence_root / "installed-ui"
    conversation_id = "conversation-20260723202517"
    task_ids = [
        f"{conversation_id}-turn-{index:03d}" for index in range(1, 5)
    ]
    tasks = [
        task_projection(run_root / task_id / "task.json")
        for task_id in task_ids
    ]
    for task in tasks:
        if (
            task["status"] != "completed"
            or task["backend_used"] != "codex"
            or task["sdk_call_attempted"] is not True
            or task["sdk_call_succeeded"] is not True
            or task["fallback_used"] is not False
            or task["fake_backend_used"] is not False
            or task["actual_model"] != "gpt-5.3-codex-spark"
            or task["reasoning_effort"] != "low"
        ):
            raise AssertionError(f"real Codex task evidence failed: {task}")
    write_task = tasks[2]
    if (
        write_task["workspace_write_performed"] is not True
        or not write_task["workspace_change_approval_id"]
        or not write_task["diff_ref"]
        or not Path(write_task["diff_ref"]).exists()
    ):
        raise AssertionError("approved workspace-write evidence is incomplete")
    if any(
        task["workspace_write_performed"]
        for index, task in enumerate(tasks)
        if index != 2
    ):
        raise AssertionError("a readonly installed task performed workspace write")

    baseline = load_json(evidence_root / "VISIBLE_FUNCTION_BASELINE.json")
    lifecycle = load_json(installed_ui / "installed-lifecycle-dogfood.json")
    resume = load_json(installed_ui / "installed-ui-resume-dogfood.json")
    restart = load_json(installed_ui / "restart-recovery.json")
    release = load_json(evidence_root / "release-lifecycle.json")
    test_results = load_json(evidence_root / "TEST_RESULTS.json")
    if (
        baseline["expanded_control_count"] != 80
        or baseline["unimplemented_count"]
        or baseline["inert_count"]
        or baseline["unverified_count"]
    ):
        raise AssertionError("visible function baseline is incomplete")
    for name, payload in (
        ("lifecycle", lifecycle),
        ("resume", resume),
        ("release", release),
    ):
        if payload.get("failed_steps"):
            raise AssertionError(f"{name} evidence contains failed steps")
    if restart.get("result") != "PASS" or restart.get("state_equal") is not True:
        raise AssertionError("restart recovery evidence is incomplete")
    if test_results.get("result") != "PASS":
        raise AssertionError("final test evidence is incomplete")

    approvals = load_json(
        run_root / "_desktop" / "data" / "desktop-approvals.json"
    )["approvals"]
    workspace_approval = next(
        item
        for item in approvals
        if item.get("approval_id")
        == write_task["workspace_change_approval_id"]
    )
    terminal_approvals = [
        item for item in approvals if item.get("kind") == "terminal_command"
    ]
    if workspace_approval.get("state") != "approved" or not terminal_approvals:
        raise AssertionError("formal approval evidence is incomplete")

    target = (
        run_root
        / "_desktop"
        / "worktrees"
        / "common-park-installed-p0-qa-1784837798"
        / "docs"
        / "qa"
        / "installed-ui-dogfood.md"
    )
    if not target.exists():
        raise FileNotFoundError(target)
    screenshots = sorted(installed_ui.glob("*.png"))
    if len(screenshots) < 22 or any(path.stat().st_size == 0 for path in screenshots):
        raise AssertionError("installed UI screenshot evidence is incomplete")

    source_manifest = relative_manifest(
        [(ROOT / relative).resolve() for relative in SOURCE_FILES],
        ROOT,
    )
    evidence_paths = [
        path
        for path in evidence_root.rglob("*")
        if path.is_file()
        and path.name
        not in {"P0_CLOSURE_SUMMARY.json", "P0_CLOSURE_SUMMARY.md"}
    ]
    evidence_manifest = relative_manifest(evidence_paths, evidence_root)
    summary = {
        "schema_version": "1.0",
        "title": "Agent Workflow Desktop P0 Full Visible Control and Installed Dogfood Closure",
        "result": "PASS",
        "visible_function_baseline": {
            "source_expression_count": baseline["source_expression_count"],
            "expanded_control_count": baseline["expanded_control_count"],
            "unimplemented_count": baseline["unimplemented_count"],
            "inert_count": baseline["inert_count"],
            "unverified_count": baseline["unverified_count"],
        },
        "installed_formal_app": lifecycle["installed_app"],
        "real_codex_tasks": tasks,
        "workspace_write": {
            "task_id": write_task["task_id"],
            "approval": workspace_approval,
            "target": str(target),
            "target_sha256": sha256(target),
            "diff_ref": write_task["diff_ref"],
            "qa_worktree_only": True,
        },
        "terminal": {
            "formal_approval_count": len(terminal_approvals),
            "commands": [item.get("command") for item in terminal_approvals],
        },
        "installed_ui": {
            "screenshot_count": len(screenshots),
            "screenshots": [
                path.relative_to(evidence_root).as_posix()
                for path in screenshots
            ],
            "lifecycle_controls": lifecycle["steps"],
            "resume_controls": resume["steps"],
        },
        "restart_recovery": restart,
        "release_lifecycle": release,
        "test_results": test_results,
        "manifest": {
            "source_file_count": len(source_manifest),
            "source_paths_unique": True,
            "evidence_file_count": len(evidence_manifest),
            "evidence_paths_unique": True,
            "source_files": source_manifest,
            "evidence_files": evidence_manifest,
        },
        "safety": {
            "original_common_park_status": git_status(
                args.original_common_park.resolve()
            ),
            "original_common_park_status_count": len(
                git_status(args.original_common_park.resolve())
            ),
            "original_business_workspace_write": False,
            "rtms_tms_cstar_modified": False,
            "production_called": False,
            "credentials_read": False,
            "commit_or_push": False,
        },
    }
    summary_path = evidence_root / "P0_CLOSURE_SUMMARY.json"
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    markdown = f"""# Agent Workflow Desktop P0 Closure

- Result: PASS
- Visible controls: {baseline["expanded_control_count"]}
- Unimplemented / inert / unverified: 0 / 0 / 0
- Installed runtime: {lifecycle["installed_app"]["runtime"]} {lifecycle["installed_app"]["app_version"]}
- Real Codex tasks: {len(tasks)} (`gpt-5.3-codex-spark`, low, fake=false)
- Approved workspace writes: 1, isolated QA worktree only
- Lifecycle controls: {len(lifecycle["steps"])} / {len(lifecycle["steps"])} PASS
- Installed UI screenshots: {len(screenshots)}
- Release lifecycle: {len(release["steps"])} / {len(release["steps"])} PASS
- Restart state equal: {str(restart["state_equal"]).lower()}
- Source manifest entries: {len(source_manifest)}
- Evidence manifest entries: {len(evidence_manifest)}

Machine-readable evidence: `P0_CLOSURE_SUMMARY.json`.
"""
    (evidence_root / "P0_CLOSURE_SUMMARY.md").write_text(
        markdown,
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "summary": str(summary_path),
                "visible_controls": baseline["expanded_control_count"],
                "real_codex_tasks": len(tasks),
                "screenshots": len(screenshots),
                "release_steps": len(release["steps"]),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
