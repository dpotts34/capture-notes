from voice_note_intake.config import Config

from .hermes_runner import HermesRunner
from .proposer import OmpProposer
from .runner import OmpRunner
from .runners import AgentRunners


def create_proposer(*, config: Config) -> OmpProposer:
    """Build the omp proposer for the app's VOICE_PROPOSER_FACTORY hook."""
    del config
    return OmpProposer()


def create_runner(*, config: Config) -> AgentRunners:
    """Build the omp and Hermes runners for the app's VOICE_RUNNER_FACTORY hook."""
    return AgentRunners(config)


__all__ = [
    "AgentRunners",
    "HermesRunner",
    "OmpProposer",
    "OmpRunner",
    "create_proposer",
    "create_runner",
]
