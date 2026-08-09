import json
import hashlib
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

from agent_workflow_sdk import Artifact, FileArtifactStore
from agent_workflow_sdk.memory.artifact_store import ArtifactTaskMismatch
from tests.helpers import workspace_temp_dir


def test_file_artifact_store_writes_reads_and_lists_same_task():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        artifact = Artifact(
            task_id="task-a",
            artifact_id="plan",
            stage_id="plan",
            name="plan",
            kind="json",
            content={"ok": True},
        )

        store.write_artifact(artifact)

        assert store.read_artifact("task-a", "plan").to_dict() == artifact.to_dict()
        assert [item.artifact_id for item in store.list_artifacts("task-a")] == [
            "plan"
        ]


def test_file_artifact_store_rejects_cross_task_artifact():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        task_b_dir = temp_dir / "task-b" / "artifacts"
        task_b_dir.mkdir(parents=True)
        wrong = Artifact(
            task_id="task-a",
            artifact_id="plan",
            stage_id="plan",
            name="plan",
            kind="json",
            content={},
        )
        (task_b_dir / "plan.json").write_text(
            json.dumps(wrong.to_dict()),
            encoding="utf-8",
        )

        with pytest.raises(ArtifactTaskMismatch):
            store.read_artifact("task-b", "plan")


def test_file_artifact_store_rejects_manifest_entry_hash_tamper():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="plan",
                stage_id="plan",
                name="plan",
                kind="json",
                content={"ok": True},
            )
        )
        manifest = temp_dir / "task-a" / "artifact-manifest.jsonl"
        entry = json.loads(manifest.read_text(encoding="utf-8").splitlines()[0])
        entry["schema"] = "forged"
        manifest.write_text(json.dumps(entry, sort_keys=True) + "\n", encoding="utf-8")

        assert store.latest_manifest_entry("task-a", "plan") is None
        assert store.verify_manifest_chain("task-a") is False


def test_file_artifact_store_rejects_deleted_middle_manifest_entry():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        for artifact_id in ("one", "two", "three"):
            store.write_artifact(
                Artifact(
                    task_id="task-a",
                    artifact_id=artifact_id,
                    stage_id="plan",
                    name=artifact_id,
                    kind="json",
                    content={"artifact": artifact_id},
                )
            )
        manifest = temp_dir / "task-a" / "artifact-manifest.jsonl"
        lines = manifest.read_text(encoding="utf-8").splitlines()
        manifest.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")

        assert store.latest_manifest_entry("task-a", "three") is None
        assert store.verify_manifest_chain("task-a") is False


def test_file_artifact_store_rejects_cross_task_full_trio_copy():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="plan",
                stage_id="plan",
                name="plan",
                kind="json",
                content={"ok": True},
            )
        )
        task_b = temp_dir / "task-b"
        task_b.mkdir(parents=True)
        (task_b / "artifacts").mkdir()
        (task_b / "artifact-receipts").mkdir()
        (task_b / "artifact-manifest.jsonl").write_text(
            (temp_dir / "task-a" / "artifact-manifest.jsonl").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (task_b / "artifacts" / "plan.json").write_text(
            (temp_dir / "task-a" / "artifacts" / "plan.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (task_b / "artifact-receipts" / "plan.json").write_text(
            (temp_dir / "task-a" / "artifact-receipts" / "plan.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        assert store.latest_manifest_entry("task-b", "plan") is None
        assert store.verify_manifest_chain("task-b") is False


def test_file_artifact_store_rejects_joint_forged_trio_without_store_ledger():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="plan",
                stage_id="plan",
                name="plan",
                kind="json",
                content={"ok": True},
            )
        )
        artifact_path = temp_dir / "task-a" / "artifacts" / "plan.json"
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        artifact["content"] = {"forged": True}
        artifact_path.write_text(json.dumps(artifact, indent=2, sort_keys=True), encoding="utf-8")
        artifact_file_sha = hashlib.sha256(artifact_path.read_bytes()).hexdigest()

        receipt_path = temp_dir / "task-a" / "artifact-receipts" / "plan.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt["content_sha256"] = hashlib.sha256(
            json.dumps({"forged": True}, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        receipt["artifact_file_sha256"] = artifact_file_sha
        receipt.pop("receipt_sha256", None)
        receipt["receipt_sha256"] = hashlib.sha256(
            json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")

        manifest_path = temp_dir / "task-a" / "artifact-manifest.jsonl"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8").splitlines()[0])
        manifest["content_sha256"] = receipt["content_sha256"]
        manifest["artifact_file_sha256"] = artifact_file_sha
        manifest["receipt_sha256"] = receipt["receipt_sha256"]
        manifest.pop("manifest_entry_sha256", None)
        manifest["manifest_entry_sha256"] = hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        manifest_path.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")

        assert store.latest_manifest_entry("task-a", "plan") is None
        assert store.verify_manifest_chain("task-a") is False


def test_file_artifact_store_root_ledger_is_outside_task_dir_and_required():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="plan",
                stage_id="plan",
                name="Plan",
                kind="plan",
                schema="plan",
                content={"version": 1},
            )
        )
        root_ledger = temp_dir / "_artifact-store" / "root-commit-ledger.jsonl"
        assert root_ledger.exists()
        assert not root_ledger.is_relative_to(temp_dir / "task-a")
        root_ledger.unlink()

        assert store.latest_manifest_entry("task-a", "plan") is None
        assert store.verify_manifest_chain("task-a") is False


def test_file_artifact_store_rejects_task_directory_replay_against_root_ledger():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="plan",
                stage_id="plan",
                name="Plan",
                kind="plan",
                schema="plan",
                content={"version": 1},
            )
        )
        snapshot = temp_dir / "task-a-snapshot"
        shutil.copytree(temp_dir / "task-a", snapshot)
        store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="plan",
                stage_id="plan",
                name="Plan",
                kind="plan",
                schema="plan",
                content={"version": 2},
            )
        )
        shutil.rmtree(temp_dir / "task-a")
        shutil.copytree(snapshot, temp_dir / "task-a")

        assert store.latest_manifest_entry("task-a", "plan") is None
        assert store.verify_manifest_chain("task-a") is False


