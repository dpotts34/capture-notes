import hashlib
import asyncio
import os
import threading
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from voice_note_intake.api import create_api
from voice_note_intake.clients import ExternalClients
from voice_note_intake.config import Config
from voice_note_intake.note_action import NoteAction
from voice_note_intake import spool as spool_module
from voice_note_intake import worker as worker_module
from voice_note_intake.store import Job, JobStore
from voice_note_intake.worker import Worker
from voice_note_intake.writer import InboxWriter


class RecordingStore(JobStore):
    def __init__(self, path):
        super().__init__(path)
        self.transitions = []

    def transition(self, request_id, status, **updates):
        self.transitions.append(status)
        return super().transition(request_id, status, **updates)


def make_job(config: Config, data=b"voice"):
    request_id = str(uuid.uuid4())
    spool = config.state_dir / "spool" / f"{request_id}.audio"
    spool.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    spool.parent.chmod(0o700)
    spool.write_bytes(data)
    return Job(
        request_id=request_id, thread_id=str(uuid.uuid4()), sha256=hashlib.sha256(data).hexdigest(),
        original_filename="memo.m4a", stored_filename=spool.name, content_type="audio/mp4",
        byte_count=len(data), spool_path=str(spool),
    )


@pytest.fixture
async def services():
    seen = {"notifies": []}

    async def asr(request):
        part = await (await request.multipart()).next()
        seen["audio"] = await part.read()
        return web.json_response({"text": "raw transcript"})

    async def llm(request):
        seen["llm"] = await request.json()
        content = '{"title":"Voice idea","body":"Useful body","tags":["inbox"],"summary":"Useful summary"}'
        return web.json_response({"choices": [{"message": {"content": content}}]})

    async def ntfy(request):
        seen["notifies"].append({"message": await request.text(), "headers": dict(request.headers)})
        return web.json_response({"id": f"event-{len(seen['notifies'])}"})

    app = web.Application()
    app.router.add_post("/asr", asr)
    app.router.add_post("/llm", llm)
    app.router.add_post("/ntfy", ntfy)
    async with TestServer(app) as server:
        yield server, seen


def make_config(tmp_path, server):
    state, archive, vault = tmp_path / "state", tmp_path / "archive", tmp_path / "vault"
    archive.mkdir(exist_ok=True)
    vault.mkdir(exist_ok=True)
    return replace(
        Config.from_env(), state_dir=state, archive_dir=archive, vault_dir=vault,
        asr_url=str(server.make_url("/asr")), llm_url=str(server.make_url("/llm")),
        ntfy_url=str(server.make_url("/ntfy")), max_retries=2, require_nfs_mount=False,
    )


def test_archive_retry_syncs_existing_destination_after_directory_sync_failure(tmp_path: Path, monkeypatch):
    archive = tmp_path / "archive"
    vault = tmp_path / "vault"
    archive.mkdir()
    vault.mkdir()
    config = replace(
        Config.from_env(), state_dir=tmp_path / "state", archive_dir=archive,
        vault_dir=vault, require_nfs_mount=False,
    )
    item = make_job(config)
    worker = Worker(config, JobStore(config.state_dir / "jobs.sqlite3"), object(), InboxWriter(config))
    real_fsync = os.fsync
    calls = 0

    def fail_first_directory_sync(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("directory fsync failed")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_first_directory_sync)
    with pytest.raises(OSError, match="directory fsync failed"):
        worker._archive(item)

    destination = archive / item.stored_filename
    assert destination.read_bytes() == b"voice"
    assert worker._archive(item) == destination
    assert calls == 3


def test_archive_rejects_matching_destination_symlink_and_retains_spool(tmp_path: Path):
    archive = tmp_path / "archive"
    vault = tmp_path / "vault"
    archive.mkdir()
    vault.mkdir()
    config = replace(
        Config.from_env(), state_dir=tmp_path / "state", archive_dir=archive,
        vault_dir=vault, require_nfs_mount=False,
    )
    item = make_job(config)
    outside = tmp_path / "outside.audio"
    outside.write_bytes(b"voice")
    destination = archive / item.stored_filename
    destination.symlink_to(outside)
    worker = Worker(config, JobStore(config.state_dir / "jobs.sqlite3"), object(), InboxWriter(config))

    with pytest.raises(OSError, match="regular file"):
        worker._archive(item)

    assert destination.is_symlink()
    assert Path(item.spool_path).read_bytes() == b"voice"
    assert outside.read_bytes() == b"voice"


