from __future__ import annotations

import json
import hashlib
import os
import tempfile
import time
from pathlib import Path

from agent_workflow_sdk.core.errors import ArtifactStoreError as BaseArtifactStoreError
from agent_workflow_sdk.core.models import Artifact
from agent_workflow_sdk.validation.artifact_schema import ArtifactSchemaRegistry


class ArtifactStoreError(BaseArtifactStoreError):
    pass


class ArtifactTaskMismatch(ArtifactStoreError):
    pass


class _FileLock:
    def __init__(self, path: Path, *, timeout_seconds: float = 5.0) -> None:
        self.path = path
        self.timeout_seconds = timeout_seconds
        self._handle = None

    def __enter__(self):
        import msvcrt

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a+b")
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    raise ArtifactStoreError(f"lock timeout for {self.path}")
                time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb):
        import msvcrt

        if self._handle is not None:
            self._handle.seek(0)
            msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            self._handle.close()
        return False


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            temporary_path = Path(handle.name)
        last_error: PermissionError | None = None
        for _ in range(20):
            try:
                os.replace(temporary_path, path)
                temporary_path = None
                return
            except PermissionError as exc:
                last_error = exc
                time.sleep(0.05)
        raise ArtifactStoreError(f"atomic replace failed for {path}: {last_error}")
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _maybe_crash_at_failpoint(name: str) -> None:
    if os.environ.get("AGENT_WORKFLOW_ARTIFACT_STORE_FAILPOINT") == name:
        os._exit(86)


