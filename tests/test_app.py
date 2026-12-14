import asyncio
import hashlib
import os
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from voice_note_intake import mounts as mounts_module
from voice_note_intake.config import Config
from voice_note_intake.main import CLIENTS_KEY, STORE_KEY, WORKER_KEY, create_app
from voice_note_intake.store import Job


@pytest.fixture
def available_config(tmp_path: Path):
    archive, vault = tmp_path / "archive", tmp_path / "vault"
    archive.mkdir()
    vault.mkdir()
    return replace(
        Config.from_env(), state_dir=tmp_path / "state", archive_dir=archive,
        vault_dir=vault, bind_host="127.0.0.1", bind_port=0, require_nfs_mount=False,
    )


@pytest.mark.asyncio
async def test_health_is_not_ready_without_required_paths(available_config):
    available_config.archive_dir.rmdir()
    async with TestClient(TestServer(create_app(available_config))) as client:
        response = await client.get("/health")
        payload = await response.json()
        assert response.status == 503
        assert payload["ready"] is False
        assert payload["paths"]["state"]["usable"] is True
        assert payload["paths"]["archive"]["usable"] is False
        assert payload["paths"]["vault"]["usable"] is True


@pytest.mark.asyncio
async def test_lifecycle_initializes_and_closes_resources(available_config):
    app = create_app(available_config)
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/health")
        assert response.status == 200
        assert available_config.state_dir.is_dir()
        assert app[STORE_KEY].path == available_config.state_dir / "jobs.sqlite3"
        assert app[WORKER_KEY]._task is not None
        assert app[CLIENTS_KEY].session is not None
    assert app[WORKER_KEY]._task.done()
    assert app[CLIENTS_KEY].session.closed


def test_startup_rejects_symlinked_state_root(available_config, tmp_path):
    actual = tmp_path / "actual-state"
    actual.mkdir(mode=0o700)
    available_config.state_dir.symlink_to(actual, target_is_directory=True)

    with pytest.raises(OSError, match="state directory"):
        create_app(available_config)


def test_startup_does_not_create_state_through_symlinked_parent(available_config, tmp_path):
    actual = tmp_path / "actual-parent"
    actual.mkdir()
    linked = tmp_path / "linked-parent"
    linked.symlink_to(actual, target_is_directory=True)
    config = replace(available_config, state_dir=linked / "state")

    with pytest.raises(OSError, match="state directory"):
        create_app(config)

    assert not (actual / "state").exists()


@pytest.mark.parametrize("root", ["state", "spool"])
def test_startup_rejects_nonprivate_state_roots(available_config, root: str):
    available_config.state_dir.mkdir(mode=0o700)
    spool = available_config.state_dir / "spool"
    spool.mkdir(mode=0o700)
    os.chmod(available_config.state_dir if root == "state" else spool, 0o755)

    with pytest.raises(OSError, match="private"):
        create_app(available_config)


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["state", "spool"])
async def test_health_rejects_state_root_that_becomes_nonprivate(available_config, root: str):
    app = create_app(available_config)
    async with TestClient(TestServer(app)) as client:
        changed = available_config.state_dir if root == "state" else available_config.state_dir / "spool"
        os.chmod(changed, 0o755)
        response = await client.get("/health")
        payload = await response.json()

    assert response.status == 503
    assert payload["paths"][root]["usable"] is False


@pytest.mark.asyncio
async def test_startup_worker_sees_pending_jobs(available_config):
    app = create_app(available_config)
    # The task starts on app startup and remains available for upload wakeups.
    async with TestClient(TestServer(app)):
        await asyncio.sleep(0)
        assert not app[WORKER_KEY]._task.done()


@pytest.mark.asyncio
async def test_health_rejects_plain_archive_directory_when_nfs_required(available_config):
    config = replace(available_config, require_nfs_mount=True)
    async with TestClient(TestServer(create_app(config))) as client:
        response = await client.get("/health")
        payload = await response.json()
        assert response.status == 503
        assert payload["paths"]["archive"]["nfs_mount"] is False


@pytest.mark.parametrize("require_nfs", [False, True])
@pytest.mark.asyncio
async def test_health_rejects_symlinked_archive_root(
    available_config, monkeypatch, require_nfs: bool
):
    actual = available_config.archive_dir.with_name("actual-archive")
    available_config.archive_dir.rename(actual)
    available_config.archive_dir.symlink_to(actual, target_is_directory=True)
    monkeypatch.setattr(mounts_module, "is_nfs_mount", lambda _path: True)
    config = replace(available_config, require_nfs_mount=require_nfs)

    async with TestClient(TestServer(create_app(config))) as client:
        response = await client.get("/health")
        payload = await response.json()

    assert response.status == 503
    assert payload["paths"]["archive"]["usable"] is False