def test_file_artifact_store_rejects_artifact_without_receipt_or_manifest():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        artifact = Artifact(
            task_id="task-a",
            artifact_id="plan",
            stage_id="plan",
            name="plan",
            kind="json",
            content={"ok": True},
        )
        artifact_dir = temp_dir / "task-a" / "artifacts"
        artifact_dir.mkdir(parents=True)
        (artifact_dir / "plan.json").write_text(
            json.dumps(artifact.to_dict(), sort_keys=True),
            encoding="utf-8",
        )

        assert store.latest_manifest_entry("task-a", "plan") is None
        assert store.verify_manifest_chain("task-a") is False


def test_file_artifact_store_rejects_receipt_without_manifest():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="plan",
                stage_id="plan",
                name="plan",
                kind="json",
                content={"ok": True},
            )
        )
        (temp_dir / "task-a" / "artifact-manifest.jsonl").unlink()

        assert store.latest_manifest_entry("task-a", "plan") is None
        assert store.verify_manifest_chain("task-a") is False


def test_file_artifact_store_rejects_manifest_with_missing_latest_receipt():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="plan",
                stage_id="plan",
                name="plan",
                kind="json",
                content={"ok": True},
            )
        )
        (temp_dir / "task-a" / "artifact-receipts" / "plan.json").unlink()

        assert store.latest_manifest_entry("task-a", "plan") is None
        assert store.verify_manifest_chain("task-a") is False


def test_file_artifact_store_rejects_manifest_with_missing_latest_artifact_file():
    with workspace_temp_dir() as temp_dir:
        store = FileArtifactStore(temp_dir)
        store.write_artifact(
            Artifact(
                task_id="task-a",
                artifact_id="plan",
                stage_id="plan",
                name="plan",
                kind="json",
                content={"ok": True},
            )
        )
        (temp_dir / "task-a" / "artifacts" / "plan.json").unlink()

        assert store.latest_manifest_entry("task-a", "plan") is None
        assert store.verify_manifest_chain("task-a") is False