class FileArtifactStore:
    def __init__(
        self,
        root: str | Path,
        schema_registry: ArtifactSchemaRegistry | None = None,
    ) -> None:
        self.root = Path(root)
        self.schema_registry = schema_registry

    def write_artifact(self, artifact: Artifact) -> Artifact:
        self._validate_id(artifact.task_id, "task_id")
        self._validate_id(artifact.artifact_id, "artifact_id")
        if self.schema_registry is not None:
            self.schema_registry.validate_artifact(artifact)
        task_dir = self._task_dir(artifact.task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        path = task_dir / f"{artifact.artifact_id}.json"
        lock_path = self.root / artifact.task_id / "artifact-store.lock"
        with _FileLock(lock_path):
            self._fail_if_repair_required(artifact.task_id)
            transaction_path = self._transaction_path(artifact.task_id, artifact.artifact_id)
            self._write_transaction(
                transaction_path,
                artifact,
                "started",
                {},
            )
            _atomic_write_text(
                path,
                json.dumps(artifact.to_dict(), indent=2, sort_keys=True),
            )
            self._write_transaction(transaction_path, artifact, "artifact_written", {"artifact_path": str(path)})
            _maybe_crash_at_failpoint("artifact_written_before_receipt")
            receipt = self._build_receipt(artifact, path)
            _atomic_write_text(
                self.receipt_path(artifact.task_id, artifact.artifact_id),
                json.dumps(receipt, indent=2, sort_keys=True),
            )
            self._write_transaction(
                transaction_path,
                artifact,
                "receipt_written",
                {"artifact_path": str(path), "receipt_sha256": receipt["receipt_sha256"]},
            )
            _maybe_crash_at_failpoint("receipt_written_before_manifest")
            self._append_manifest_entry(artifact, receipt)
            self._write_transaction(
                transaction_path,
                artifact,
                "committed",
                {"artifact_path": str(path), "receipt_sha256": receipt["receipt_sha256"]},
            )
            transaction_path.unlink(missing_ok=True)
        return artifact

    def read_artifact(self, task_id: str, artifact_id: str) -> Artifact:
        self._validate_id(task_id, "task_id")
        self._validate_id(artifact_id, "artifact_id")
        self._fail_if_repair_required(task_id)
        path = self._task_dir(task_id) / f"{artifact_id}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        artifact = Artifact.from_dict(data)
        if artifact.task_id != task_id:
            raise ArtifactTaskMismatch(
                f"artifact {artifact_id!r} belongs to task {artifact.task_id!r}, "
                f"not {task_id!r}"
            )
        return artifact

    def list_artifacts(self, task_id: str) -> list[Artifact]:
        self._validate_id(task_id, "task_id")
        task_dir = self._task_dir(task_id)
        if not task_dir.exists():
            return []
        artifacts = [
            self.read_artifact(task_id, path.stem)
            for path in sorted(task_dir.glob("*.json"))
        ]
        return artifacts

    def _task_dir(self, task_id: str) -> Path:
        return self.root / task_id / "artifacts"

    def receipt_path(self, task_id: str, artifact_id: str) -> Path:
        self._validate_id(task_id, "task_id")
        self._validate_id(artifact_id, "artifact_id")
        return self.root / task_id / "artifact-receipts" / f"{artifact_id}.json"

    def read_receipt(self, task_id: str, artifact_id: str) -> dict:
        return json.loads(self.receipt_path(task_id, artifact_id).read_text(encoding="utf-8"))

    def latest_manifest_entry(self, task_id: str, artifact_id: str) -> dict | None:
        self._fail_if_repair_required(task_id)
        manifest_path = self.root / task_id / "artifact-manifest.jsonl"
        if not manifest_path.exists():
            return None
        if not self.verify_manifest_chain(task_id):
            return None
        latest = None
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("artifact_id") == artifact_id:
                latest = entry
        return latest

    def verify_manifest_chain(self, task_id: str) -> bool:
        if self._has_pending_transaction(task_id):
            return False
        manifest_path = self.root / task_id / "artifact-manifest.jsonl"
        if not manifest_path.exists():
            return False
        entries = []
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except Exception:
                return False
            entries.append(entry)
        previous_hash = ""
        expected_generation = 1
        for entry in entries:
            if str(entry.get("task_id") or "") != task_id:
                return False
            entry_hash = str(entry.get("manifest_entry_sha256") or "")
            payload = dict(entry)
            payload.pop("manifest_entry_sha256", None)
            computed = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if entry_hash != computed:
                return False
            if str(entry.get("previous_manifest_hash") or "") != previous_hash:
                return False
            if int(entry.get("generation") or 0) != expected_generation:
                return False
            previous_hash = entry_hash
            expected_generation += 1
        latest_by_artifact = {}
        for entry in entries:
            artifact_id = str(entry.get("artifact_id") or "")
            previous_for_artifact = latest_by_artifact.get(artifact_id)
            if previous_for_artifact is None:
                if int(entry.get("artifact_revision") or 0) != 1:
                    return False
                if int(entry.get("supersedes_generation") or 0) != 0:
                    return False
                if str(entry.get("previous_artifact_file_sha256") or ""):
                    return False
                if str(entry.get("previous_receipt_sha256") or ""):
                    return False
            else:
                if int(entry.get("artifact_revision") or 0) != int(previous_for_artifact.get("artifact_revision") or 0) + 1:
                    return False
                if int(entry.get("supersedes_generation") or 0) != int(previous_for_artifact.get("generation") or 0):
                    return False
                if str(entry.get("previous_artifact_file_sha256") or "") != str(previous_for_artifact.get("artifact_file_sha256") or ""):
                    return False
                if str(entry.get("previous_receipt_sha256") or "") != str(previous_for_artifact.get("receipt_sha256") or ""):
                    return False
            latest_by_artifact[artifact_id] = entry
        for entry in latest_by_artifact.values():
            receipt_path = self.receipt_path(
                str(entry.get("task_id") or ""),
                str(entry.get("artifact_id") or ""),
            )
            if not receipt_path.exists():
                return False
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            except Exception:
                return False
            if receipt.get("receipt_sha256") != entry.get("receipt_sha256"):
                return False
            artifact_path = Path(str(receipt.get("artifact_path") or ""))
            if not artifact_path.exists():
                return False
            if hashlib.sha256(artifact_path.read_bytes()).hexdigest() != entry.get("artifact_file_sha256"):
                return False
            if not self._verify_commit_ledger(task_id, entries):
                return False
        if not self._verify_root_commit_ledger(task_id, entries):
            return False
        return expected_generation > 1

    def _build_receipt(self, artifact: Artifact, path: Path) -> dict:
        receipt_dir = self.root / artifact.task_id / "artifact-receipts"
        receipt_dir.mkdir(parents=True, exist_ok=True)
        content_sha256 = hashlib.sha256(
            json.dumps(
                artifact.content,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        file_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        receipt = {
            "task_id": artifact.task_id,
            "artifact_id": artifact.artifact_id,
            "stage_id": artifact.stage_id,
            "schema": artifact.schema,
            "kind": artifact.kind,
            "content_sha256": content_sha256,
            "artifact_file_sha256": file_sha256,
            "artifact_path": str(path),
        }
        receipt["receipt_sha256"] = hashlib.sha256(
            json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return receipt

    def _append_manifest_entry(self, artifact: Artifact, receipt: dict) -> None:
        manifest_path = self.root / artifact.task_id / "artifact-manifest.jsonl"
        previous_hash = ""
        generation = 0
        previous_for_artifact = None
        if manifest_path.exists():
            for line in manifest_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                previous = json.loads(line)
                previous_hash = str(previous.get("manifest_entry_sha256") or "")
                generation = max(generation, int(previous.get("generation") or 0))
                if previous.get("artifact_id") == artifact.artifact_id:
                    previous_for_artifact = previous
        artifact_revision = int(previous_for_artifact.get("artifact_revision") or 0) + 1 if previous_for_artifact else 1
        entry = {
            "task_id": artifact.task_id,
            "artifact_id": artifact.artifact_id,
            "stage_id": artifact.stage_id,
            "schema": artifact.schema,
            "generation": generation + 1,
            "artifact_revision": artifact_revision,
            "supersedes_generation": int(previous_for_artifact.get("generation") or 0) if previous_for_artifact else 0,
            "previous_artifact_file_sha256": str(previous_for_artifact.get("artifact_file_sha256") or "") if previous_for_artifact else "",
            "previous_receipt_sha256": str(previous_for_artifact.get("receipt_sha256") or "") if previous_for_artifact else "",
            "content_sha256": receipt["content_sha256"],
            "artifact_file_sha256": receipt["artifact_file_sha256"],
            "receipt_sha256": receipt["receipt_sha256"],
            "previous_manifest_hash": previous_hash,
        }
        entry["manifest_entry_sha256"] = hashlib.sha256(
            json.dumps(entry, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        existing = manifest_path.read_text(encoding="utf-8") if manifest_path.exists() else ""
        _maybe_crash_at_failpoint("manifest_replace")
        _atomic_write_text(manifest_path, existing + json.dumps(entry, sort_keys=True) + "\n")
        self._append_commit_ledger_entry(artifact.task_id, entry)

    def _commit_ledger_path(self, task_id: str) -> Path:
        return self.root / task_id / "artifact-commit-ledger.jsonl"

    def _append_commit_ledger_entry(self, task_id: str, manifest_entry: dict) -> None:
        ledger_path = self._commit_ledger_path(task_id)
        previous_hash = ""
        if ledger_path.exists():
            for line in ledger_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    previous_hash = str(json.loads(line).get("ledger_entry_sha256") or "")
        entry = {
            "task_id": task_id,
            "artifact_id": manifest_entry["artifact_id"],
            "generation": manifest_entry["generation"],
            "artifact_revision": manifest_entry["artifact_revision"],
            "manifest_entry_sha256": manifest_entry["manifest_entry_sha256"],
            "previous_ledger_hash": previous_hash,
        }
        entry["ledger_entry_sha256"] = hashlib.sha256(
            json.dumps(entry, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        existing = ledger_path.read_text(encoding="utf-8") if ledger_path.exists() else ""
        _atomic_write_text(ledger_path, existing + json.dumps(entry, sort_keys=True) + "\n")
        self._append_root_commit_ledger_entry(task_id, entry)

    def _verify_commit_ledger(self, task_id: str, manifest_entries: list[dict]) -> bool:
        ledger_path = self._commit_ledger_path(task_id)
        if not ledger_path.exists():
            return False
        ledger_entries = []
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                ledger_entries.append(json.loads(line))
            except Exception:
                return False
        if len(ledger_entries) != len(manifest_entries):
            return False
        previous_hash = ""
        for ledger_entry, manifest_entry in zip(ledger_entries, manifest_entries):
            if ledger_entry.get("task_id") != task_id:
                return False
            if ledger_entry.get("artifact_id") != manifest_entry.get("artifact_id"):
                return False
            if int(ledger_entry.get("generation") or 0) != int(manifest_entry.get("generation") or 0):
                return False
            if int(ledger_entry.get("artifact_revision") or 0) != int(manifest_entry.get("artifact_revision") or 0):
                return False
            if ledger_entry.get("manifest_entry_sha256") != manifest_entry.get("manifest_entry_sha256"):
                return False
            if str(ledger_entry.get("previous_ledger_hash") or "") != previous_hash:
                return False
            entry_hash = str(ledger_entry.get("ledger_entry_sha256") or "")
            payload = dict(ledger_entry)
            payload.pop("ledger_entry_sha256", None)
            computed = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if entry_hash != computed:
                return False
            previous_hash = entry_hash
        return True

    def _root_commit_ledger_path(self) -> Path:
        return self.root / "_artifact-store" / "root-commit-ledger.jsonl"

    def _append_root_commit_ledger_entry(self, task_id: str, task_ledger_entry: dict) -> None:
        ledger_path = self._root_commit_ledger_path()
        with _FileLock(ledger_path.with_suffix(ledger_path.suffix + ".lock")):
            previous_hash = ""
            if ledger_path.exists():
                for line in ledger_path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        previous_hash = str(json.loads(line).get("root_ledger_entry_sha256") or "")
            entry = {
                "task_id": task_id,
                "artifact_id": task_ledger_entry["artifact_id"],
                "generation": task_ledger_entry["generation"],
                "artifact_revision": task_ledger_entry["artifact_revision"],
                "manifest_entry_sha256": task_ledger_entry["manifest_entry_sha256"],
                "task_ledger_entry_sha256": task_ledger_entry["ledger_entry_sha256"],
                "previous_root_ledger_hash": previous_hash,
            }
            entry["root_ledger_entry_sha256"] = hashlib.sha256(
                json.dumps(entry, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            existing = ledger_path.read_text(encoding="utf-8") if ledger_path.exists() else ""
            _atomic_write_text(ledger_path, existing + json.dumps(entry, sort_keys=True) + "\n")

    def _verify_root_commit_ledger(self, task_id: str, manifest_entries: list[dict]) -> bool:
        ledger_path = self._root_commit_ledger_path()
        if not ledger_path.exists():
            return False
        root_entries = []
        previous_hash = ""
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except Exception:
                return False
            if str(entry.get("previous_root_ledger_hash") or "") != previous_hash:
                return False
            entry_hash = str(entry.get("root_ledger_entry_sha256") or "")
            payload = dict(entry)
            payload.pop("root_ledger_entry_sha256", None)
            computed = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if entry_hash != computed:
                return False
            previous_hash = entry_hash
            root_entries.append(entry)
        task_entries = [entry for entry in root_entries if entry.get("task_id") == task_id]
        if len(task_entries) != len(manifest_entries):
            return False
        for root_entry, manifest_entry in zip(task_entries, manifest_entries):
            if root_entry.get("artifact_id") != manifest_entry.get("artifact_id"):
                return False
            if int(root_entry.get("generation") or 0) != int(manifest_entry.get("generation") or 0):
                return False
            if int(root_entry.get("artifact_revision") or 0) != int(manifest_entry.get("artifact_revision") or 0):
                return False
            if root_entry.get("manifest_entry_sha256") != manifest_entry.get("manifest_entry_sha256"):
                return False
        return True

    def _transaction_path(self, task_id: str, artifact_id: str) -> Path:
        return self.root / task_id / "artifact-transactions" / f"{artifact_id}.json"

    def _write_transaction(
        self,
        path: Path,
        artifact: Artifact,
        status: str,
        extra: dict,
    ) -> None:
        payload = {
            "task_id": artifact.task_id,
            "artifact_id": artifact.artifact_id,
            "stage_id": artifact.stage_id,
            "status": status,
            "updated_at_epoch": time.time(),
            **extra,
        }
        payload["transaction_sha256"] = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True))

    def _pending_transactions(self, task_id: str) -> list[Path]:
        pending = []
        for path in sorted((self.root / task_id / "artifact-transactions").glob("*.json")):
            try:
                transaction = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pending.append(path)
                continue
            if transaction.get("status") == "committed":
                path.unlink(missing_ok=True)
                continue
            pending.append(path)
        return pending

    def _has_pending_transaction(self, task_id: str) -> bool:
        transactions = self._pending_transactions(task_id)
        if not transactions:
            return False
        repair_path = self.root / task_id / "artifact-repair-required.json"
        _atomic_write_text(
            repair_path,
            json.dumps(
                {
                    "task_id": task_id,
                    "status": "repair_required",
                    "pending_transactions": [str(path) for path in transactions],
                },
                indent=2,
                sort_keys=True,
            ),
        )
        return True

    def _fail_if_repair_required(self, task_id: str) -> None:
        if self._has_pending_transaction(task_id):
            raise ArtifactStoreError(f"artifact store repair_required for task {task_id}")

    @staticmethod
    def _validate_id(value: str, field_name: str) -> None:
        if not value or any(part in value for part in ("/", "\\", "..")):
            raise ValueError(f"{field_name} must be a simple identifier")