def test_archive_rejects_nonregular_destination(tmp_path: Path):
    archive = tmp_path / "archive"
    vault = tmp_path / "vault"
    archive.mkdir()
    vault.mkdir()
    config = replace(
        Config.from_env(), state_dir=tmp_path / "state", archive_dir=archive,
        vault_dir=vault, require_nfs_mount=False,
    )
    item = make_job(config)
    destination = archive / item.stored_filename
    destination.mkdir()
    worker = Worker(config, JobStore(config.state_dir / "jobs.sqlite3"), object(), InboxWriter(config))

    with pytest.raises(OSError, match="regular file"):
        worker._archive(item)

    assert destination.is_dir()
    assert Path(item.spool_path).read_bytes() == b"voice"


def test_archive_rejects_fifo_without_waiting_for_writer(tmp_path: Path):
    archive = tmp_path / "archive"
    vault = tmp_path / "vault"
    archive.mkdir()
    vault.mkdir()
    config = replace(
        Config.from_env(), state_dir=tmp_path / "state", archive_dir=archive,
        vault_dir=vault, require_nfs_mount=False,
    )
    item = make_job(config)
    fifo = archive / item.stored_filename
    os.mkfifo(fifo)
    worker = Worker(config, JobStore(config.state_dir / "jobs.sqlite3"), object(), InboxWriter(config))
    finished = threading.Event()

    def archive_job():
        try:
            worker._archive(item)
        except OSError:
            finished.set()

    thread = threading.Thread(target=archive_job, daemon=True)
    thread.start()
    try:
        assert finished.wait(0.5), "archive verification blocked opening a FIFO"
    finally:
        try:
            writer_fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            pass
        else:
            os.close(writer_fd)
        thread.join(0.5)
        fifo.unlink()
        directory_fd = os.open(archive, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


@pytest.mark.parametrize("replacement", ["fifo", "symlink"])
def test_archive_rejects_hostile_spool_replacement_promptly(tmp_path: Path, replacement: str):
    archive = tmp_path / "archive"
    vault = tmp_path / "vault"
    archive.mkdir()
    vault.mkdir()
    config = replace(
        Config.from_env(), state_dir=tmp_path / "state", archive_dir=archive,
        vault_dir=vault, require_nfs_mount=False,
    )
    item = make_job(config)
    source = Path(item.spool_path)
    source.unlink()
    outside = tmp_path / "outside.audio"
    outside.write_bytes(b"voice")
    if replacement == "fifo":
        os.mkfifo(source)
    else:
        source.symlink_to(outside)
    worker = Worker(config, JobStore(config.state_dir / "jobs.sqlite3"), object(), InboxWriter(config))
    finished = threading.Event()

    def archive_job():
        try:
            worker._archive(item)
        except OSError:
            finished.set()

    thread = threading.Thread(target=archive_job, daemon=True)
    thread.start()
    assert finished.wait(0.5), f"archive blocked opening a spool {replacement}"
    thread.join(0.5)
    assert source.is_fifo() if replacement == "fifo" else source.is_symlink()
    assert outside.read_bytes() == b"voice"
    assert not (archive / item.stored_filename).exists()


def test_archive_fails_closed_if_directory_is_swapped_during_write(tmp_path: Path, monkeypatch):
    archive = tmp_path / "archive"
    vault = tmp_path / "vault"
    archive.mkdir()
    vault.mkdir()
    config = replace(
        Config.from_env(), state_dir=tmp_path / "state", archive_dir=archive,
        vault_dir=vault, require_nfs_mount=False,
    )
    item = make_job(config)
    held = tmp_path / "held-archive"
    worker = Worker(config, JobStore(config.state_dir / "jobs.sqlite3"), object(), InboxWriter(config))
    real_available = worker_module.archive_available

    def swap_after_validation(*args):
        result = real_available(*args)
        archive.rename(held)
        archive.mkdir()
        return result

    monkeypatch.setattr(worker_module, "archive_available", swap_after_validation)

    with pytest.raises(OSError, match="archive directory changed"):
        worker._archive(item)

    assert not (archive / item.stored_filename).exists()


@pytest.mark.asyncio
async def test_pipeline_is_durable_in_order(services, tmp_path: Path):
    server, seen = services
    config = make_config(tmp_path, server)
    store = RecordingStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    effects = []

    class Syncer:
        def run(self, _message):
            effects.append("sync")

    async with ExternalClients(config) as clients:
        notify = clients.notify

        async def tracked_notify(*args, **kwargs):
            effects.append("notify")
            return await notify(*args, **kwargs)

        clients.notify = tracked_notify
        worker = Worker(config, store, clients, InboxWriter(config), Syncer())
        assert await worker.run_once() is True
    saved = store.get(item.request_id)
    assert saved.status == "completed"
    assert store.transitions == [
        "archived", "transcribed", "formatting", "writing", "writing", "writing", "completed"
    ]
    assert Path(saved.archive_path).read_bytes() == b"voice"
    assert Path(saved.transcript_path).read_text() == "raw transcript"
    # Kept beside what was heard, for the capture app.
    cleaned = Path(saved.transcript_path).with_suffix(".clean.txt").read_text()
    assert (config.vault_dir / saved.note_path).read_text().rstrip().endswith(cleaned)
    from voice_note_intake.api import _transcript

    assert _transcript(saved) == cleaned.strip()
    assert (config.vault_dir / saved.note_path).is_file()
    assert saved.note_sha256 == hashlib.sha256((config.vault_dir / saved.note_path).read_bytes()).hexdigest()
    assert "completed" in seen["notifies"][-1]["message"].lower()
    assert saved.notification_event_id == "event-1"
    assert effects == ["sync", "notify"]


@pytest.mark.asyncio
async def test_sync_failure_keeps_note_retryable_and_suppresses_success(services, tmp_path: Path):
    server, seen = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)

    class BrokenSync:
        def run(self, _message):
            raise OSError("push unavailable")

    async with ExternalClients(config) as clients:
        await Worker(config, store, clients, InboxWriter(config), BrokenSync()).run_once()

    saved = store.get(item.request_id)
    assert saved.status == "writing" and saved.retry_count == 1
    assert saved.error_stage == "lint_or_sync"
    assert saved.note_path and saved.note_sha256
    assert seen["notifies"] == []


