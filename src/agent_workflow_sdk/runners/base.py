from __future__ import annotations

from abc import ABC, abstractmethod

from agent_workflow_sdk.core.models import ContextPackage, RunnerCapabilities, StageResult


class BaseRunner(ABC):
    @property
    def name(self) -> str:
        return self.__class__.__name__

    @property
    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(runner_name=self.name)

    @abstractmethod
    def run(self, context: ContextPackage) -> StageResult:
        """Run one workflow stage."""
