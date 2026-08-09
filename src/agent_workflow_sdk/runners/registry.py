from __future__ import annotations

from collections.abc import Callable

from agent_workflow_sdk.core.errors import RunnerRegistryError as BaseRunnerRegistryError
from agent_workflow_sdk.core.models import RunnerCapabilities
from agent_workflow_sdk.runners.base import BaseRunner
from agent_workflow_sdk.runners.mock_runner import MockRunner


RunnerFactory = Callable[[], BaseRunner]


class RunnerRegistryError(BaseRunnerRegistryError):
    pass


class RunnerNotFound(RunnerRegistryError):
    pass


class RunnerRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, BaseRunner | RunnerFactory] = {}
        self._capabilities: dict[str, RunnerCapabilities] = {}

    def register(
        self,
        name: str,
        runner: BaseRunner | RunnerFactory,
        capabilities: RunnerCapabilities | None = None,
    ) -> None:
        if not name:
            raise ValueError("runner name is required")
        self._entries[name] = runner
        inferred = capabilities or self._infer_capabilities(name, runner)
        if inferred is not None:
            self._capabilities[name] = inferred

    def get(self, name: str) -> BaseRunner:
        try:
            entry = self._entries[name]
        except KeyError as exc:
            raise RunnerNotFound(f"runner {name!r} is not registered") from exc
        if isinstance(entry, BaseRunner):
            return entry
        runner = entry()
        if not isinstance(runner, BaseRunner):
            raise RunnerRegistryError(f"runner factory {name!r} returned invalid runner")
        return runner

    def get_capabilities(self, name: str) -> RunnerCapabilities:
        if name in self._capabilities:
            return self._capabilities[name]
        runner = self.get(name)
        capabilities = runner.capabilities
        self._capabilities[name] = capabilities
        return capabilities

    def has(self, name: str) -> bool:
        return name in self._entries

    @staticmethod
    def _infer_capabilities(
        name: str,
        runner: BaseRunner | RunnerFactory,
    ) -> RunnerCapabilities | None:
        if isinstance(runner, BaseRunner):
            return runner.capabilities
        capabilities = getattr(runner, "capabilities", None)
        if isinstance(capabilities, RunnerCapabilities):
            return capabilities
        runner_name = getattr(runner, "name", None)
        if isinstance(runner_name, str):
            return RunnerCapabilities(runner_name=runner_name)
        return RunnerCapabilities(runner_name=name)

    @classmethod
    def with_defaults(cls) -> "RunnerRegistry":
        registry = cls()
        registry.register("mock", MockRunner)
        registry.register("mock_runner", MockRunner)
        return registry
