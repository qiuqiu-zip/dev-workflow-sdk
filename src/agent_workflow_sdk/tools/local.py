from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


class LocalToolError(RuntimeError):
    pass


@dataclass(slots=True)
class ToolPolicy:
    allowed_actions: set[str] = field(default_factory=set)
    forbidden_actions: set[str] = field(default_factory=set)

    def allows(self, action: str) -> bool:
        if action in self.forbidden_actions:
            return False
        return not self.allowed_actions or action in self.allowed_actions


@dataclass(slots=True)
class ToolExecution:
    provider: str
    action: str
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    blocker: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "action": self.action,
            "ok": self.ok,
            "data": self.data,
            "blocker": self.blocker,
            "message": self.message,
        }


class ToolProvider(Protocol):
    name: str
    policy: ToolPolicy

    def execute(self, action: str, **kwargs: Any) -> ToolExecution:
        ...


class ToolRegistry:
    def __init__(self) -> None:
        self._providers: dict[str, ToolProvider] = {}

    def register(self, provider: ToolProvider) -> None:
        self._providers[provider.name] = provider

    def get(self, name: str) -> ToolProvider:
        try:
            return self._providers[name]
        except KeyError as exc:
            raise LocalToolError(f"unknown tool provider {name!r}") from exc

    def names(self) -> list[str]:
        return sorted(self._providers)


class ToolExecutor:
    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    def execute(self, provider: str, action: str, **kwargs: Any) -> ToolExecution:
        tool = self.registry.get(provider)
        if not tool.policy.allows(action):
            return ToolExecution(
                provider=provider,
                action=action,
                ok=False,
                blocker="TOOL_ACTION_FORBIDDEN",
                message=f"{provider}.{action} is not allowed by policy",
            )
        return tool.execute(action, **kwargs)
