"""Agent Workflow Control Plane public exports."""

from __future__ import annotations

from importlib import import_module as _import_module
from typing import Any as _Any

__version__ = "0.1.1"


def _load_public_api():
    return _import_module("agent_workflow_sdk._public_api")


def __getattr__(name: str) -> _Any:
    module = _load_public_api()
    try:
        value = getattr(module, name)
    except AttributeError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    module = _load_public_api()
    return sorted(set(globals()) | set(module.__all__))


class _LazyPublicNames:
    def _names(self) -> list[str]:
        return list(_load_public_api().__all__)

    def __iter__(self):
        return iter(self._names())

    def __len__(self) -> int:
        return len(self._names())

    def __getitem__(self, index: int) -> str:
        return self._names()[index]


__all__ = _LazyPublicNames()