@pytest.mark.parametrize(
    "failpoint",
    [
        "artifact_written_before_receipt",
        "receipt_written_before_manifest",
        "manifest_replace",
    ],
)
def test_file_artifact_store_fails_closed_after_process_crash_mid_commit(failpoint):
    with workspace_temp_dir() as temp_dir:
        script = """
import sys
from agent_workflow_sdk import Artifact, FileArtifactStore
store = FileArtifactStore(sys.argv[1])
store.write_artifact(
    Artifact(
        task_id='task-a',
        artifact_id='plan',
        stage_id='plan',
        name='plan',
        kind='json',
        content={'ok': True},
    )
)
"""
        env = {
            **os.environ,
            "PYTHONPATH": str((__import__("pathlib").Path.cwd() / "src")),
            "AGENT_WORKFLOW_ARTIFACT_STORE_FAILPOINT": failpoint,
        }
        process = subprocess.run(
            [sys.executable, "-c", script, str(temp_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        store = FileArtifactStore(temp_dir)

        assert process.returncode == 86
        assert store.verify_manifest_chain("task-a") is False
        repair_required = temp_dir / "task-a" / "artifact-repair-required.json"
        assert repair_required.exists()
        repair = json.loads(repair_required.read_text(encoding="utf-8"))
        assert repair["status"] == "repair_required"


def test_file_artifact_store_serializes_two_process_same_artifact_id_writes():
    with workspace_temp_dir() as temp_dir:
        script = """
import json
import os
import sys
import time
from pathlib import Path
from agent_workflow_sdk import Artifact, FileArtifactStore
root = Path(sys.argv[1])
writer = sys.argv[2]
ready = root / 'ready' / f'{writer}.json'
release = root / 'release'
out = root / 'out' / f'{writer}.json'
ready.parent.mkdir(parents=True, exist_ok=True)
out.parent.mkdir(parents=True, exist_ok=True)
ready.write_text(json.dumps({'pid': os.getpid(), 'writer': writer, 'ready_at': time.time()}), encoding='utf-8')
while not release.exists():
    time.sleep(0.01)
started_at = time.time()
try:
    store = FileArtifactStore(root)
    store.write_artifact(
        Artifact(
            task_id='task-a',
            artifact_id='plan',
            stage_id='plan',
            name='plan',
            kind='json',
            content={'writer': writer},
        )
    )
    result = {'ok': True, 'writer': writer, 'pid': os.getpid(), 'started_at': started_at, 'ended_at': time.time()}
except Exception as exc:
    result = {'ok': False, 'writer': writer, 'pid': os.getpid(), 'started_at': started_at, 'ended_at': time.time(), 'error': str(exc)}
out.write_text(json.dumps(result, sort_keys=True), encoding='utf-8')
print(json.dumps(result, sort_keys=True))
"""
        env = {**os.environ, "PYTHONPATH": str((__import__("pathlib").Path.cwd() / "src"))}
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(temp_dir), writer],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            for writer in ("one", "two")
        ]
        ready_dir = temp_dir / "ready"
        deadline = time.time() + 10
        while time.time() < deadline:
            if ready_dir.exists() and len(list(ready_dir.glob("*.json"))) == 2:
                break
            time.sleep(0.02)
        assert len(list(ready_dir.glob("*.json"))) == 2
        (temp_dir / "release").write_text("go", encoding="utf-8")
        completed = [process.communicate(timeout=10) for process in processes]
        assert all(process.returncode == 0 for process in processes), completed
        results = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted((temp_dir / "out").glob("*.json"))
        ]
        ready_records = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(ready_dir.glob("*.json"))
        ]

        store = FileArtifactStore(temp_dir)
        manifest_lines = [
            json.loads(line)
            for line in (temp_dir / "task-a" / "artifact-manifest.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

        assert {record["pid"] for record in ready_records} == {result["pid"] for result in results}
        assert all(result["ok"] for result in results), {
            "results": results,
            "completed": completed,
        }
        assert store.verify_manifest_chain("task-a") is True
        assert len(manifest_lines) == 2
        assert [entry["generation"] for entry in manifest_lines] == [1, 2]
        assert [entry["artifact_revision"] for entry in manifest_lines] == [1, 2]
        assert manifest_lines[0]["supersedes_generation"] == 0
        assert manifest_lines[1]["supersedes_generation"] == 1
        assert manifest_lines[1]["previous_artifact_file_sha256"] == manifest_lines[0]["artifact_file_sha256"]
        assert manifest_lines[1]["previous_receipt_sha256"] == manifest_lines[0]["receipt_sha256"]
        assert store.latest_manifest_entry("task-a", "plan")["generation"] == 2
        assert not list((temp_dir / "task-a").glob("*.tmp"))


def test_atomic_write_text_uses_unique_temp_files_for_concurrent_writers():
    with workspace_temp_dir() as temp_dir:
        from agent_workflow_sdk.memory.artifact_store import _atomic_write_text

        target = temp_dir / "conversation_registry.json"
        barrier = threading.Barrier(8)

        def write(index: int) -> None:
            barrier.wait()
            _atomic_write_text(target, json.dumps({"writer": index}))

        threads = [threading.Thread(target=write, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()

        payload = json.loads(target.read_text(encoding="utf-8"))
        assert payload["writer"] in range(8)
        assert not list(temp_dir.glob(".conversation_registry.json.*.tmp"))
