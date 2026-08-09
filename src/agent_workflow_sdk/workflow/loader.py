from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any


class WorkflowLoaderError(RuntimeError):
    pass


class WorkflowLoader:
    def load(self, source: dict[str, Any] | str | Path) -> dict[str, Any]:
        if isinstance(source, dict):
            return deepcopy(source)

        path = Path(source)
        suffix = path.suffix.lower()
        if suffix == ".json":
            return json.loads(path.read_text(encoding="utf-8"))
        if suffix in {".yaml", ".yml"}:
            raise WorkflowLoaderError(
                "YAML workflow files are not supported in this version; use JSON."
            )
        raise WorkflowLoaderError(
            f"unsupported workflow file extension {suffix!r}; use .json"
        )