@pytest.mark.asyncio
async def test_health_rejects_dead_worker(available_config):
    app = create_app(available_config)
    async with TestClient(TestServer(app)) as client:
        app[WORKER_KEY]._task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await app[WORKER_KEY]._task
        response = await client.get("/health")
        assert response.status == 503
        assert (await response.json())["worker"]["alive"] is False


@pytest.mark.asyncio
async def test_health_rejects_corrupt_live_database(available_config):
    app = create_app(available_config)
    corrupt = type(app[STORE_KEY])(available_config.state_dir / "corrupt.sqlite3")
    corrupt.path.write_bytes(b"not a sqlite database")
    app[STORE_KEY] = corrupt
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/health")
        assert response.status == 503
        assert (await response.json())["database"]["operable"] is False


@pytest.mark.asyncio
async def test_health_rejects_database_replaced_by_symlink(available_config):
    app = create_app(available_config)
    database = app[STORE_KEY].path
    target = database.with_name("other.sqlite3")
    type(app[STORE_KEY])(target)
    database.unlink()
    database.symlink_to(target)

    async with TestClient(TestServer(app)) as client:
        response = await client.get("/health")
        payload = await response.json()

    assert response.status == 503
    assert payload["database"]["operable"] is False


@pytest.mark.asyncio
async def test_health_rejects_symlinked_vault_root_writer_cannot_use(available_config, tmp_path):
    actual = tmp_path / "actual-vault"
    actual.mkdir()
    linked = tmp_path / "linked-vault"
    linked.symlink_to(actual, target_is_directory=True)
    config = replace(available_config, vault_dir=linked)

    async with TestClient(TestServer(create_app(config))) as client:
        response = await client.get("/health")
        assert response.status == 503
        assert (await response.json())["paths"]["inbox"]["usable"] is False
    assert not (actual / "Voice Inbox").exists()


@pytest.mark.asyncio
async def test_health_rejects_symlinked_voice_inbox(available_config):
    other = available_config.vault_dir / "Other"
    other.mkdir()
    (available_config.vault_dir / "Voice Inbox").symlink_to(other, target_is_directory=True)

    async with TestClient(TestServer(create_app(available_config))) as client:
        response = await client.get("/health")
        payload = await response.json()

    assert response.status == 503
    assert payload["paths"]["inbox"]["usable"] is False


@pytest.mark.asyncio
async def test_cleanup_closes_clients_when_worker_task_raises(available_config):
    app = create_app(available_config)

    async def broken_run():
        raise RuntimeError("worker died")

    app[WORKER_KEY].run = broken_run
    with pytest.raises(RuntimeError, match="worker died"):
        async with TestClient(TestServer(app)):
            await asyncio.sleep(0)
    assert app[CLIENTS_KEY].session.closed


@pytest.mark.asyncio
async def test_cleanup_promptly_cancels_stalled_transcription(available_config):
    entered = asyncio.Event()
    disconnected = asyncio.Event()

    async def stalled_asr(_request):
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            disconnected.set()

    remote = web.Application()
    remote.router.add_post("/asr", stalled_asr)
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config, asr_url=str(remote_server.make_url("/asr")),
            http_timeout_seconds=30,
        )
        app = create_app(config)
        data = b"voice"
        archive = config.archive_dir / "stalled.audio"
        archive.write_bytes(data)
        item = Job(
            request_id=str(uuid.uuid4()), thread_id=str(uuid.uuid4()),
            sha256=hashlib.sha256(data).hexdigest(), original_filename="memo.m4a",
            stored_filename=archive.name, content_type="audio/mp4", byte_count=len(data),
            spool_path=str(config.state_dir / "spool" / archive.name),
            archive_path=str(archive), status="archived",
        )
        app[STORE_KEY].create_or_get(item)
        client = TestClient(TestServer(app))
        await client.start_server()
        await asyncio.wait_for(entered.wait(), 1)
        close_task = asyncio.create_task(client.close())
        try:
            await asyncio.wait_for(asyncio.shield(close_task), 0.5)
        except TimeoutError:
            app[WORKER_KEY]._task.cancel()
            await close_task
            pytest.fail("application cleanup waited for the production HTTP timeout")

        assert app[WORKER_KEY]._task.cancelled()
        assert app[CLIENTS_KEY].session.closed
    assert disconnected.is_set()
