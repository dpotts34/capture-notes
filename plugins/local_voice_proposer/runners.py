from __future__ import annotations

from typing import Any, Mapping

from voice_note_intake.config import Config

from .hermes_runner import HermesRunner
from .runner import OmpRunner


class AgentRunners:
    """The omp and Hermes runners behind the app's single runner hook."""

    def __init__(self, config: Config) -> None:
        self.omp = OmpRunner(config)
        self.hermes = HermesRunner(config)

    def capabilities(self) -> dict[str, dict[str, Any]]:
        return {**self.omp.capabilities(), **self.hermes.capabilities()}

    def run(
        self, proposal: Mapping[str, Any], runner: str, options: Mapping[str, Any]
    ) -> None:
        if runner == "omp":
            self.omp.run(proposal, runner, options)
        elif runner == "hermes":
            self.hermes.run(proposal, runner, options)
        else:
            raise ValueError("runner must be omp or hermes")
