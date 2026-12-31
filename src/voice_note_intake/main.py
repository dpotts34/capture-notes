from __future__ import annotations

import argparse
import asyncio
import logging
import os
from collections.abc import AsyncIterator

from aiohttp import web

from .api import (
    CONFIG_KEY,
    PUBLISH_DELETION_KEY,
    STORE_KEY,
    WAKE_KEY,
    create_api,
)
from .capture_app import add_capture_routes
from .clients import ExternalClients
from .config import Config
from .store import JobStore
from .mounts import archive_available
from .proposal_api import add_proposal_routes
from .push_api import add_push_routes
from .proposal_runs import ProposalNoteIndex, ProposalRunner
from .proposals import (
    ProposalScheduler,
    ProposalService,
    create_proposer,
    create_runner,
)
from .spool import open_private_directory, private_directory_available
from .worker import Worker
from .writer import InboxWriter
from .vault_sync import VaultSync, create_vault_sync
from .web_push import WebPushSender, load_or_create_vapid

CLIENTS_KEY = web.AppKey("clients", ExternalClients)
WORKER_KEY = web.AppKey("worker", Worker)
PROPOSAL_SCHEDULER_KEY = web.AppKey("proposal_scheduler", ProposalScheduler)

log = logging.getLogger(__name__)


def _path_available(path) -> bool:
    return path.is_dir() and os.access(path, os.R_OK | os.W_OK | os.X_OK)


async def _health(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    database_ok = request.app[STORE_KEY].is_operable()
    archive_ok, archive_details = archive_available(
        config.archive_dir, config.require_nfs_mount
    )
    try:
        inbox = InboxWriter(config)._inbox()
        inbox_ok = _path_available(inbox)
        inbox_error = None
    except (OSError, ValueError) as error:
        inbox_ok = False
        inbox_error = str(error)
    task = getattr(request.app[WORKER_KEY], "_task", None)
    worker_alive = task is not None and not task.done()
    paths = {
        "state": {"usable": private_directory_available(config.state_dir)},
        "spool": {"usable": private_directory_available(config.state_dir / "spool")},
        "archive": archive_details,
        "vault": {"usable": _path_available(config.vault_dir)},
        "inbox": {
            "usable": inbox_ok,
            "path": config.inbox.as_posix(),
            "error": inbox_error,
        },
    }
    ready = (
        paths["state"]["usable"]
        and paths["spool"]["usable"]
        and archive_ok
        and paths["vault"]["usable"]
        and inbox_ok
        and database_ok
        and worker_alive
    )
    return web.json_response(
        {
            "ready": ready,
            "database": {"operable": database_ok},
            "paths": paths,
            "worker": {"alive": worker_alive},
            "dependencies": {
                "asr": {"configured": bool(config.asr_url), "reachable": "not_probed"},
                "llm": {"configured": bool(config.llm_url), "reachable": "not_probed"},
                "ntfy": {
                    "configured": bool(config.ntfy_url),
                    "reachable": "not_probed",
                },
            },
        },
        status=200 if ready else 503,
    )


async def _lifecycle(app: web.Application) -> AsyncIterator[None]:
    clients = app[CLIENTS_KEY]
    worker = app[WORKER_KEY]
    scheduler = app[PROPOSAL_SCHEDULER_KEY]
    await clients.__aenter__()
    worker._task = asyncio.create_task(worker.run(), name="voice-note-worker")
    scheduler_task = None
    if worker.proposal_service.proposer is not None:
        scheduler_task = asyncio.create_task(scheduler.run(), name="proposal-scheduler")
        scheduler.wake()
    worker.wake()
    try:
        yield
    finally:
        worker.stop()
        if scheduler_task is not None:
            scheduler.stop()
            scheduler_task.cancel()
        worker._task.cancel()
        try:
            try:
                await worker._task
            except asyncio.CancelledError:
                pass
            if scheduler_task is not None:
                try:
                    await scheduler_task
                except asyncio.CancelledError:
                    pass
        finally:
            await clients.close()


def _deletion_publisher(syncer):
    """Publishes in the background; a failed attempt is left to the next sync."""
    tasks: set[asyncio.Task] = set()

    async def sync() -> None:
        try:
            await asyncio.to_thread(syncer.run)
        except Exception:
            log.exception("could not publish a deleted note")

    def publish() -> None:
        if syncer is not None:
            task = asyncio.create_task(sync())
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    return publish


def create_app(
    config: Config | None = None,
    *,
    clock=None,
) -> web.Application:
    config = config or Config.from_env()
    syncer = create_vault_sync(config)
    proposer = create_proposer(config)
    for path, label in (
        (config.state_dir, "state"),
        (config.state_dir / "spool", "spool"),
    ):
        os.close(open_private_directory(path, create=True, label=label))
    store = JobStore(config.state_dir / "jobs.sqlite3")
    app = create_api(config, store)
    # The built-in sync refuses to publish while a tracked note is missing.
    delete_notes = not isinstance(syncer, VaultSync)
    add_capture_routes(app, config, delete_notes=delete_notes)
    if delete_notes:
        app[PUBLISH_DELETION_KEY] = _deletion_publisher(syncer)
    clients = ExternalClients(config)
    if config.web_push_enabled:
        sender = WebPushSender(
            config, store, load_or_create_vapid(config.web_push_key_path)
        )
        clients.web_push = sender
        add_push_routes(app, store, sender)
    runner = create_runner(config) if proposer is not None else None
    note_index = ProposalNoteIndex(config, store, InboxWriter(config), syncer)
    proposal_service = ProposalService(config, store, clients, proposer, clock=clock)
    proposal_service.note_index = note_index
    run_service = ProposalRunner(config, store, clients, runner, note_index)
    scheduler = ProposalScheduler(
        config, store, clients, clock=clock, run_service=run_service
    )
    if proposer is not None:
        add_proposal_routes(
            app,
            config,
            store,
            clients,
            proposal_service,
            scheduler.clock,
            scheduler.wake,
            run_service=run_service,
        )
    worker = Worker(
        config,
        store,
        clients,
        InboxWriter(config),
        syncer,
        proposal_service=proposal_service,
    )
    app[CLIENTS_KEY] = clients
    app[WORKER_KEY] = worker
    app[PROPOSAL_SCHEDULER_KEY] = scheduler
    app[WAKE_KEY] = worker.wake
    app.router.add_get("/health", _health)
    app.cleanup_ctx.append(_lifecycle)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Durable voice-note intake service")
    parser.add_argument("--host", help="override configured bind host")
    parser.add_argument("--port", type=int, help="override configured bind port")
    args = parser.parse_args()
    try:
        config = Config.from_env()
    except ValueError as error:
        parser.error(str(error))
    web.run_app(
        create_app(config),
        host=args.host or config.bind_host,
        port=args.port or config.bind_port,
    )


if __name__ == "__main__":
    main()
