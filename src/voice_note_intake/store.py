from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import sqlite3
import stat
import uuid
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from .spool import open_private_directory

RUNNER_KINDS = frozenset({"research_note", "learning_material", "project_update"})

TERMINAL_STATUSES = {"completed", "failed"}


class LeaseLost(RuntimeError):
    pass


class SpoolIntegrityError(RuntimeError):
    pass


class CaptureBusy(RuntimeError):
    pass


# A proposer still marked as running after this long was cut off by a restart.
PROPOSER_ABANDONED = timedelta(hours=1)


class _Connection(sqlite3.Connection):
    _validated_fd = -1

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self._validated_fd >= 0:
                os.close(self._validated_fd)
                self._validated_fd = -1


@dataclass(frozen=True, slots=True)
class Job:
    request_id: str
    thread_id: str
    sha256: str
    original_filename: str
    stored_filename: str
    content_type: str
    byte_count: int
    spool_path: str
    form: str = "voice"
    text: str | None = None
    forwarded_text: str | None = None
    comment: str | None = None
    source_url: str | None = None
    source_title: str | None = None
    comment_audio: bool = False
    archive_path: str | None = None
    transcript_path: str | None = None
    note_path: str | None = None
    note_sha256: str | None = None
    status: str = "received"
    error_stage: str | None = None
    error_message: str | None = None
    retry_count: int = 0
    created_at: str = ""
    updated_at: str = ""
    claim_owner: str | None = None
    claim_expires_at: str | None = None
    notification_nonce: str | None = None
    notification_event_id: str | None = None
    notification_summary: str | None = None
    completed_at: str | None = None
    archive_deleted_at: str | None = None
    archive_delete_outcome: str | None = None


class JobStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._initialize()

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        flags = os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            expected = os.lstat(self.path)
        except FileNotFoundError:
            if not create:
                raise OSError("database path is missing")
            try:
                fd = os.open(self.path, flags | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                expected = os.lstat(self.path)
                if not stat.S_ISREG(expected.st_mode):
                    raise OSError("database path is not a regular file")
                fd = os.open(self.path, flags)
            else:
                expected = os.fstat(fd)
        else:
            if not stat.S_ISREG(expected.st_mode):
                raise OSError("database path is not a regular file")
            fd = os.open(self.path, flags)
        connection = None
        try:
            opened = os.fstat(fd)
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_uid != os.geteuid()
                or (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino)
            ):
                raise OSError("database path is not an owned regular file")
            expected_path = self.path.resolve(strict=True)
            connection = sqlite3.connect(
                f"file:/proc/self/fd/{fd}?mode=rw",
                timeout=10,
                uri=True,
                factory=_Connection,
            )
            connection._validated_fd = fd
            fd = -1
            current = os.lstat(self.path)
            if not stat.S_ISREG(current.st_mode) or (
                current.st_dev,
                current.st_ino,
            ) != (opened.st_dev, opened.st_ino):
                raise OSError("database path changed during connection")
            database_path = connection.execute("PRAGMA database_list").fetchone()[2]
            if Path(database_path).resolve(strict=False) != expected_path:
                raise OSError("database path changed during connection")
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            return connection
        except BaseException:
            if connection is not None:
                connection.close()
            raise
        finally:
            if fd >= 0:
                os.close(fd)

    def _initialize(self) -> None:
        with closing(self._connect(create=True)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    request_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL, sha256 TEXT NOT NULL,
                    original_filename TEXT NOT NULL, stored_filename TEXT NOT NULL,
                    content_type TEXT NOT NULL, byte_count INTEGER NOT NULL,
                    spool_path TEXT NOT NULL, archive_path TEXT, transcript_path TEXT,
                    note_path TEXT, status TEXT NOT NULL, error_stage TEXT,
                    error_message TEXT, retry_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                )
            """)
            existing = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            migrations = {
                "claim_owner": "TEXT",
                "claim_expires_at": "TEXT",
                "notification_nonce": "TEXT",
                "notification_event_id": "TEXT",
                "notification_summary": "TEXT",
                "note_sha256": "TEXT",
                "completed_at": "TEXT",
                "archive_deleted_at": "TEXT",
                "archive_delete_outcome": "TEXT",
                "form": "TEXT NOT NULL DEFAULT 'voice'",
                "text": "TEXT",
                "forwarded_text": "TEXT",
                "comment": "TEXT",
                "source_url": "TEXT",
                "source_title": "TEXT",
                "comment_audio": "INTEGER NOT NULL DEFAULT 0",
            }
            for column, kind in migrations.items():
                if column not in existing:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column} {kind}")
            db.execute("""
                CREATE TABLE IF NOT EXISTS proposer_runs (
                    request_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    error TEXT,
                    notification_event_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS proposals (
                    proposal_id TEXT PRIMARY KEY,
                    request_id TEXT,
                    note_path TEXT,
                    kind TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    content TEXT NOT NULL,
                    proposed_at TEXT,
                    status TEXT NOT NULL,
                    runner TEXT,
                    proposer_session_ref TEXT,
                    runner_session_ref TEXT,
                    notification_event_id TEXT,
                    reminder_event_id TEXT,
                    notification_claimed_until TEXT,
                    reminder_claimed_until TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    approved_at TEXT,
                    completed_at TEXT,
                    revises_proposal_id TEXT,
                    expired_at TEXT
                )
            """)
            proposal_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(proposals)")
            }
            for column in (
                "note_path",
                "revises_proposal_id",
                "expired_at",
            ):
                if column not in proposal_columns:
                    db.execute(f"ALTER TABLE proposals ADD COLUMN {column} TEXT")
            # Older databases declare proposals.request_id NOT NULL; rebuild the
            # table once so it is nullable. Kept so existing databases migrate in place.
            proposal_info = db.execute("PRAGMA table_info(proposals)").fetchall()
            request_id_column = next(
                column for column in proposal_info if column["name"] == "request_id"
            )
            if request_id_column["notnull"]:

                def quoted(name: str) -> str:
                    return '"' + name.replace('"', '""') + '"'

                definitions = []
                column_names = []
                for column in proposal_info:
                    name = column["name"]
                    column_names.append(name)
                    definition = f"{quoted(name)} {column['type'] or ''}".rstrip()
                    if column["pk"]:
                        definition += " PRIMARY KEY"
                    elif column["notnull"] and name != "request_id":
                        definition += " NOT NULL"
                    if column["dflt_value"] is not None:
                        definition += f" DEFAULT {column['dflt_value']}"
                    definitions.append(definition)
                db.execute(
                    "CREATE TABLE proposals_nullable (" + ", ".join(definitions) + ")"
                )
                columns_sql = ", ".join(quoted(name) for name in column_names)
                db.execute(
                    f"INSERT INTO proposals_nullable ({columns_sql}) "
                    f"SELECT {columns_sql} FROM proposals"
                )
                db.execute("DROP TABLE proposals")
                db.execute("ALTER TABLE proposals_nullable RENAME TO proposals")
            db.execute("""
                CREATE INDEX IF NOT EXISTS proposals_by_capture
                ON proposals(request_id, created_at)
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS proposals_by_note
                ON proposals(note_path, created_at)
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS due_reminders
                ON proposals(status, kind, proposed_at)
            """)
            proposal_columns = {
                row[1] for row in db.execute("PRAGMA table_info(proposals)")
            }
            proposal_migrations = {
                "notification_claimed_until": "TEXT",
                "reminder_claimed_until": "TEXT",
                "model": "TEXT",
                "effort": "TEXT",
                "result_note_path": "TEXT",
                "run_error": "TEXT",
                "run_id": "TEXT",
                "run_token_hash": "TEXT",
                "run_started_at": "TEXT",
            }
            for column, sql_type in proposal_migrations.items():
                if column not in proposal_columns:
                    db.execute(f"ALTER TABLE proposals ADD COLUMN {column} {sql_type}")
            db.execute("""
                CREATE TABLE IF NOT EXISTS runner_preferences (
                    runner TEXT PRIMARY KEY,
                    model TEXT,
                    effort TEXT,
                    updated_at TEXT NOT NULL
                )
            """)
            self._migrate_legacy_preferences(db)
            db.execute("""
                CREATE TABLE IF NOT EXISTS proposal_run_events (
                    run_id TEXT PRIMARY KEY,
                    proposal_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_note_path TEXT,
                    run_error TEXT,
                    completed_at TEXT NOT NULL,
                    notification_event_id TEXT,
                    notification_claimed_until TEXT
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS proposal_run_events_pending
                ON proposal_run_events(notification_event_id, completed_at)
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS proposal_comments (
                    comment_id TEXT PRIMARY KEY,
                    proposal_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    comment_type TEXT NOT NULL,
                    audio_path TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    endpoint TEXT PRIMARY KEY,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)

    def upsert_push_subscription(self, endpoint: str, p256dh: str, auth: str) -> None:
        now = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO push_subscriptions (endpoint, p256dh, auth, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(endpoint) DO UPDATE SET "
                "p256dh = excluded.p256dh, auth = excluded.auth, "
                "updated_at = excluded.updated_at",
                (endpoint, p256dh, auth, now, now),
            )

    def delete_push_subscription(self, endpoint: str) -> bool:
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            )
        return cursor.rowcount == 1

    def list_push_subscriptions(self) -> list[dict[str, str]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT endpoint, p256dh, auth FROM push_subscriptions "
                "ORDER BY created_at, endpoint"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _migrate_legacy_preferences(db: sqlite3.Connection) -> None:
        # The first release with runners remembered the last choice in a one-row
        # table with a single "<runner>_model" / "<runner>_effort" column pair.
        # Copy that choice into runner_preferences under the runner named by the
        # column prefix (keeping whichever record is newer), then drop the table.
        # Rolling back to that release recreates the table; the next start folds
        # anything it recorded back in.
        legacy = db.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'table' AND name = 'proposal_preferences'"
        ).fetchone()
        if legacy is None:
            return
        row = db.execute(
            "SELECT * FROM proposal_preferences WHERE singleton = 1"
        ).fetchone()
        if row is not None:
            columns = row.keys()
            for column in columns:
                if not column.endswith("_model") or column == "_model":
                    continue
                runner = column[: -len("_model")]
                if f"{runner}_effort" not in columns:
                    continue
                db.execute(
                    "INSERT INTO runner_preferences (runner, model, effort, updated_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(runner) DO UPDATE SET "
                    "model = excluded.model, effort = excluded.effort, "
                    "updated_at = excluded.updated_at "
                    "WHERE excluded.updated_at > runner_preferences.updated_at",
                    (runner, row[column], row[f"{runner}_effort"], row["updated_at"]),
                )
        db.execute("DROP TABLE IF EXISTS proposal_preferences")

    def update_capture_note_sha256(
        self, request_id: str, previous: str, current: str
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE jobs SET note_sha256 = ?, updated_at = ? "
                "WHERE request_id = ? AND note_sha256 = ? AND status = 'completed'",
                (current, now, request_id, previous),
            )
        return cursor.rowcount == 1

    def create_or_get(self, job: Job) -> tuple[Job, bool]:
        now = datetime.now(UTC).isoformat()
        stored = replace(
            job, created_at=job.created_at or now, updated_at=job.updated_at or now
        )
        columns = [field.name for field in fields(Job)]
        values = [getattr(stored, column) for column in columns]
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                f"INSERT OR IGNORE INTO jobs ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                values,
            )
            created = cursor.rowcount == 1
            row = db.execute(
                "SELECT * FROM jobs WHERE request_id = ?", (job.request_id,)
            ).fetchone()
        return self._row(row), created

    def install_spool_and_create(
        self, job: Job, incoming: Path, final: Path
    ) -> tuple[Job, bool]:
        """Serialize file installation and row creation under SQLite's cross-process write lock."""
        now = datetime.now(UTC).isoformat()
        stored = replace(
            job,
            spool_path=str(final),
            created_at=job.created_at or now,
            updated_at=job.updated_at or now,
        )
        columns = [field.name for field in fields(Job)]
        values = [getattr(stored, column) for column in columns]
        installed = False
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM jobs WHERE request_id = ?", (job.request_id,)
                ).fetchone()
                if row is not None:
                    existing = self._row(row)
                    self._verify_spool(existing)
                    db.commit()
                    return existing, False
                if incoming.parent != final.parent:
                    raise OSError("spool directory changed before installation")
                directory_fd = open_private_directory(final.parent, label="spool")
                try:
                    try:
                        os.unlink(
                            final.name, dir_fd=directory_fd
                        )  # orphan from a process that died before commit
                        os.fsync(directory_fd)
                    except FileNotFoundError:
                        pass
                    os.link(
                        incoming.name,
                        final.name,
                        src_dir_fd=directory_fd,
                        dst_dir_fd=directory_fd,
                        follow_symlinks=False,
                    )
                    installed = True
                    os.fsync(directory_fd)
                    db.execute(
                        f"INSERT INTO jobs ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                        values,
                    )
                    db.commit()
                    return stored, True
                except BaseException:
                    db.rollback()
                    if installed:
                        try:
                            os.unlink(final.name, dir_fd=directory_fd)
                            os.fsync(directory_fd)
                        except FileNotFoundError:
                            pass
                    raise
                finally:
                    os.close(directory_fd)
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def _verify_spool(job: Job) -> None:
        path = Path(job.spool_path)
        directory_fd = -1
        try:
            directory_fd = open_private_directory(path.parent, label="spool")
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(
                os.open(
                    path.name,
                    os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                    dir_fd=directory_fd,
                ),
                "rb",
            ) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise SpoolIntegrityError("authoritative spool integrity conflict")
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    digest.update(chunk)
        except OSError as error:
            raise SpoolIntegrityError(
                "authoritative spool integrity conflict"
            ) from error
        finally:
            if directory_fd >= 0:
                os.close(directory_fd)
        if size != job.byte_count or digest.hexdigest() != job.sha256:
            raise SpoolIntegrityError("authoritative spool integrity conflict")

    def get(self, request_id: str) -> Job | None:
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT * FROM jobs WHERE request_id = ?", (request_id,)
            ).fetchone()
        return self._row(row) if row else None

    def get_by_note_path(self, note_path: str) -> Job | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT request_id FROM jobs WHERE note_path = ?", (note_path,)
            ).fetchone()
        return self.get(row["request_id"]) if row else None

    def is_operable(self) -> bool:
        try:
            with closing(self._connect()) as db:
                row = db.execute("PRAGMA quick_check").fetchone()
            return row is not None and row[0] == "ok"
        except (OSError, sqlite3.Error):
            return False

    def transition(
        self, request_id: str, status: str, *, owner: str | None = None, **updates: Any
    ) -> Job:
        allowed = {field.name for field in fields(Job)} - {"request_id", "created_at"}
        if not set(updates) <= allowed:
            raise ValueError("unknown job field")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC).isoformat()
            updates = {"status": status, "updated_at": now, **updates}
            if status == "completed":
                updates.setdefault("completed_at", now)
            if status in TERMINAL_STATUSES:
                updates.update(claim_owner=None, claim_expires_at=None)
            assignments = ", ".join(f"{key} = ?" for key in updates)
            where = "request_id = ?"
            params: tuple[Any, ...] = (*updates.values(), request_id)
            if owner is not None:
                where += " AND claim_owner = ? AND claim_expires_at > ?"
                params += (owner, now)
            cursor = db.execute(f"UPDATE jobs SET {assignments} WHERE {where}", params)
            if owner is not None and cursor.rowcount != 1:
                raise LeaseLost("worker lease was lost")
        job = self.get(request_id)
        if job is None:
            raise KeyError(request_id)
        return job

    def record_failure(
        self,
        request_id: str,
        stage: str,
        message: str,
        *,
        owner: str | None = None,
        max_retries: int | None = None,
    ) -> Job:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC).isoformat()
            terminal = (
                "status = CASE WHEN retry_count + 1 >= ? THEN 'failed' ELSE status END, "
                if max_retries is not None
                else ""
            )
            params: list[Any] = [stage, message[:2000], now]
            if max_retries is not None:
                params.insert(0, max_retries)
            where = "request_id = ?"
            params.append(request_id)
            if owner is not None:
                where += " AND claim_owner = ? AND claim_expires_at > ?"
                params.extend((owner, now))
            cursor = db.execute(
                f"UPDATE jobs SET {terminal}error_stage = ?, error_message = ?, retry_count = retry_count + 1, "
                "updated_at = ?, claim_owner = NULL, claim_expires_at = NULL WHERE "
                + where,
                params,
            )
            if cursor.rowcount != 1:
                if owner is not None:
                    raise LeaseLost("worker lease was lost")
                raise KeyError(request_id)
            row = db.execute(
                "SELECT * FROM jobs WHERE request_id = ?", (request_id,)
            ).fetchone()
        return self._row(row)

    def retry_failed(self, request_id: str, note_sha256: str | None) -> Job | None:
        """Queue a failed job again from the last step that finished.

        ``note_sha256`` is the saved note as it is now, or None to write it again.
        The failure notice is cleared so the outcome is notified; a worker still
        sending that notice loses its claim. Returns None if the job is not failed.
        """
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE jobs SET status = CASE "
                "WHEN ? IS NOT NULL AND notification_summary IS NOT NULL THEN 'writing' "
                "WHEN transcript_path IS NOT NULL THEN 'transcribed' "
                "WHEN archive_path IS NOT NULL THEN 'archived' ELSE 'received' END, "
                "note_path = CASE WHEN ? IS NULL THEN NULL ELSE note_path END, "
                "note_sha256 = ?, retry_count = 0, error_stage = NULL, error_message = NULL, "
                "notification_nonce = NULL, notification_event_id = NULL, "
                "claim_owner = NULL, claim_expires_at = NULL, updated_at = ? "
                "WHERE request_id = ? AND status = 'failed'",
                (
                    note_sha256,
                    note_sha256,
                    note_sha256,
                    datetime.now(UTC).isoformat(),
                    request_id,
                ),
            )
        return self.get(request_id) if cursor.rowcount == 1 else None

    def record_failure_notice(self, request_id: str, nonce: str, event_id: str) -> None:
        """Record a delivered failure notice unless the job was retried meanwhile."""
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE jobs SET notification_event_id = ?, updated_at = ? "
                "WHERE request_id = ? AND status = 'failed' AND notification_nonce = ?",
                (event_id, datetime.now(UTC).isoformat(), request_id, nonce),
            )

    def assert_claim(self, request_id: str, owner: str) -> None:
        now = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT 1 FROM jobs WHERE request_id = ? AND claim_owner = ? AND claim_expires_at > ?",
                (request_id, owner, now),
            ).fetchone()
        if row is None:
            raise LeaseLost("worker lease was lost")

    def ensure_notification_nonce(self, request_id: str, owner: str) -> str:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC).isoformat()
            row = db.execute(
                "SELECT notification_nonce FROM jobs WHERE request_id = ? AND claim_owner = ? "
                "AND claim_expires_at > ?",
                (request_id, owner, now),
            ).fetchone()
            if row is None:
                db.rollback()
                raise LeaseLost("worker lease was lost")
            nonce = row["notification_nonce"]
            if nonce is None:
                nonce = secrets.token_hex(32)
                db.execute(
                    "UPDATE jobs SET notification_nonce = ?, updated_at = ? WHERE request_id = ?",
                    (nonce, now, request_id),
                )
            db.commit()
        return nonce

    @contextmanager
    def claimed_effect(
        self, request_id: str, owner: str, lease_seconds: int
    ) -> Iterator[None]:
        self.assert_claim(request_id, owner)
        if not self.renew_claim(request_id, owner, lease_seconds):
            raise LeaseLost("worker lease was lost")
        cancelled = False
        try:
            yield
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if not cancelled and not self.renew_claim(request_id, owner, lease_seconds):
                raise LeaseLost("worker lease was lost")

    def list_jobs(self) -> list[Job]:
        with closing(self._connect()) as db, db:
            rows = db.execute("SELECT * FROM jobs ORDER BY created_at").fetchall()
        return [self._row(row) for row in rows]

    def recent_jobs(self, limit: int | None = None) -> list[Job]:
        with closing(self._connect()) as db, db:
            rows = db.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC, request_id DESC LIMIT ?",
                (-1 if limit is None else limit,),
            ).fetchall()
        return [self._row(row) for row in rows]

    def delete_capture(
        self,
        request_id: str,
        archive_dir: Path,
        remove_files: Callable[[Job, list[Path]], None],
    ) -> bool:
        """Remove a capture, its recording and its proposals. False if there is none.

        ``remove_files`` gets the job and the audio of its proposal comments. Files go
        first, under the write lock: if one cannot be removed the records stay, so
        deleting can be tried again.
        """
        now = datetime.now(UTC)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM jobs WHERE request_id = ?", (request_id,)
                ).fetchone()
                if row is None:
                    db.rollback()
                    return False
                working = (
                    row["status"] not in TERMINAL_STATUSES
                    or (row["claim_expires_at"] or "") > now.isoformat()
                    or db.execute(
                        "SELECT 1 FROM proposer_runs WHERE request_id = ? "
                        "AND status = 'running' AND updated_at > ? UNION ALL "
                        "SELECT 1 FROM proposals WHERE request_id = ? AND status = 'running'",
                        (
                            request_id,
                            (now - PROPOSER_ABANDONED).isoformat(),
                            request_id,
                        ),
                    ).fetchone()
                )
                if working:
                    raise CaptureBusy("capture is still being worked on")
                own = "(SELECT proposal_id FROM proposals WHERE request_id = ?)"
                comments = db.execute(
                    "SELECT audio_path FROM proposal_comments "
                    f"WHERE audio_path IS NOT NULL AND proposal_id IN {own}",
                    (request_id,),
                ).fetchall()
                remove_files(
                    self._row(row),
                    [Path(comment["audio_path"]) for comment in comments],
                )
                if row["archive_path"] and row["archive_deleted_at"] is None:
                    self._delete_archive(row, archive_dir)
                for table in ("proposal_run_events", "proposal_comments"):
                    db.execute(
                        f"DELETE FROM {table} WHERE proposal_id IN {own}", (request_id,)
                    )
                for table in ("proposals", "proposer_runs", "jobs"):
                    db.execute(
                        f"DELETE FROM {table} WHERE request_id = ?", (request_id,)
                    )
                db.commit()
                return True
            except BaseException:
                db.rollback()
                raise

    def recent_threads(self, limit: int) -> list[dict[str, Any]]:
        with closing(self._connect()) as db, db:
            rows = db.execute(
                """
                WITH ranked AS (
                    SELECT *,
                           COUNT(*) OVER (PARTITION BY thread_id) AS recording_count,
                           ROW_NUMBER() OVER (
                               PARTITION BY thread_id ORDER BY created_at DESC, request_id DESC
                           ) AS position
                    FROM jobs
                )
                SELECT thread_id,
                       request_id AS latest_request_id,
                       recording_count,
                       status AS latest_status,
                       updated_at,
                       SUBSTR(COALESCE(notification_summary, original_filename), 1, 80) AS preview
                FROM ranked
                WHERE position = 1
                ORDER BY created_at DESC, request_id DESC
                LIMIT ?
            """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_proposer_run(self, request_id: str) -> bool:
        now = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            completed = db.execute(
                "SELECT 1 FROM jobs WHERE request_id = ? AND status = 'completed'",
                (request_id,),
            ).fetchone()
            if completed is None:
                db.rollback()
                return False
            cursor = db.execute(
                "INSERT OR IGNORE INTO proposer_runs "
                "(request_id, status, created_at, updated_at) VALUES (?, 'running', ?, ?)",
                (request_id, now, now),
            )
            return cursor.rowcount == 1

    def finish_proposer_run(
        self,
        request_id: str,
        status: str,
        *,
        error: str | None = None,
        notification_event_id: str | None = None,
    ) -> None:
        if status not in {"completed", "failed"}:
            raise ValueError("invalid proposer run status")
        now = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE proposer_runs SET status = ?, error = ?, "
                "notification_event_id = COALESCE(?, notification_event_id), updated_at = ? "
                "WHERE request_id = ?",
                (status, error, notification_event_id, now, request_id),
            )

    def create_proposals(
        self,
        request_id: str | None,
        drafts: list[dict[str, Any]],
        *,
        note_path: str | None = None,
        now: datetime | None = None,
        revises_proposal_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if (request_id is None) == (note_path is None):
            raise ValueError("proposal must reference exactly one capture or note")
        if note_path is not None:
            path = Path(note_path)
            if (
                path.is_absolute()
                or path.as_posix() != note_path
                or not path.parts
                or any(part in {"", ".", ".."} for part in path.parts)
            ):
                raise ValueError("proposal note path must be vault-relative")
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            raise ValueError("proposal clock must be timezone-aware")
        stamp = current.astimezone(UTC).isoformat()
        columns = (
            "proposal_id",
            "request_id",
            "note_path",
            "kind",
            "reason",
            "content",
            "proposed_at",
            "status",
            "runner",
            "proposer_session_ref",
            "runner_session_ref",
            "notification_event_id",
            "reminder_event_id",
            "notification_claimed_until",
            "reminder_claimed_until",
            "created_at",
            "updated_at",
            "approved_at",
            "completed_at",
            "revises_proposal_id",
            "expired_at",
        )
        records = []
        with closing(self._connect()) as db, db:
            for draft in drafts:
                values = (
                    str(uuid.uuid4()),
                    request_id,
                    note_path,
                    draft["kind"],
                    draft["reason"],
                    draft["content"],
                    draft.get("proposed_at"),
                    "pending",
                    None,
                    draft.get("proposer_session_ref"),
                    None,
                    None,
                    None,
                    None,
                    None,
                    stamp,
                    stamp,
                    None,
                    None,
                    revises_proposal_id,
                    None,
                )
                db.execute(
                    f"INSERT INTO proposals ({', '.join(columns)}) "
                    f"VALUES ({', '.join('?' for _ in values)})",
                    values,
                )
                records.append(dict(zip(columns, values)))
        return records

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            if result["expired_at"] is not None or result["status"] == "expired":
                result["owner_signal"] = "weak_not_interested"
            result["comments"] = [
                {
                    key: comment[key]
                    for key in ("comment_id", "text", "comment_type", "created_at")
                }
                for comment in db.execute(
                    "SELECT * FROM proposal_comments WHERE proposal_id = ? ORDER BY created_at",
                    (proposal_id,),
                ).fetchall()
            ]
        return result

    def proposal_history(
        self, request_id: str | None = None, *, note_path: str | None = None
    ) -> list[dict[str, Any]]:
        if (request_id is None) == (note_path is None):
            raise ValueError("history requires exactly one capture or note reference")
        where = "request_id = ?" if request_id is not None else "note_path = ?"
        value = request_id if request_id is not None else note_path
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT proposal_id, note_path, kind, reason, content, proposed_at, status, "
                "runner, proposer_session_ref, runner_session_ref, revises_proposal_id, "
                "created_at, approved_at, completed_at, expired_at FROM proposals WHERE "
                + where
                + " ORDER BY created_at, proposal_id",
                (value,),
            ).fetchall()
            history = []
            for row in rows:
                item = dict(row)
                proposal_id = item.pop("proposal_id")
                if item["expired_at"] is not None or item["status"] == "expired":
                    item["owner_signal"] = "weak_not_interested"
                item["comments"] = [
                    {
                        key: comment[key]
                        for key in ("text", "comment_type", "created_at")
                    }
                    for comment in db.execute(
                        "SELECT text, comment_type, created_at FROM proposal_comments "
                        "WHERE proposal_id = ? ORDER BY created_at, comment_id",
                        (proposal_id,),
                    ).fetchall()
                ]
                history.append(item)
        return history

    def list_proposals(self, status: str = "pending") -> list[dict[str, Any]]:
        if status not in {"pending", "past", "all"}:
            raise ValueError("invalid proposal filter")
        where = (
            "status IN ('pending', 'running')"
            if status == "pending"
            else "status IN ('done', 'skipped', 'failed', 'expired', 'revised', 'approved')"
            if status == "past"
            else "1 = 1"
        )
        with closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT * FROM proposals WHERE {where} ORDER BY created_at DESC, proposal_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def proposals_for_capture(self, request_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM proposals WHERE request_id = ? "
                "ORDER BY created_at, proposal_id",
                (request_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def last_runner_options(self) -> dict[str, dict[str, str | None]]:
        """The model and effort most recently chosen for each runner."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT runner, model, effort FROM runner_preferences ORDER BY runner"
            ).fetchall()
        return {
            row["runner"]: {"model": row["model"], "effort": row["effort"]}
            for row in rows
        }

    def start_proposal_run(
        self,
        proposal_id: str,
        runner: str,
        model: str | None,
        effort: str | None,
        run_id: str,
        token_hash: str,
        *,
        comment: str | None = None,
        comment_type: str = "typed",
        audio_path: str | None = None,
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            proposal = db.execute(
                "SELECT kind, status FROM proposals WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
            if (
                proposal is None
                or proposal["kind"] not in RUNNER_KINDS
                or proposal["status"] not in {"pending", "failed", "expired"}
            ):
                db.rollback()
                return False
            if comment is not None and comment.strip():
                db.execute(
                    "INSERT INTO proposal_comments "
                    "(comment_id, proposal_id, text, comment_type, audio_path, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        str(uuid.uuid4()),
                        proposal_id,
                        comment,
                        comment_type,
                        audio_path,
                        now,
                    ),
                )
            cursor = db.execute(
                "UPDATE proposals SET status = 'running', runner = ?, model = ?, effort = ?, "
                "runner_session_ref = NULL, result_note_path = NULL, run_error = NULL, "
                "run_id = ?, run_token_hash = ?, run_started_at = ?, "
                "approved_at = ?, completed_at = NULL, updated_at = ? "
                "WHERE proposal_id = ? AND status IN ('pending', 'failed', 'expired')",
                (
                    runner,
                    model,
                    effort,
                    run_id,
                    token_hash,
                    now,
                    now,
                    now,
                    proposal_id,
                ),
            )
            if cursor.rowcount != 1:
                db.rollback()
                return False
            if model is not None or effort is not None:
                db.execute(
                    "INSERT INTO runner_preferences (runner, model, effort, updated_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(runner) DO UPDATE SET "
                    "model = excluded.model, effort = excluded.effort, "
                    "updated_at = excluded.updated_at",
                    (runner, model, effort, now),
                )
            db.commit()
        return True

    def report_proposal_run(
        self,
        proposal_id: str,
        run_id: str,
        token_hash: str,
        status: str,
        *,
        session_ref: str | None = None,
        result_note_path: str | None = None,
        error: str | None = None,
    ) -> tuple[dict[str, Any], bool] | None:
        if status not in {"started", "done", "failed"}:
            raise ValueError("invalid run report status")
        if status == "done" and not result_note_path:
            raise ValueError("done run report requires a result note path")
        if status == "failed" and not error:
            raise ValueError("failed run report requires a reason")
        now = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM proposals WHERE proposal_id = ? AND run_id = ? "
                "AND run_token_hash = ?",
                (proposal_id, run_id, token_hash),
            ).fetchone()
            if row is None:
                db.rollback()
                return None
            if row["status"] != "running":
                if (
                    status == "started"
                    and session_ref
                    and not row["runner_session_ref"]
                ):
                    db.execute(
                        "UPDATE proposals SET runner_session_ref = ?, updated_at = ? "
                        "WHERE proposal_id = ? AND run_id = ?",
                        (session_ref, now, proposal_id, run_id),
                    )
                    row = db.execute(
                        "SELECT * FROM proposals WHERE proposal_id = ? AND run_id = ?",
                        (proposal_id, run_id),
                    ).fetchone()
                db.commit()
                proposal = dict(row)
                proposal["comments"] = []
                return proposal, False
            if status == "started":
                db.execute(
                    "UPDATE proposals SET runner_session_ref = ?, updated_at = ? "
                    "WHERE proposal_id = ? AND run_id = ? AND status = 'running'",
                    (session_ref, now, proposal_id, run_id),
                )
            elif status == "done":
                db.execute(
                    "UPDATE proposals SET status = 'done', result_note_path = ?, "
                    "run_error = NULL, completed_at = ?, updated_at = ? "
                    "WHERE proposal_id = ? AND run_id = ? AND status = 'running'",
                    (result_note_path, now, now, proposal_id, run_id),
                )
            else:
                db.execute(
                    "UPDATE proposals SET status = 'failed', run_error = ?, "
                    "completed_at = ?, updated_at = ? "
                    "WHERE proposal_id = ? AND run_id = ? AND status = 'running'",
                    (error, now, now, proposal_id, run_id),
                )
            if status in {"done", "failed"}:
                db.execute(
                    "INSERT INTO proposal_run_events "
                    "(run_id, proposal_id, status, result_note_path, run_error, completed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        proposal_id,
                        status,
                        result_note_path if status == "done" else None,
                        error if status == "failed" else None,
                        now,
                    ),
                )
            db.commit()
        return self.get_proposal(proposal_id), status != "started"

    def fail_proposal_run(self, proposal_id: str, run_id: str, error: str) -> bool:
        now = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE proposals SET status = 'failed', run_error = ?, "
                "completed_at = ?, updated_at = ? WHERE proposal_id = ? "
                "AND run_id = ? AND status IN ('running', 'done')",
                (error, now, now, proposal_id, run_id),
            )
            if cursor.rowcount == 1:
                db.execute(
                    "UPDATE proposal_run_events SET status = 'failed', "
                    "result_note_path = NULL, run_error = ?, completed_at = ? "
                    "WHERE run_id = ? AND notification_event_id IS NULL",
                    (error, now, run_id),
                )
        return cursor.rowcount == 1

    def fail_stale_proposal_runs(
        self, cutoff: datetime, now: datetime, reason: str
    ) -> list[dict[str, Any]]:
        if cutoff.tzinfo is None or now.tzinfo is None:
            raise ValueError("run timestamps must be timezone-aware")
        stamp = now.astimezone(UTC).isoformat()
        cutoff_stamp = cutoff.astimezone(UTC).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT * FROM proposals WHERE status = 'running' AND run_started_at <= ?",
                (cutoff_stamp,),
            ).fetchall()
            db.execute(
                "UPDATE proposals SET status = 'failed', run_error = ?, "
                "completed_at = ?, updated_at = ? "
                "WHERE status = 'running' AND run_started_at <= ?",
                (reason, stamp, stamp, cutoff_stamp),
            )
            for row in rows:
                db.execute(
                    "INSERT OR IGNORE INTO proposal_run_events "
                    "(run_id, proposal_id, status, run_error, completed_at) "
                    "VALUES (?, ?, 'failed', ?, ?)",
                    (row["run_id"], row["proposal_id"], reason, stamp),
                )
            db.commit()
        return [dict(row) for row in rows]

    def unnotified_run_events(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT events.run_id, events.proposal_id, events.status, "
                "events.result_note_path, events.run_error, proposals.kind, proposals.reason "
                "FROM proposal_run_events AS events "
                "JOIN proposals ON proposals.proposal_id = events.proposal_id "
                "WHERE events.notification_event_id IS NULL "
                "ORDER BY events.completed_at, events.proposal_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_run_notification(
        self, run_id: str, now: datetime, lease_seconds: int = 60
    ) -> bool:
        if now.tzinfo is None:
            raise ValueError("run notification clock must be timezone-aware")
        stamp = now.astimezone(UTC).isoformat()
        expiry = (now.astimezone(UTC) + timedelta(seconds=lease_seconds)).isoformat()
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE proposal_run_events SET notification_claimed_until = ? "
                "WHERE run_id = ? AND notification_event_id IS NULL "
                "AND (notification_claimed_until IS NULL OR notification_claimed_until <= ?)",
                (expiry, run_id, stamp),
            )
        return cursor.rowcount == 1

    def release_run_notification(self, run_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE proposal_run_events SET notification_claimed_until = NULL "
                "WHERE run_id = ? AND notification_event_id IS NULL",
                (run_id,),
            )

    def mark_run_notified(self, run_id: str, event_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE proposal_run_events SET notification_event_id = ?, "
                "notification_claimed_until = NULL WHERE run_id = ? "
                "AND notification_event_id IS NULL",
                (event_id, run_id),
            )

    def pending_proposal_count(self) -> int:
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT COUNT(*) FROM proposals WHERE status = 'pending'"
            ).fetchone()[0]

    def expire_pending_proposals(self, now: datetime, expiry_days: int) -> int:
        if now.tzinfo is None:
            raise ValueError("proposal expiry clock must be timezone-aware")
        if expiry_days < 1:
            raise ValueError("proposal expiry days must be at least 1")
        current = now.astimezone(UTC)
        stamp = current.isoformat()
        cutoff = (current - timedelta(days=expiry_days)).isoformat()
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE proposals SET status = 'expired', updated_at = ?, completed_at = ?, "
                "expired_at = COALESCE(expired_at, ?) "
                "WHERE status = 'pending' AND ((kind = 'reminder' AND proposed_at IS NOT NULL "
                "AND proposed_at <= ?) OR (kind != 'reminder' AND created_at <= ?))",
                (stamp, stamp, stamp, stamp, cutoff),
            )
        return cursor.rowcount

    def expired_capture_request_ids(self, now: datetime) -> list[str]:
        if now.tzinfo is None:
            raise ValueError("proposal expiry clock must be timezone-aware")
        stamp = now.astimezone(UTC).isoformat()
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT DISTINCT request_id FROM proposals "
                "WHERE status = 'expired' AND request_id IS NOT NULL AND updated_at = ? "
                "ORDER BY request_id",
                (stamp,),
            ).fetchall()
        return [row["request_id"] for row in rows]

    def add_proposal_comment(
        self,
        proposal_id: str,
        text: str,
        *,
        comment_type: str = "typed",
        audio_path: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        if not text.strip():
            raise ValueError("proposal comment must not be empty")
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            raise ValueError("proposal clock must be timezone-aware")
        stamp = current.astimezone(UTC).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status FROM proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
            if row is None or row["status"] != "pending":
                db.rollback()
                return False
            db.execute(
                "INSERT INTO proposal_comments "
                "(comment_id, proposal_id, text, comment_type, audio_path, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), proposal_id, text, comment_type, audio_path, stamp),
            )
            db.execute(
                "UPDATE proposals SET updated_at = ? WHERE proposal_id = ?",
                (stamp, proposal_id),
            )
            db.commit()
        return True

    def replace_proposal(
        self,
        proposal_id: str,
        draft: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            raise ValueError("proposal clock must be timezone-aware")
        stamp = current.astimezone(UTC).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT request_id, note_path, status FROM proposals WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
            if previous is None or previous["status"] != "pending":
                db.rollback()
                return None
            replacement_id = str(uuid.uuid4())
            columns = (
                "proposal_id",
                "request_id",
                "note_path",
                "kind",
                "reason",
                "content",
                "proposed_at",
                "status",
                "proposer_session_ref",
                "created_at",
                "updated_at",
                "revises_proposal_id",
            )
            values = (
                replacement_id,
                previous["request_id"],
                previous["note_path"],
                draft["kind"],
                draft["reason"],
                draft["content"],
                draft.get("proposed_at"),
                "pending",
                draft.get("proposer_session_ref"),
                stamp,
                stamp,
                proposal_id,
            )
            db.execute(
                f"INSERT INTO proposals ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in values)})",
                values,
            )
            db.execute(
                "UPDATE proposals SET status = 'revised', updated_at = ?, completed_at = ? "
                "WHERE proposal_id = ? AND status = 'pending'",
                (stamp, stamp, proposal_id),
            )
            db.commit()
        return dict(zip(columns, values))

    def proposal_has_audio_comment(self, proposal_id: str, audio_path: str) -> bool:
        with closing(self._connect()) as db:
            return (
                db.execute(
                    "SELECT 1 FROM proposal_comments "
                    "WHERE proposal_id = ? AND audio_path = ?",
                    (proposal_id, audio_path),
                ).fetchone()
                is not None
            )

    def claim_proposal_notification(
        self, proposal_id: str, now: datetime, lease_seconds: int = 60
    ) -> bool:
        if now.tzinfo is None:
            raise ValueError("notification clock must be timezone-aware")
        stamp = now.astimezone(UTC).isoformat()
        expiry = (now.astimezone(UTC) + timedelta(seconds=lease_seconds)).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "UPDATE proposals SET notification_claimed_until = ? "
                "WHERE proposal_id = ? AND notification_event_id IS NULL "
                "AND (notification_claimed_until IS NULL OR notification_claimed_until <= ?)",
                (expiry, proposal_id, stamp),
            )
        return cursor.rowcount == 1

    def release_proposal_notification(self, proposal_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE proposals SET notification_claimed_until = NULL "
                "WHERE proposal_id = ? AND notification_event_id IS NULL",
                (proposal_id,),
            )

    def mark_proposal_notified(self, proposal_id: str, event_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE proposals SET notification_event_id = ?, notification_claimed_until = NULL, updated_at = ? "
                "WHERE proposal_id = ? AND notification_event_id IS NULL",
                (event_id, datetime.now(UTC).isoformat(), proposal_id),
            )

    def unnotified_proposals(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM proposals WHERE notification_event_id IS NULL ORDER BY created_at"
            ).fetchall()
        return [dict(row) for row in rows]

    def decide_proposal(
        self,
        proposal_id: str,
        status: str,
        *,
        comment: str | None = None,
        comment_type: str = "typed",
        audio_path: str | None = None,
        proposed_at: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        if status not in {"approved", "skipped"}:
            raise ValueError("invalid proposal decision")
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            raise ValueError("proposal clock must be timezone-aware")
        stamp = current.astimezone(UTC).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT kind, status, proposed_at FROM proposals WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
            # A failed run stays with the owner until it is retried or skipped.
            allowed_statuses = (
                {"pending", "expired"}
                if status == "approved"
                else {"pending", "failed"}
            )
            if row is None or row["status"] not in allowed_statuses:
                db.rollback()
                return False
            expired_reminder = row["status"] == "expired" and row["kind"] == "reminder"
            if status == "approved" and row["kind"] == "reminder":
                if proposed_at is None and not expired_reminder:
                    proposed_at = row["proposed_at"]
                if proposed_at is None:
                    db.rollback()
                    raise ValueError("a new reminder time is required")
                try:
                    reminder_time = datetime.fromisoformat(proposed_at)
                except ValueError as error:
                    db.rollback()
                    raise ValueError(
                        "reminder time must be an ISO timestamp"
                    ) from error
                if reminder_time.tzinfo is None:
                    db.rollback()
                    raise ValueError("reminder time must include a timezone")
                proposed_at = reminder_time.astimezone(UTC).isoformat()
                if expired_reminder and reminder_time.astimezone(
                    UTC
                ) <= current.astimezone(UTC):
                    db.rollback()
                    raise ValueError("new reminder time must be in the future")
            if comment is not None and comment.strip():
                db.execute(
                    "INSERT INTO proposal_comments "
                    "(comment_id, proposal_id, text, comment_type, audio_path, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        str(uuid.uuid4()),
                        proposal_id,
                        comment,
                        comment_type,
                        audio_path,
                        stamp,
                    ),
                )
            cursor = db.execute(
                "UPDATE proposals SET status = ?, proposed_at = COALESCE(?, proposed_at), "
                "approved_at = CASE WHEN ? = 'approved' THEN ? ELSE approved_at END, updated_at = ? "
                "WHERE proposal_id = ? AND status = ?",
                (status, proposed_at, status, stamp, stamp, proposal_id, row["status"]),
            )
            if cursor.rowcount != 1:
                db.rollback()
                return False
            db.commit()
        return True

    def reopen_proposal(self, proposal_id: str) -> bool:
        """Put a skipped proposal back to pending, without its earlier failed run."""
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE proposals SET status = 'pending', runner = NULL, "
                "runner_session_ref = NULL, run_error = NULL, approved_at = NULL, "
                "completed_at = NULL, updated_at = ? "
                "WHERE proposal_id = ? AND status = 'skipped'",
                (datetime.now(UTC).isoformat(), proposal_id),
            )
        return cursor.rowcount == 1

    def claim_due_reminders(
        self, now: datetime, lease_seconds: int = 60
    ) -> list[dict[str, Any]]:
        if now.tzinfo is None:
            raise ValueError("scheduler clock must be timezone-aware")
        stamp = now.astimezone(UTC).isoformat()
        expiry = (now.astimezone(UTC) + timedelta(seconds=lease_seconds)).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT * FROM proposals WHERE kind = 'reminder' AND status = 'approved' "
                "AND proposed_at <= ? AND (reminder_claimed_until IS NULL OR reminder_claimed_until <= ?) "
                "ORDER BY proposed_at, proposal_id",
                (stamp, stamp),
            ).fetchall()
            claimed = []
            for row in rows:
                cursor = db.execute(
                    "UPDATE proposals SET reminder_claimed_until = ? WHERE proposal_id = ? "
                    "AND status = 'approved' AND (reminder_claimed_until IS NULL OR reminder_claimed_until <= ?)",
                    (expiry, row["proposal_id"], stamp),
                )
                if cursor.rowcount == 1:
                    record = dict(row)
                    record["reminder_claimed_until"] = expiry
                    claimed.append(record)
            db.commit()
        return claimed

    def release_reminder_claim(self, proposal_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE proposals SET reminder_claimed_until = NULL "
                "WHERE proposal_id = ? AND status = 'approved'",
                (proposal_id,),
            )

    def complete_reminder(self, proposal_id: str, event_id: str, now: datetime) -> bool:
        stamp = now.astimezone(UTC).isoformat()
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE proposals SET status = 'done', reminder_event_id = ?, "
                "reminder_claimed_until = NULL, completed_at = ?, updated_at = ? WHERE proposal_id = ? "
                "AND status = 'approved' AND kind = 'reminder'",
                (event_id, stamp, stamp, proposal_id),
            )
        return cursor.rowcount == 1

    def recoverable(self, max_retries: int | None = None) -> list[Job]:
        with closing(self._connect()) as db, db:
            if max_retries is not None:
                now = datetime.now(UTC).isoformat()
                db.execute(
                    "UPDATE jobs SET status = 'failed', claim_owner = NULL, claim_expires_at = NULL, updated_at = ? "
                    "WHERE status NOT IN ('completed','failed') AND retry_count >= ?",
                    (now, max_retries),
                )
            rows = db.execute(
                "SELECT * FROM jobs WHERE status NOT IN ('completed','failed') "
                "OR (status = 'failed' AND notification_event_id IS NULL) "
                "ORDER BY status = 'failed', created_at"
            ).fetchall()
        return [self._row(row) for row in rows]

    def claim_next(
        self,
        owner: str,
        lease_seconds: int,
        max_retries: int | None = None,
        *,
        now: datetime | None = None,
    ) -> Job | None:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            current = now or datetime.now(UTC)
            expiry = (current + timedelta(seconds=lease_seconds)).isoformat()
            params: list[Any] = [current.isoformat()]
            retry_clause = ""
            if max_retries is not None:
                retry_clause = " AND retry_count < ?"
                params.append(max_retries)
            if max_retries is not None:
                db.execute(
                    "UPDATE jobs SET status = 'failed', claim_owner = NULL, claim_expires_at = NULL, updated_at = ? "
                    "WHERE status NOT IN ('completed','failed') AND retry_count >= ?",
                    (current.isoformat(), max_retries),
                )
            row = db.execute(
                "SELECT request_id, status, notification_nonce FROM jobs "
                "WHERE (claim_owner IS NULL OR claim_expires_at <= ?) AND "
                "((status NOT IN ('completed','failed')" + retry_clause + ") "
                "OR (status = 'failed' AND notification_event_id IS NULL)) "
                "ORDER BY status = 'failed', created_at LIMIT 1",
                params,
            ).fetchone()
            if row is None:
                db.commit()
                return None
            nonce = (
                secrets.token_hex(32)
                if row["status"] == "failed" and row["notification_nonce"] is None
                else None
            )
            db.execute(
                "UPDATE jobs SET claim_owner = ?, claim_expires_at = ?, updated_at = ?, "
                "notification_nonce = COALESCE(notification_nonce, ?) WHERE request_id = ?",
                (owner, expiry, current.isoformat(), nonce, row["request_id"]),
            )
            claimed = db.execute(
                "SELECT * FROM jobs WHERE request_id = ?", (row["request_id"],)
            ).fetchone()
            db.commit()
        return self._row(claimed)

    def renew_claim(self, request_id: str, owner: str, lease_seconds: int) -> bool:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = datetime.now(UTC)
            expiry = (current + timedelta(seconds=lease_seconds)).isoformat()
            cursor = db.execute(
                "UPDATE jobs SET claim_expires_at = ? WHERE request_id = ? AND claim_owner = ? "
                "AND claim_expires_at IS NOT NULL AND claim_expires_at > ?",
                (expiry, request_id, owner, current.isoformat()),
            )
        return cursor.rowcount == 1

    def release_claim(self, request_id: str, owner: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE jobs SET claim_owner = NULL, claim_expires_at = NULL WHERE request_id = ? AND claim_owner = ?",
                (request_id, owner),
            )

    @staticmethod
    def _require_same_directory(path: Path, directory_fd: int) -> None:
        current = os.stat(path, follow_symlinks=False)
        held = os.fstat(directory_fd)
        if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (
            held.st_dev,
            held.st_ino,
        ):
            raise OSError("archive directory changed during retention")

    @classmethod
    def _delete_archive(cls, row: sqlite3.Row, archive_dir: Path) -> str:
        path = Path(row["archive_path"])
        if archive_dir != archive_dir.resolve(strict=True):
            raise OSError("archive retention root conflict")
        if path.parent != archive_dir or path.name != row["stored_filename"]:
            raise OSError("archive retention path conflict")
        directory_fd = os.open(
            archive_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            cls._require_same_directory(archive_dir, directory_fd)
            try:
                fd = os.open(
                    row["stored_filename"],
                    os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                    dir_fd=directory_fd,
                )
            except FileNotFoundError:
                os.fsync(directory_fd)
                cls._require_same_directory(archive_dir, directory_fd)
                return "missing"
            except OSError as error:
                raise OSError("archive retention object conflict") from error
            try:
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode):
                    raise OSError("archive retention object conflict")
                digest = hashlib.sha256()
                size = 0
                with os.fdopen(fd, "rb") as stream:
                    fd = -1
                    while chunk := stream.read(1024 * 1024):
                        size += len(chunk)
                        digest.update(chunk)
                if size != row["byte_count"] or digest.hexdigest() != row["sha256"]:
                    raise OSError("archive retention content conflict")
                current = os.stat(
                    row["stored_filename"], dir_fd=directory_fd, follow_symlinks=False
                )
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    raise OSError("archive retention object changed")
                cls._require_same_directory(archive_dir, directory_fd)
                os.unlink(row["stored_filename"], dir_fd=directory_fd)
                os.fsync(directory_fd)
                cls._require_same_directory(archive_dir, directory_fd)
                return "deleted"
            finally:
                if fd >= 0:
                    os.close(fd)
        finally:
            os.close(directory_fd)

    def enforce_archive_retention(
        self, cap_bytes: int, archive_dir: Path
    ) -> list[tuple[str, str]]:
        if cap_bytes < 0:
            raise ValueError("archive retention cap cannot be negative")
        events: list[tuple[str, str]] = []
        with closing(self._connect()) as db:
            pending = db.execute(
                "SELECT * FROM jobs WHERE archive_path IS NOT NULL AND archive_deleted_at IS NULL "
                "AND archive_delete_outcome = 'deleting' "
                "ORDER BY completed_at, created_at, request_id"
            ).fetchall()
            pending_ids = {row["request_id"] for row in pending}
            for row in pending:
                try:
                    outcome = self._delete_archive(row, archive_dir)
                except OSError as error:
                    now = datetime.now(UTC).isoformat()
                    with db:
                        db.execute(
                            "UPDATE jobs SET error_stage = 'retention', error_message = ?, updated_at = ? "
                            "WHERE request_id = ?",
                            (f"retention conflict: {error}", now, row["request_id"]),
                        )
                    events.append((row["request_id"], "conflict"))
                    continue
                if outcome == "missing":
                    outcome = "deleted"
                deleted_at = datetime.now(UTC).isoformat()
                with db:
                    db.execute(
                        "UPDATE jobs SET archive_deleted_at = ?, archive_delete_outcome = ?, "
                        "error_stage = NULL, error_message = NULL, updated_at = ? WHERE request_id = ?",
                        (deleted_at, outcome, deleted_at, row["request_id"]),
                    )
                events.append((row["request_id"], outcome))
            rows = db.execute(
                "SELECT * FROM jobs WHERE status = 'completed' AND archive_path IS NOT NULL "
                "AND archive_deleted_at IS NULL ORDER BY completed_at, created_at, request_id"
            ).fetchall()
            usage = sum(row["byte_count"] for row in rows)
            for row in rows:
                if usage <= cap_bytes:
                    break
                if row["request_id"] in pending_ids:
                    continue
                marked_at = datetime.now(UTC).isoformat()
                with db:
                    db.execute(
                        "UPDATE jobs SET archive_delete_outcome = 'deleting', updated_at = ? "
                        "WHERE request_id = ? AND archive_deleted_at IS NULL",
                        (marked_at, row["request_id"]),
                    )
                try:
                    outcome = self._delete_archive(row, archive_dir)
                except OSError as error:
                    now = datetime.now(UTC).isoformat()
                    with db:
                        db.execute(
                            "UPDATE jobs SET error_stage = 'retention', error_message = ?, updated_at = ? "
                            "WHERE request_id = ?",
                            (f"retention conflict: {error}", now, row["request_id"]),
                        )
                    events.append((row["request_id"], "conflict"))
                    continue
                deleted_at = datetime.now(UTC).isoformat()
                with db:
                    db.execute(
                        "UPDATE jobs SET archive_deleted_at = ?, archive_delete_outcome = ?, "
                        "error_stage = NULL, error_message = NULL, updated_at = ? WHERE request_id = ?",
                        (deleted_at, outcome, deleted_at, row["request_id"]),
                    )
                usage -= row["byte_count"]
                events.append((row["request_id"], outcome))
        return events

    @staticmethod
    def _row(row: sqlite3.Row) -> Job:
        values = dict(row)
        values["comment_audio"] = bool(values["comment_audio"])
        return Job(**values)
