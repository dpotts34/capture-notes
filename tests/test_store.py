import asyncio
import gc
import hashlib
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from voice_note_intake.store import Job, JobStore, LeaseLost, SpoolIntegrityError


def make_job(request_id: str | None = None) -> Job:
    return Job(
        request_id=request_id or str(uuid.uuid4()),
        thread_id=str(uuid.uuid4()),
        sha256="a" * 64,
        original_filename="memo.m4a",
        stored_filename="audio.m4a",
        content_type="audio/mp4",
        byte_count=12,
        spool_path="spool/audio.m4a",
    )


def test_insert_is_transactionally_idempotent(tmp_path: Path):
    store = JobStore(tmp_path / "jobs.sqlite3")
    job = make_job()
    first, created = store.create_or_get(job)
    second, created_again = store.create_or_get(make_job(job.request_id))
    assert created is True
    assert created_again is False
    assert second == first
    assert len(store.list_jobs()) == 1


def test_status_fields_and_recovery_persist(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    job = make_job()
    store.create_or_get(job)
    store.transition(job.request_id, "archived", archive_path="archive/a.m4a")
    store.record_failure(job.request_id, "transcribe", "offline")
    reopened = JobStore(path)
    saved = reopened.get(job.request_id)
    assert saved.status == "archived"
    assert saved.archive_path == "archive/a.m4a"
    assert saved.retry_count == 1
    assert saved.error_stage == "transcribe"
    assert saved.error_message == "offline"
    assert [j.request_id for j in reopened.recoverable()] == [job.request_id]


def test_existing_database_migrates_note_recovery_metadata(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TABLE jobs (
                request_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, sha256 TEXT NOT NULL,
                original_filename TEXT NOT NULL, stored_filename TEXT NOT NULL,
                content_type TEXT NOT NULL, byte_count INTEGER NOT NULL,
                spool_path TEXT NOT NULL, archive_path TEXT, transcript_path TEXT,
                note_path TEXT, status TEXT NOT NULL, error_stage TEXT,
                error_message TEXT, retry_count INTEGER NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )
        """)

    JobStore(path)

    with closing(sqlite3.connect(path)) as db, db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
        assert {"notification_summary", "note_sha256"} <= columns
    del db
    gc.collect()


def test_store_rejects_database_symlink_without_altering_target(tmp_path: Path):
    target = tmp_path / "real.sqlite3"
    JobStore(target)
    original = target.read_bytes()
    linked = tmp_path / "linked.sqlite3"
    linked.symlink_to(target)

    with pytest.raises(OSError, match="database.*regular file"):
        JobStore(linked)

    assert target.read_bytes() == original


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_store_rejects_nonregular_database_without_blocking(tmp_path: Path, kind: str):
    path = tmp_path / "jobs.sqlite3"
    os.mkfifo(path) if kind == "fifo" else path.mkdir()
    finished = __import__("threading").Event()
    errors = []

    def open_store():
        try:
            JobStore(path)
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()

    thread = __import__("threading").Thread(target=open_store, daemon=True)
    thread.start()
    try:
        assert finished.wait(0.5), f"database validation blocked opening a {kind}"
    finally:
        if kind == "fifo" and not finished.is_set():
            try:
                writer_fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                pass
            else:
                os.close(writer_fd)
        thread.join(0.5)

    assert len(errors) == 1 and isinstance(errors[0], OSError)
    assert path.is_fifo() if kind == "fifo" else path.is_dir()


def test_store_creates_missing_regular_database_and_all_migrations(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"

    JobStore(path)

    assert path.is_file() and not path.is_symlink()
    with closing(sqlite3.connect(path)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
    assert {field.name for field in __import__("dataclasses").fields(Job)} == columns


def test_store_does_not_recreate_database_missing_after_initialization(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    path.unlink()

    with pytest.raises(OSError, match="database.*missing"):
        store.get(str(uuid.uuid4()))

    assert not path.exists()


def test_store_rejects_database_substituted_only_during_sqlite_connect(tmp_path: Path, monkeypatch):
    path = tmp_path / "jobs.sqlite3"
    replacement = tmp_path / "replacement.sqlite3"
    store = JobStore(path)
    replacement_store = JobStore(replacement)
    replacement_only = make_job()
    replacement_store.create_or_get(replacement_only)
    saved = tmp_path / "saved.sqlite3"
    real_connect = sqlite3.connect

    def connect_while_substituted(*args, **kwargs):
        path.rename(saved)
        replacement.rename(path)
        try:
            return real_connect(*args, **kwargs)
        finally:
            path.rename(replacement)
            saved.rename(path)

    monkeypatch.setattr(sqlite3, "connect", connect_while_substituted)

    with pytest.raises(OSError, match="database path changed during connection"):
        store.get(replacement_only.request_id)


def test_notification_nonce_is_created_once_under_claim_and_survives_reopen(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    job = make_job()
    store.create_or_get(job)
    store.claim_next("worker", 60)

    nonce = store.ensure_notification_nonce(job.request_id, "worker")
    reopened = JobStore(path)

    assert len(nonce) == 64
    assert reopened.get(job.request_id).notification_nonce == nonce
    assert reopened.ensure_notification_nonce(job.request_id, "worker") == nonce


def test_notification_nonce_checks_lease_after_waiting_for_write_lock(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    job = make_job()
    store.create_or_get(job)
    store.claim_next("worker", 0.1)
    attempted = __import__("threading").Event()
    result = []
    real_connect = store._connect

    def traced_connect():
        db = real_connect()
        db.set_trace_callback(lambda sql: attempted.set() if sql == "BEGIN IMMEDIATE" else None)
        return db

    store._connect = traced_connect
    with __import__("contextlib").closing(sqlite3.connect(path, timeout=10)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")

        def ensure():
            try:
                store.ensure_notification_nonce(job.request_id, "worker")
            except BaseException as error:
                result.append(error)

        thread = __import__("threading").Thread(target=ensure)
        thread.start()
        assert attempted.wait(1)
        __import__("time").sleep(0.15)
        blocker.commit()
    thread.join(1)

    assert not thread.is_alive()
    assert len(result) == 1 and isinstance(result[0], LeaseLost)
    assert JobStore(path).get(job.request_id).notification_nonce is None


def test_claim_lease_starts_after_waiting_for_write_lock(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    job = make_job()
    store.create_or_get(job)
    attempted = __import__("threading").Event()
    result = []
    real_connect = store._connect

    def traced_connect():
        db = real_connect()
        db.set_trace_callback(lambda sql: attempted.set() if sql == "BEGIN IMMEDIATE" else None)
        return db

    store._connect = traced_connect
    with __import__("contextlib").closing(sqlite3.connect(path, timeout=10)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        thread = __import__("threading").Thread(
            target=lambda: result.append(store.claim_next("worker", 0.1))
        )
        thread.start()
        assert attempted.wait(1)
        __import__("time").sleep(0.15)
        blocker.commit()
    thread.join(1)

    assert not thread.is_alive() and len(result) == 1
    assert datetime.fromisoformat(result[0].claim_expires_at) > datetime.now(UTC)


def test_renew_claim_does_not_resurrect_expired_lease(tmp_path: Path):
    store = JobStore(tmp_path / "jobs.sqlite3")
    job = make_job()
    store.create_or_get(job)
    store.claim_next("worker", 0.01)
    __import__("time").sleep(0.02)

    assert store.renew_claim(job.request_id, "worker", 60) is False


def test_renew_claim_rejects_lease_that_expires_while_waiting_for_write_lock(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    job = make_job()
    store.create_or_get(job)
    store.claim_next("worker", 0.1)
    attempted = __import__("threading").Event()
    result = []
    real_connect = store._connect

    def traced_connect():
        db = real_connect()
        db.set_trace_callback(lambda sql: attempted.set() if sql.startswith("BEGIN") else None)
        return db

    store._connect = traced_connect
    with __import__("contextlib").closing(sqlite3.connect(path, timeout=10)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        thread = __import__("threading").Thread(
            target=lambda: result.append(store.renew_claim(job.request_id, "worker", 60))
        )
        thread.start()
        assert attempted.wait(1)
        __import__("time").sleep(0.15)
        blocker.commit()
    thread.join(1)

    assert not thread.is_alive() and result == [False]
    assert datetime.fromisoformat(JobStore(path).get(job.request_id).claim_expires_at) <= datetime.now(UTC)


@pytest.mark.parametrize("operation", ["transition", "record_failure"])
def test_claimed_update_checks_lease_after_waiting_for_write_lock(tmp_path: Path, operation: str):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    job = make_job()
    store.create_or_get(job)
    store.claim_next("worker", 0.1)
    attempted = __import__("threading").Event()
    result = []
    real_connect = store._connect

    def traced_connect():
        db = real_connect()
        db.set_trace_callback(lambda sql: attempted.set() if sql.startswith("BEGIN") else None)
        return db

    store._connect = traced_connect
    with __import__("contextlib").closing(sqlite3.connect(path, timeout=10)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")

        def update():
            try:
                if operation == "transition":
                    store.transition(job.request_id, "archived", owner="worker")
                else:
                    store.record_failure(job.request_id, "archive", "error", owner="worker")
            except BaseException as error:
                result.append(error)

        thread = __import__("threading").Thread(target=update)
        thread.start()
        assert attempted.wait(1)
        __import__("time").sleep(0.15)
        blocker.commit()
    thread.join(1)

    assert not thread.is_alive()
    assert len(result) == 1 and isinstance(result[0], LeaseLost)
    saved = JobStore(path).get(job.request_id)
    assert saved.status == "received" and saved.retry_count == 0


def test_failure_attempt_is_retryable_below_limit_and_terminal_at_limit(tmp_path: Path):
    store = JobStore(tmp_path / "jobs.sqlite3")
    item = make_job()
    store.create_or_get(item)

    first = store.record_failure(item.request_id, "archive", "offline", max_retries=2)
    second = store.record_failure(item.request_id, "archive", "still offline", max_retries=2)

    assert first.status == "received" and first.retry_count == 1
    assert first.claim_owner is None and first.claim_expires_at is None
    assert second.status == "failed" and second.retry_count == 2
    assert second.error_message == "still offline"
    assert second.claim_owner is None and second.claim_expires_at is None


def test_recovery_terminalizes_legacy_nonterminal_job_and_queues_notification(tmp_path: Path):
    store = JobStore(tmp_path / "jobs.sqlite3")
    item = make_job()
    store.create_or_get(item)
    store.transition(item.request_id, "received", retry_count=2, claim_owner="dead", claim_expires_at="9999-01-01")

    assert [job.request_id for job in store.recoverable(2)] == [item.request_id]
    saved = store.get(item.request_id)
    assert saved.status == "failed"
    assert saved.claim_owner is None and saved.claim_expires_at is None


def test_install_rollback_durably_removes_linked_spool(tmp_path: Path, monkeypatch):
    store = JobStore(tmp_path / "jobs.sqlite3")
    final = tmp_path / "spool" / "final.audio"
    final.parent.mkdir(mode=0o700)
    incoming = final.parent / "incoming.audio"
    incoming.write_bytes(b"voice")
    invalid = __import__("dataclasses").replace(make_job(), content_type=None)
    events = []
    real_unlink, real_fsync = os.unlink, os.fsync

    def unlink(path, *args, **kwargs):
        result = real_unlink(path, *args, **kwargs)
        if path == final.name:
            events.append("unlink")
        return result

    def fsync(fd):
        if final.parent.exists():
            events.append("sync-present" if final.exists() else "sync-absent")
        return real_fsync(fd)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "fsync", fsync)

    with __import__("pytest").raises(__import__("sqlite3").IntegrityError):
        store.install_spool_and_create(invalid, incoming, final)

    assert not final.exists()
    assert events == ["sync-present", "unlink", "sync-absent"]


def test_install_rejects_symlinked_spool_root_without_deleting_target(tmp_path: Path):
    state = tmp_path / "state"
    spool = state / "spool"
    spool.mkdir(parents=True, mode=0o700)
    incoming = spool / ".incoming.audio"
    incoming.write_bytes(b"voice")
    moved = state / "moved-spool"
    spool.rename(moved)
    hostile = tmp_path / "hostile"
    hostile.mkdir(mode=0o700)
    target = hostile / "final.audio"
    target.write_bytes(b"preserve")
    spool.symlink_to(hostile, target_is_directory=True)
    item = __import__("dataclasses").replace(
        make_job(), byte_count=5, sha256=hashlib.sha256(b"voice").hexdigest(),
        stored_filename=target.name, spool_path=str(spool / target.name),
    )
    store = JobStore(state / "jobs.sqlite3")

    with pytest.raises(OSError, match="spool directory"):
        store.install_spool_and_create(item, spool / incoming.name, spool / target.name)

    assert target.read_bytes() == b"preserve"


def test_spool_verification_rejects_fifo_without_waiting_for_writer(tmp_path: Path):
    fifo = tmp_path / "authoritative.audio"
    os.mkfifo(fifo)
    item = __import__("dataclasses").replace(make_job(), spool_path=str(fifo))
    finished = __import__("threading").Event()

    def verify():
        try:
            JobStore._verify_spool(item)
        except SpoolIntegrityError:
            finished.set()

    thread = __import__("threading").Thread(target=verify, daemon=True)
    thread.start()
    try:
        assert finished.wait(0.5), "spool verification blocked opening a FIFO"
    finally:
        try:
            writer_fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            pass
        else:
            os.close(writer_fd)
        thread.join(0.5)
        fifo.unlink()
        directory_fd = os.open(tmp_path, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def test_terminal_jobs_are_not_recovered(tmp_path: Path):
    store = JobStore(tmp_path / "jobs.sqlite3")
    completed = make_job()
    failed = make_job()
    store.create_or_get(completed)
    store.create_or_get(failed)
    store.transition(completed.request_id, "completed")
    store.transition(failed.request_id, "failed", notification_event_id="delivered")
    assert store.recoverable() == []


def test_failed_job_missing_notification_is_claimable_after_restart(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    item = make_job()
    store.create_or_get(item)
    store.transition(item.request_id, "failed", retry_count=3)

    reopened = JobStore(path)
    assert [job.request_id for job in reopened.recoverable(3)] == [item.request_id]
    claimed = reopened.claim_next("delivery-worker", 60, 3)

    assert claimed.status == "failed" and claimed.retry_count == 3
    assert claimed.notification_nonce is not None
    assert claimed.claim_owner == "delivery-worker"


def test_claim_is_exclusive_and_stale_claim_is_recovered(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    first, second = JobStore(path), JobStore(path)
    item = make_job()
    first.create_or_get(item)
    now = datetime.now(UTC)

    assert first.claim_next("worker-a", 60, now=now).request_id == item.request_id
    assert second.claim_next("worker-b", 60, now=now) is None
    recovered = second.claim_next("worker-b", 60, now=now + timedelta(seconds=61))

    assert recovered.request_id == item.request_id
    assert recovered.claim_owner == "worker-b"


def test_stale_owner_cannot_transition_reclaimed_job(tmp_path: Path):
    store = JobStore(tmp_path / "jobs.sqlite3")
    item = make_job()
    store.create_or_get(item)
    now = datetime.now(UTC)
    store.claim_next("worker-a", 1, now=now)
    store.claim_next("worker-b", 60, now=now + timedelta(seconds=2))

    with __import__("pytest").raises(RuntimeError, match="lease"):
        store.transition(item.request_id, "archived", owner="worker-a", archive_path="stale")

    saved = store.get(item.request_id)
    assert saved.status == "received" and saved.claim_owner == "worker-b"


@pytest.mark.parametrize(
    "exit_outcome", [sqlite3.OperationalError("renew failed"), False], ids=["sqlite-error", "lease-lost"]
)
def test_claimed_effect_cancellation_is_not_masked_by_exit_renewal(tmp_path: Path, monkeypatch, exit_outcome):
    store = JobStore(tmp_path / "jobs.sqlite3")
    item = make_job()
    store.create_or_get(item)
    store.claim_next("worker", 60)
    outcomes = iter((True, exit_outcome))

    def renew_claim(*_args):
        outcome = next(outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(store, "renew_claim", renew_claim)
    with pytest.raises(asyncio.CancelledError):
        with store.claimed_effect(item.request_id, "worker", 60):
            raise asyncio.CancelledError


def test_retention_deletes_oldest_completed_only_and_records_outcome(tmp_path: Path):
    store = JobStore(tmp_path / "jobs.sqlite3")

    def archived(status: str, data: bytes, name: str) -> Job:
        item = make_job()
        archive = tmp_path / name
        archive.write_bytes(data)
        spool = tmp_path / f"{name}.spool"
        transcript = tmp_path / f"{name}.txt"
        note = tmp_path / f"{name}.md"
        for artifact in (spool, transcript, note):
            artifact.write_text("keep")
        item = __import__("dataclasses").replace(
            item, byte_count=len(data), sha256=hashlib.sha256(data).hexdigest(),
            stored_filename=archive.name, archive_path=str(archive), spool_path=str(spool),
            transcript_path=str(transcript), note_path=str(note), status=status,
        )
        store.create_or_get(item)
        store.transition(item.request_id, status)
        return store.get(item.request_id)

    oldest = archived("completed", b"1111", "old")
    newest = archived("completed", b"2222", "new")
    failed = archived("failed", b"x" * 10, "failed")
    active = archived("archived", b"y" * 10, "active")

    events = store.enforce_archive_retention(5, tmp_path)

    assert events == [(oldest.request_id, "deleted")]
    assert not Path(oldest.archive_path).exists()
    assert Path(newest.archive_path).exists()
    assert Path(failed.archive_path).exists() and Path(active.archive_path).exists()
    recorded = store.get(oldest.request_id)
    assert recorded.archive_deleted_at and recorded.archive_delete_outcome == "deleted"
    for item in (oldest, newest, failed, active):
        assert Path(item.spool_path).exists()
        assert Path(item.transcript_path).exists()
        assert Path(item.note_path).exists()


def test_retention_records_missing_completed_and_respects_exact_cap(tmp_path: Path):
    store = JobStore(tmp_path / "jobs.sqlite3")
    missing = __import__("dataclasses").replace(
        make_job(), byte_count=3, stored_filename="missing.audio",
        archive_path=str(tmp_path / "missing.audio"), status="completed"
    )
    boundary_path = tmp_path / "boundary.audio"
    boundary_path.write_bytes(b"1234")
    boundary = __import__("dataclasses").replace(
        make_job(), byte_count=4, sha256=hashlib.sha256(b"1234").hexdigest(),
        stored_filename=boundary_path.name, archive_path=str(boundary_path), status="completed"
    )
    store.create_or_get(missing)
    store.transition(missing.request_id, "completed")
    store.create_or_get(boundary)
    store.transition(boundary.request_id, "completed")

    assert store.enforce_archive_retention(4, tmp_path) == [(missing.request_id, "missing")]
    assert boundary_path.exists()
    assert store.get(missing.request_id).archive_delete_outcome == "missing"


def test_retention_recovers_delete_intent_after_crash(tmp_path: Path, monkeypatch):
    store = JobStore(tmp_path / "jobs.sqlite3")
    archive = tmp_path / "original.audio"
    archive.write_bytes(b"1234")
    item = __import__("dataclasses").replace(
        make_job(), byte_count=4, sha256=hashlib.sha256(b"1234").hexdigest(),
        stored_filename=archive.name, archive_path=str(archive), status="completed"
    )
    store.create_or_get(item)
    store.transition(item.request_id, "completed")
    real_unlink = os.unlink

    def crash_after_unlink(path, *args, **kwargs):
        real_unlink(path, *args, **kwargs)
        if path == archive.name:
            raise SystemExit("crash")

    monkeypatch.setattr(os, "unlink", crash_after_unlink)
    with __import__("pytest").raises(SystemExit, match="crash"):
        store.enforce_archive_retention(0, tmp_path)
    pending = store.get(item.request_id)
    assert pending.archive_delete_outcome == "deleting" and pending.archive_deleted_at is None

    monkeypatch.setattr(os, "unlink", real_unlink)
    assert JobStore(store.path).enforce_archive_retention(0, tmp_path) == [(item.request_id, "deleted")]
    assert store.get(item.request_id).archive_delete_outcome == "deleted"


@pytest.mark.parametrize("replacement", ["fifo", "symlink", "wrong-content"])
def test_retention_preserves_hostile_pending_delete_object(tmp_path: Path, replacement: str):
    store = JobStore(tmp_path / "jobs.sqlite3")
    expected = b"expected"
    archive = tmp_path / "audio.m4a"
    item = __import__("dataclasses").replace(
        make_job(), byte_count=len(expected), sha256=hashlib.sha256(expected).hexdigest(),
        archive_path=str(archive), status="completed",
    )
    store.create_or_get(item)
    store.transition(item.request_id, "completed")
    with __import__("contextlib").closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "UPDATE jobs SET archive_delete_outcome = 'deleting' WHERE request_id = ?",
            (item.request_id,),
        )
    outside = tmp_path / "outside.audio"
    outside.write_bytes(expected)
    if replacement == "fifo":
        os.mkfifo(archive)
    elif replacement == "symlink":
        archive.symlink_to(outside)
    else:
        archive.write_bytes(b"wrong!!!")

    assert store.enforce_archive_retention(0, tmp_path) == [(item.request_id, "conflict")]

    saved = store.get(item.request_id)
    assert archive.exists() or archive.is_symlink()
    assert saved.archive_delete_outcome == "deleting" and saved.archive_deleted_at is None
    assert saved.error_stage == "retention" and "conflict" in saved.error_message
    assert outside.read_bytes() == expected


def test_retention_rejects_archive_under_symlinked_parent(tmp_path: Path):
    actual_parent = tmp_path / "actual-parent"
    archive_dir = actual_parent / "archive"
    archive_dir.mkdir(parents=True)
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(actual_parent, target_is_directory=True)
    configured_archive = linked_parent / "archive"
    data = b"expected"
    archive = configured_archive / "audio.m4a"
    archive.write_bytes(data)
    item = __import__("dataclasses").replace(
        make_job(), byte_count=len(data), sha256=hashlib.sha256(data).hexdigest(),
        archive_path=str(archive), status="completed",
    )
    store = JobStore(tmp_path / "jobs.sqlite3")
    store.create_or_get(item)
    store.transition(item.request_id, "completed")

    assert store.enforce_archive_retention(0, configured_archive) == [(item.request_id, "conflict")]
    assert archive.read_bytes() == data
    assert store.get(item.request_id).archive_delete_outcome == "deleting"


def test_retention_syncs_unlink_before_outcome_and_recovery_converges(tmp_path: Path):
    store = JobStore(tmp_path / "jobs.sqlite3")
    archive = tmp_path / "original.audio"
    archive.write_bytes(b"1234")
    item = __import__("dataclasses").replace(
        make_job(), byte_count=4, sha256=hashlib.sha256(b"1234").hexdigest(),
        stored_filename=archive.name, archive_path=str(archive), status="completed"
    )
    store.create_or_get(item)
    store.transition(item.request_id, "completed")
    real_fsync = os.fsync
    failed = False

    def fail_first_sync(fd):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("directory fsync failed")
        return real_fsync(fd)

    with __import__("pytest").MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(os, "fsync", fail_first_sync)
        assert store.enforce_archive_retention(0, tmp_path) == [(item.request_id, "conflict")]
    pending = store.get(item.request_id)
    assert not archive.exists()
    assert pending.archive_delete_outcome == "deleting" and pending.archive_deleted_at is None

    recovered = JobStore(store.path)
    assert recovered.enforce_archive_retention(100, tmp_path) == [(item.request_id, "deleted")]
    recovered_item = recovered.get(item.request_id)
    assert recovered_item.archive_delete_outcome == "deleted"
    assert recovered_item.archive_deleted_at is not None
