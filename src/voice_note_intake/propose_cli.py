from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable
import inspect
import json
import sys
import uuid
from typing import Any, cast

from .clients import ExternalClients
from .config import Config
from .proposals import (
    CaptureForProposal,
    ProposalService,
    Proposer,
    capture_context_for_job,
    capture_context_for_note,
    create_proposer,
    validate_proposal_drafts,
)
from .store import JobStore


async def _resolve(result: Awaitable[Any]) -> Any:
    return await result


def _capture(config: Config, store: JobStore, target: str) -> CaptureForProposal:
    try:
        request_id = str(uuid.UUID(target))
    except ValueError:
        request_id = None
    if request_id is not None and request_id == target:
        job = store.get(request_id)
        if job is None or job.status != "completed":
            raise ValueError("capture request ID does not name a completed capture")
        return capture_context_for_job(config, store, job)
    return capture_context_for_note(config, store, target)


async def _persist(
    config: Config,
    store: JobStore,
    proposer: Proposer,
    capture: CaptureForProposal,
) -> list[dict[str, Any]]:
    clients = ExternalClients(config)
    async with clients:
        service = ProposalService(config, store, clients, proposer)
        return await service.propose_capture(capture)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="voice-note-propose",
        description="Manually run the configured proposer on a capture or vault note.",
    )
    _ = parser.add_argument(
        "target", help="capture request UUID or path to a vault note"
    )
    _ = parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print validated proposals without storing or notifying them",
    )
    args = parser.parse_args(argv)
    target = cast(str, args.target)
    try:
        config = Config.from_env()
        proposer = create_proposer(config)
        if proposer is None:
            raise ValueError(
                "proposals are disabled or no proposer factory is configured"
            )
        store = JobStore(config.state_dir / "jobs.sqlite3")
        capture = _capture(config, store, target)
        if args.dry_run:
            result: Any = proposer.propose(capture)
            if inspect.isawaitable(result):
                result = asyncio.run(_resolve(result))
            proposals = validate_proposal_drafts(result)
        else:
            proposals = asyncio.run(_persist(config, store, proposer, capture))
        print(
            json.dumps(
                {"note_path": capture.note_path, "proposals": proposals},
                ensure_ascii=False,
            )
        )
        return 0
    except Exception as error:  # noqa: BLE001 - CLI boundary reports plugin failures
        print(f"voice-note-propose: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