@pytest.mark.asyncio
async def test_two_workers_claim_one_job_only_once(services, tmp_path: Path):
    server, seen = services
    config = make_config(tmp_path, server)
    first_store = JobStore(config.state_dir / "jobs.sqlite3")
    second_store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    first_store.create_or_get(item)
    async with ExternalClients(config) as first_clients, ExternalClients(config) as second_clients:
        results = await __import__("asyncio").gather(
            Worker(config, first_store, first_clients, InboxWriter(config)).run_once(),
            Worker(config, second_store, second_clients, InboxWriter(config)).run_once(),
        )

    assert sorted(results) == [False, True]
    assert seen["audio"] == b"voice"
    assert len(seen["notifies"]) == 1
    assert len(list((config.vault_dir / config.inbox).glob("*.md"))) == 1


@pytest.mark.asyncio
async def test_worker_lock_acquisition_is_not_abandoned_to_a_thread(services, tmp_path: Path, monkeypatch):
    server, _ = services
    config = make_config(tmp_path, server)
    worker = Worker(config, JobStore(config.state_dir / "jobs.sqlite3"), object(), InboxWriter(config))
    real_to_thread = asyncio.to_thread
    submitted_lock_acquisition = False
    abandoned_fds = []

    async def tracked_to_thread(function, *args, **kwargs):
        nonlocal submitted_lock_acquisition
        if function == worker._acquire_worker_lock:
            submitted_lock_acquisition = True
            abandoned_fds.append(function(*args, **kwargs))
            raise asyncio.CancelledError
        return await real_to_thread(function, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", tracked_to_thread)
    try:
        assert await worker.run_once() is False
    finally:
        for fd in abandoned_fds:
            if fd is not None:
                __import__("os").close(fd)
    assert submitted_lock_acquisition is False


@pytest.mark.asyncio
async def test_repeated_cancellation_keeps_worker_ownership_until_thread_exits(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    entered, release = threading.Event(), threading.Event()
    first = Worker(config, store, object(), InboxWriter(config))
    second = Worker(config, JobStore(store.path), object(), InboxWriter(config))

    def paused_archive(job):
        entered.set()
        release.wait(timeout=5)
        raise RuntimeError("stop after pause")

    first._archive = paused_archive
    task = asyncio.create_task(first.run_once())
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.01)
    second_fd = second._acquire_worker_lock()
    try:
        assert not task.done()
        assert store.get(item.request_id).claim_owner == first.owner
        assert second_fd is None
    finally:
        if second_fd is not None:
            __import__("os").close(second_fd)
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    second_fd = second._acquire_worker_lock()
    assert second_fd is not None
    __import__("os").close(second_fd)


@pytest.mark.asyncio
async def test_cancelled_http_effect_releases_worker_promptly(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    archive = config.archive_dir / item.stored_filename
    archive.write_bytes(Path(item.spool_path).read_bytes())
    store.transition(item.request_id, "archived", archive_path=str(archive))
    entered = asyncio.Event()

    class PausedClients:
        async def transcribe(self, *_args):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(Worker(config, store, PausedClients(), InboxWriter(config)).run_once())
    await entered.wait()
    store.release_claim = lambda *_args: (_ for _ in ()).throw(
        __import__("sqlite3").OperationalError("release failed")
    )
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 0.2)


@pytest.mark.asyncio
async def test_worker_lock_fences_long_effect_without_blocking_intake(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    first_store = JobStore(config.state_dir / "jobs.sqlite3")
    second_store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    first_store.create_or_get(item)
    archive = config.archive_dir / item.stored_filename
    archive.write_bytes(Path(item.spool_path).read_bytes())
    first_store.transition(item.request_id, "archived", archive_path=str(archive))
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedClients:
        async def transcribe(self, *_args):
            entered.set()
            await release.wait()
            return "raw transcript"

        async def format_note(self, _transcript):
            return __import__("voice_note_intake.note_action", fromlist=["NoteAction"]).NoteAction(
                "Title", "Body", (), "Summary"
            )

        async def notify(self, *_args):
            return "event"

    first = Worker(config, first_store, PausedClients(), InboxWriter(config))
    second = Worker(config, second_store, PausedClients(), InboxWriter(config))
    first.lease_seconds = 2
    task = asyncio.create_task(first.run_once())
    await entered.wait()
    await asyncio.sleep(1.1)

    try:
        assert await asyncio.wait_for(second.run_once(), 0.5) is False
        form = FormData()
        form.add_field("audio", b"new", filename="new.m4a", content_type="audio/mp4")
        async with TestClient(TestServer(create_api(config, second_store))) as client:
            response = await asyncio.wait_for(client.post("/v1/voice-notes", data=form), 0.5)
            assert response.status == 202
    finally:
        release.set()
        await task

    assert first_store.get(item.request_id).status == "completed"


@pytest.mark.asyncio
async def test_restart_resumes_archived_job(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    archive = config.archive_dir / item.stored_filename
    archive.write_bytes(Path(item.spool_path).read_bytes())
    store.transition(item.request_id, "archived", archive_path=str(archive))
    reopened = JobStore(config.state_dir / "jobs.sqlite3")
    async with ExternalClients(config) as clients:
        await Worker(config, reopened, clients, InboxWriter(config)).run_once()
    assert reopened.get(item.request_id).status == "completed"


@pytest.mark.asyncio
async def test_unavailable_archive_preserves_job_for_retry(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    config.archive_dir.rmdir()
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    async with ExternalClients(config) as clients:
        worker = Worker(config, store, clients, InboxWriter(config))
        assert await worker.run_once() is True
        saved = store.get(item.request_id)
        assert saved.status == "received" and saved.retry_count == 1
        assert Path(saved.spool_path).exists()
        config.archive_dir.mkdir()
        await worker.run_once()
    assert store.get(item.request_id).status == "completed"


@pytest.mark.asyncio
async def test_archive_stage_rejects_plain_directory_when_nfs_required(services, tmp_path: Path):
    server, _ = services
    config = replace(make_config(tmp_path, server), require_nfs_mount=True)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    async with ExternalClients(config) as clients:
        await Worker(config, store, clients, InboxWriter(config)).run_once()
    saved = store.get(item.request_id)
    assert saved.status == "received"
    assert saved.error_stage == "archive"
    assert "NFS" in saved.error_message


@pytest.mark.asyncio
async def test_retention_failure_does_not_undo_durable_completion(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)

    calls = []

    def broken_retention(cap, archive_dir):
        calls.append((cap, archive_dir))
        raise OSError("cleanup failed")

    store.enforce_archive_retention = broken_retention
    async with ExternalClients(config) as clients:
        await Worker(config, store, clients, InboxWriter(config)).run_once()
    assert store.get(item.request_id).status == "completed"
    assert calls == [(config.archive_max_bytes, config.archive_dir)]


@pytest.mark.asyncio
async def test_worker_run_enforces_retention_without_new_completion(services, tmp_path: Path):
    server, _ = services
    config = replace(make_config(tmp_path, server), archive_max_bytes=0)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    archive = config.archive_dir / item.stored_filename
    archive.write_bytes(b"voice")
    store.create_or_get(replace(item, archive_path=str(archive), status="completed"))
    store.transition(item.request_id, "completed")
    worker = Worker(config, store, object(), InboxWriter(config))

    async def stop_after_cleanup():
        worker.stop()
        return True

    worker.run_once = stop_after_cleanup
    await worker.run()

    assert not archive.exists()
    assert store.get(item.request_id).archive_delete_outcome == "deleted"


@pytest.mark.asyncio
async def test_worker_loop_survives_recoverable_database_error(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    worker = Worker(config, store, object(), InboxWriter(config))
    failed = asyncio.Event()
    recovery_calls = 0
    iterations = 0

    def recoverable(_max_retries):
        nonlocal recovery_calls
        recovery_calls += 1
        if recovery_calls == 1:
            failed.set()
            raise __import__("sqlite3").OperationalError("database busy")
        return []

    async def stop_on_later_iteration():
        nonlocal iterations
        iterations += 1
        worker.stop()
        return True

    store.recoverable = recoverable
    worker.run_once = stop_on_later_iteration
    task = asyncio.create_task(worker.run())
    await failed.wait()
    await asyncio.sleep(0)
    assert not task.done()
    worker.wake()
    await asyncio.wait_for(task, 0.5)
    assert recovery_calls == 2 and iterations == 1


@pytest.mark.asyncio
async def test_worker_loop_survives_claim_next_database_error(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    worker = Worker(config, store, object(), InboxWriter(config))
    first_iteration_done = asyncio.Event()
    later_iteration = threading.Event()
    calls = 0

    def claim_next(*_args):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise __import__("sqlite3").OperationalError("database busy")
        later_iteration.set()
        return None

    store.claim_next = claim_next
    real_run_once = worker.run_once

    async def observed_run_once():
        result = await real_run_once()
        if calls == 1:
            first_iteration_done.set()
        return result

    worker.run_once = observed_run_once
    task = asyncio.create_task(worker.run())
    await first_iteration_done.wait()
    assert not task.done()
    worker.wake()
    await asyncio.to_thread(later_iteration.wait, 5)
    assert not task.done() and calls == 2
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_failed_notification_recovers_after_lost_response_without_pipeline_rerun(tmp_path: Path):
    published = []

    async def history(_request):
        return web.Response(text="".join(__import__("json").dumps(item) + "\n" for item in published))

    async def publish(request):
        published.append({
            "event": "message", "id": "accepted-failure", "title": request.headers["Title"],
            "message": await request.text(), "tags": request.headers["Tags"].split(","),
        })
        return web.Response(text="lost response")

    app = web.Application()
    app.router.add_get("/ntfy/json", history)
    app.router.add_post("/ntfy", publish)
    async with TestServer(app) as server:
        config = make_config(tmp_path, server)
        store = JobStore(config.state_dir / "jobs.sqlite3")
        item = make_job(config)
        store.create_or_get(item)
        store.transition(
            item.request_id, "failed", retry_count=config.max_retries,
            notification_nonce="durable-failure-nonce",
        )

        async def forbidden_pipeline(_job):
            raise AssertionError("pipeline reran for terminal failure")

        async with ExternalClients(config) as clients:
            first = Worker(config, store, clients, InboxWriter(config))
            first._process = forbidden_pipeline
            assert await first.run_once() is False
        after_lost = store.get(item.request_id)
        assert after_lost.status == "failed" and after_lost.retry_count == config.max_retries
        assert after_lost.notification_event_id is None

        reopened = JobStore(store.path)
        async with ExternalClients(config) as clients:
            second = Worker(config, reopened, clients, InboxWriter(config))
            second._process = forbidden_pipeline
            assert await second.run_once() is True

    saved = reopened.get(item.request_id)
    assert saved.status == "failed" and saved.retry_count == config.max_retries
    assert saved.notification_event_id == "accepted-failure"
    assert len(published) == 1


@pytest.mark.asyncio
async def test_failed_notification_outage_stays_terminal_and_retryable(tmp_path: Path):
    config = make_config(tmp_path, type("Server", (), {"make_url": lambda _self, path: path})())
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    store.transition(item.request_id, "failed", retry_count=config.max_retries)

    class DeliveryOnlyClients:
        def __init__(self, event_id=None):
            self.event_id = event_id
            self.calls = 0

        async def notify(self, *_args):
            self.calls += 1
            if self.event_id is None:
                raise OSError("ntfy unavailable")
            return self.event_id

        async def transcribe(self, *_args):
            raise AssertionError("ASR reran")

        async def format_note(self, *_args):
            raise AssertionError("LLM reran")

    outage = DeliveryOnlyClients()
    worker = Worker(config, store, outage, type("Writer", (), {"write": lambda *_args: (_ for _ in ()).throw(AssertionError("writer reran"))})())
    worker._archive = lambda *_args: (_ for _ in ()).throw(AssertionError("archive reran"))
    assert await worker.run_once() is False

    pending = store.get(item.request_id)
    assert pending.status == "failed" and pending.retry_count == config.max_retries
    assert pending.notification_nonce is not None and pending.notification_event_id is None
    assert [job.request_id for job in store.recoverable(config.max_retries)] == [item.request_id]

    recovered = DeliveryOnlyClients("delivered-later")
    assert await Worker(config, JobStore(store.path), recovered, worker.writer).run_once() is True
    saved = store.get(item.request_id)
    assert saved.status == "failed" and saved.retry_count == config.max_retries
    assert saved.notification_event_id == "delivered-later"
    assert outage.calls == recovered.calls == 1


@pytest.mark.asyncio
async def test_processing_job_runs_before_older_failed_notification_retry(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    failed = make_job(config)
    store.create_or_get(failed)
    store.transition(failed.request_id, "failed", retry_count=config.max_retries)
    received = make_job(config)
    store.create_or_get(received)

    async with ExternalClients(config) as clients:
        real_notify = clients.notify
        calls = []

        async def outage(status, *args):
            calls.append(status)
            if status == "failed":
                raise OSError("ntfy unavailable")
            return await real_notify(status, *args)

        clients.notify = outage
        worker = Worker(config, store, clients, InboxWriter(config))
        assert await worker.run_once() is True
        assert store.get(received.request_id).status == "completed"
        assert calls == ["completed"]
        assert await worker.run_once() is False

    assert calls == ["completed", "failed"]
    assert store.get(failed.request_id).notification_event_id is None


@pytest.mark.asyncio
async def test_writing_recovery_does_not_duplicate_note(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    async with ExternalClients(config) as clients:
        worker = Worker(config, store, clients, InboxWriter(config))
        await worker.run_once()
        completed = store.get(item.request_id)
        store.transition(item.request_id, "writing", note_path=None)
        await worker.run_once()
    notes = list((config.vault_dir / config.inbox).glob("*.md"))
    assert len(notes) == 1
    assert store.get(item.request_id).note_path == completed.note_path


@pytest.mark.asyncio
async def test_writing_recovery_does_not_notify_or_complete_tampered_note(services, tmp_path: Path):
    server, seen = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    writer = InboxWriter(config)
    relative, digest = writer.write_verified(item, NoteAction("Title", "Body", (), "Summary"))
    store.create_or_get(replace(
        item, status="writing", note_path=relative.as_posix(),
        notification_summary="Summary", note_sha256=digest,
    ))
    with (config.vault_dir / relative).open("ab") as note:
        note.write(b"EXTERNAL TAMPER")

    async with ExternalClients(config) as clients:
        assert await Worker(config, store, clients, writer).run_once() is True

    saved = store.get(item.request_id)
    assert seen["notifies"] == []
    assert saved.status == "writing" and saved.retry_count == 1


@pytest.mark.asyncio
async def test_completion_tampered_during_notify_is_not_persisted_and_recovers_once(tmp_path: Path):
    config = make_config(tmp_path, type("Server", (), {"make_url": lambda _self, path: path})())
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    writer = InboxWriter(config)
    relative, digest = writer.write_verified(item, NoteAction("Title", "Body", (), "Summary"))
    note = config.vault_dir / relative
    original = note.read_bytes()
    store.create_or_get(replace(
        item, status="writing", note_path=relative.as_posix(),
        notification_summary="Summary", note_sha256=digest,
    ))

    class CachedNotifier:
        def __init__(self):
            self.events = {}
            self.publishes = 0

        async def notify(self, _status, _path, _request_id, _thread_id, nonce, _summary):
            if nonce not in self.events:
                self.publishes += 1
                self.events[nonce] = "accepted-completion"
                note.write_bytes(original + b"TAMPER DURING NOTIFY")
            return self.events[nonce]

    clients = CachedNotifier()
    worker = Worker(config, store, clients, writer)
    assert await worker.run_once() is True
    pending = store.get(item.request_id)
    assert pending.status == "writing" and pending.notification_event_id is None

    note.write_bytes(original)
    assert await worker.run_once() is True
    saved = store.get(item.request_id)
    assert saved.status == "completed" and saved.notification_event_id == "accepted-completion"
    assert clients.publishes == 1


@pytest.mark.asyncio
async def test_writing_restart_recovers_completion_without_pipeline_rerun(tmp_path: Path):
    published = []
    calls = {"asr": 0, "llm": 0}

    async def asr(_request):
        calls["asr"] += 1
        return web.json_response({"text": "raw transcript"})

    async def llm(_request):
        calls["llm"] += 1
        content = '{"title":"Voice idea","body":"Useful body","tags":[],"summary":"Useful summary"}'
        return web.json_response({"choices": [{"message": {"content": content}}]})

    async def history(_request):
        return web.Response(text="".join(__import__("json").dumps(item) + "\n" for item in published))

    async def publish(request):
        published.append({
            "event": "message", "id": "accepted-completion", "title": request.headers["Title"],
            "message": await request.text(), "tags": request.headers["Tags"].split(","),
        })
        return web.Response(text="lost response")

    app = web.Application()
    app.router.add_post("/asr", asr)
    app.router.add_post("/llm", llm)
    app.router.add_get("/ntfy/json", history)
    app.router.add_post("/ntfy", publish)
    async with TestServer(app) as server:
        config = make_config(tmp_path, server)
        store = JobStore(config.state_dir / "jobs.sqlite3")
        item = make_job(config)
        store.create_or_get(item)
        async with ExternalClients(config) as clients:
            assert await Worker(config, store, clients, InboxWriter(config)).run_once() is True
        pending = store.get(item.request_id)
        assert pending.status == "writing"
        assert pending.note_path and pending.notification_summary == "Useful summary" and pending.note_sha256

        reopened = JobStore(store.path)
        writer = InboxWriter(config)
        writer.write = lambda *_args: (_ for _ in ()).throw(AssertionError("writer reran"))
        async with ExternalClients(config) as clients:
            clients.transcribe = lambda *_args: (_ for _ in ()).throw(AssertionError("ASR reran"))

            async def changed_formatter(_transcript):
                raise AssertionError("formatter reran")

            clients.format_note = changed_formatter
            assert await Worker(config, reopened, clients, writer).run_once() is True

    saved = reopened.get(item.request_id)
    assert saved.status == "completed" and saved.notification_event_id == "accepted-completion"
    assert calls == {"asr": 1, "llm": 2}  # one cleanup request and one formatting request
    assert len(published) == 1


def test_retry_delay_is_bounded(services, tmp_path: Path):
    # Time itself is not exercised; this verifies the deterministic backoff policy.
    assert Worker.retry_delay(0) == 0
    assert Worker.retry_delay(1) == 2
    assert Worker.retry_delay(20) == 60


def test_worker_temp_failure_unlinks_before_directory_sync(services, tmp_path: Path, monkeypatch):
    server, _ = services
    config = make_config(tmp_path, server)
    worker = Worker(config, JobStore(config.state_dir / "jobs.sqlite3"), object(), InboxWriter(config))
    events = []
    real_unlink = Path.unlink
    real_sync = spool_module._fsync_directory

    def unlink(path, *args, **kwargs):
        result = real_unlink(path, *args, **kwargs)
        if path.name.startswith(".transcript-"):
            events.append("unlink")
        return result

    def sync(directory):
        events.append("sync-absent" if not list(directory.glob(".transcript-*")) else "sync-present")
        real_sync(directory)

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(spool_module, "_fsync_directory", sync)
    monkeypatch.setattr(__import__("os"), "replace", lambda *_args: (_ for _ in ()).throw(OSError("replace failed")))
    with pytest.raises(OSError, match="replace failed"):
        worker._save_transcript(str(uuid.uuid4()), "text")

    assert events == ["unlink", "sync-absent"]


@pytest.mark.asyncio
async def test_retries_are_bounded_and_stage_error_is_recorded(services, tmp_path: Path):
    server, seen = services
    config = make_config(tmp_path, server)
    config.archive_dir.rmdir()
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    async with ExternalClients(config) as clients:
        worker = Worker(config, store, clients, InboxWriter(config))
        await worker.run_once()
        await worker.run_once()
    saved = store.get(item.request_id)
    assert saved.status == "failed" and saved.retry_count == 2
    assert saved.error_stage == "archive" and saved.error_message
    assert "failed" in seen["notifies"][-1]["message"].lower()


@pytest.mark.asyncio
async def test_retry_limit_does_not_depend_on_a_second_failed_transition(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    config.archive_dir.rmdir()

    class CrashOnFailedTransitionStore(JobStore):
        def transition(self, request_id, status, **updates):
            if status == "failed":
                raise SystemExit("crash between retry and terminal transition")
            return super().transition(request_id, status, **updates)

    store = CrashOnFailedTransitionStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    async with ExternalClients(config) as clients:
        async def failed_notice(*_args):
            raise OSError("ntfy unavailable")

        clients.notify = failed_notice
        worker = Worker(config, store, clients, InboxWriter(config))
        await worker.run_once()
        await worker.run_once()

    assert store.get(item.request_id).status == "failed"


@pytest.mark.asyncio
async def test_persisted_ntfy_event_prevents_duplicate_completion_notice(services, tmp_path: Path):
    server, seen = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    async with ExternalClients(config) as clients:
        worker = Worker(config, store, clients, InboxWriter(config))
        await worker.run_once()
        completed = store.get(item.request_id)
        store.transition(item.request_id, "writing")
        await worker.run_once()
    assert store.get(item.request_id).status == "completed"
    assert store.get(item.request_id).notification_event_id == completed.notification_event_id
    assert len(seen["notifies"]) == 1


@pytest.mark.asyncio
async def test_missing_ntfy_evidence_leaves_completion_retryable(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    async with ExternalClients(config) as clients:
        async def no_evidence(*_args):
            return None

        clients.notify = no_evidence
        await Worker(config, store, clients, InboxWriter(config)).run_once()

    saved = store.get(item.request_id)
    assert saved.status == "writing" and saved.notification_event_id is None
    assert saved.retry_count == 1


@pytest.mark.asyncio
async def test_retry_reprocesses_a_failed_capture_and_notifies_again(services, tmp_path: Path):
    server, seen = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    asr_url, broken = config.asr_url, replace(config, asr_url=str(server.make_url("/down")))
    async with ExternalClients(broken) as clients:
        worker = Worker(broken, store, clients, InboxWriter(broken))
        await worker.run_once()
        await worker.run_once()
    failed = store.get(item.request_id)
    assert failed.status == "failed" and failed.error_stage == "transcribe"
    assert len(seen["notifies"]) == 1

    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await client.post(f"/v1/jobs/{item.request_id}/retry")
        assert response.status == 202
        payload = await response.json()
        assert payload["status"] == "archived" and payload["retry_count"] == 0
        assert payload["error_stage"] is None and payload["error_message"] is None
        # Only a failed capture can be retried, so a double tap changes nothing.
        assert (await client.post(f"/v1/jobs/{item.request_id}/retry")).status == 409
        assert (await client.post(f"/v1/jobs/{uuid.uuid4()}/retry")).status == 404
        assert (await client.post("/v1/jobs/not-a-uuid/retry")).status == 400
    async with ExternalClients(replace(config, asr_url=asr_url)) as clients:
        await Worker(config, store, clients, InboxWriter(config)).run_once()
    saved = store.get(item.request_id)
    assert saved.status == "completed"
    assert (config.vault_dir / saved.note_path).is_file()
    assert "completed" in seen["notifies"][-1]["message"].lower()
    assert len(seen["notifies"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "edited", "deleted"])
async def test_retry_after_a_failed_sync_keeps_the_note_as_it_is_now(
    services, tmp_path: Path, change: str
):
    server, seen = services
    config = make_config(tmp_path, server)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)

    class Syncer:
        broken = True

        def run(self, _message):
            if self.broken:
                raise RuntimeError("vault lint failed")

    syncer = Syncer()
    async with ExternalClients(config) as clients:
        worker = Worker(config, store, clients, InboxWriter(config), syncer)
        await worker.run_once()
        await worker.run_once()
        failed = store.get(item.request_id)
        assert failed.status == "failed" and failed.error_stage == "lint_or_sync"
        note = config.vault_dir / failed.note_path
        expected = note.read_text()
        if change == "edited":
            expected += "\nA later edit.\n"
            note.write_text(expected)
        elif change == "deleted":
            note.unlink()
        syncer.broken = False
        async with TestClient(TestServer(create_api(config, store))) as client:
            response = await client.post(f"/v1/jobs/{item.request_id}/retry")
            assert response.status == 202, await response.text()
        await worker.run_once()
    saved = store.get(item.request_id)
    assert saved.status == "completed", saved.error_message
    text = (config.vault_dir / saved.note_path).read_text()
    if change == "deleted":
        assert "Useful body" in text
    else:
        assert text == expected
    assert len(list((config.vault_dir / config.inbox).glob("*.md"))) == 1


@pytest.mark.asyncio
async def test_retry_during_the_failure_notice_is_not_undone(services, tmp_path: Path):
    server, _ = services
    config = make_config(tmp_path, server)
    config = replace(config, max_retries=1, asr_url=str(server.make_url("/down")))
    store = JobStore(config.state_dir / "jobs.sqlite3")
    item = make_job(config)
    store.create_or_get(item)
    async with ExternalClients(config) as clients:

        async def notice_while_owner_retries(*_args):
            async with TestClient(TestServer(create_api(config, store))) as client:
                assert (
                    await client.post(f"/v1/jobs/{item.request_id}/retry")
                ).status == 202
            return "late-event"

        clients.notify = notice_while_owner_retries
        await Worker(config, store, clients, InboxWriter(config)).run_once()
    saved = store.get(item.request_id)
    assert saved.status == "archived" and saved.notification_event_id is None
