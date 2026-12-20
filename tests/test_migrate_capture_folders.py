import sqlite3
import sys
import uuid
from pathlib import Path

import pytest

from voice_note_intake.migrate_capture_folders import main
from voice_note_intake.store import Job, JobStore


def make_job(request_id: str, thread_id: str) -> Job:
    return Job(
        request_id=request_id,
        thread_id=thread_id,
        sha256="a" * 64,
        original_filename="recording.wav",
        stored_filename="recording.wav",
        content_type="audio/wav",
        byte_count=1,
        spool_path="spool/recording.wav",
        note_path="Voice Inbox/Note.md",
        status="completed",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def invoke(monkeypatch, vault: Path, database: Path, *extra: str) -> int:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "voice-note-migrate-capture-folders",
            "--vault",
            str(vault),
            "--database",
            str(database),
            *extra,
        ],
    )
    return main()


def test_migration_moves_folders_rewrites_links_and_preserves_recent_threads(
    tmp_path, monkeypatch
):
    vault = tmp_path / "vault"
    inbox = vault / "Voice Inbox"
    threads = vault / "Voice Threads"
    inbox.mkdir(parents=True)
    threads.mkdir()
    request_id, thread_id = str(uuid.uuid4()), str(uuid.uuid4())
    (inbox / "Note.md").write_text(
        f'---\nrequest_id: "{request_id}"\nthread_id: "{thread_id}"\n'
        f'thread: "[[Voice Threads/{thread_id}|Voice thread]]"\n'
        'created_at: "2026-01-01T00:00:00+00:00"\n---\n\n# Note\n',
        encoding="utf-8",
    )
    (threads / f"{thread_id}.md").write_text(
        f'---\nthread_id: "{thread_id}"\ntags: ["voice-thread"]\n---\n\n'
        f"# Voice Thread\n\n## Notes\n\n- [[Voice Inbox/Note]]\n",
        encoding="utf-8",
    )
    (vault / "Elsewhere.md").write_text(
        f"[[Voice Inbox/Note|capture]] and [thread](Voice%20Threads/{thread_id}.md)\n",
        encoding="utf-8",
    )
    database = tmp_path / "state" / "jobs.sqlite3"
    store = JobStore(database)
    store.create_or_get(make_job(request_id, thread_id))
    before_threads = store.recent_threads(10)

    assert (
        invoke(
            monkeypatch,
            vault,
            database,
            "--inbox-to",
            "Captures",
            "--threads-to",
            "Threads",
            "--dry-run",
        )
        == 0
    )
    assert (inbox / "Note.md").exists()
    assert not (vault / "Captures").exists()

    assert (
        invoke(
            monkeypatch,
            vault,
            database,
            "--inbox-to",
            "Captures",
            "--threads-to",
            "Threads",
        )
        == 0
    )
    migrated = vault / "Captures" / "Note.md"
    assert "form: voice" in migrated.read_text(encoding="utf-8")
    assert f"[[Threads/{thread_id}|Voice thread]]" in migrated.read_text(
        encoding="utf-8"
    )
    assert "[[Captures/Note]]" in (vault / "Threads" / f"{thread_id}.md").read_text(
        encoding="utf-8"
    )
    elsewhere = (vault / "Elsewhere.md").read_text(encoding="utf-8")
    assert "[[Captures/Note|capture]]" in elsewhere
    assert f"[thread](Threads/{thread_id}.md)" in elsewhere
    assert store.get(request_id).note_path == "Captures/Note.md"
    assert store.recent_threads(10) == before_threads

    monkeypatch.setenv("VOICE_INBOX", "Captures")
    monkeypatch.setenv("VOICE_THREADS", "Threads")
    from voice_note_intake.lint_vault import scan

    count, issues = scan(vault)
    assert count == 3
    assert issues == []

    contents = {
        path.relative_to(vault).as_posix(): path.read_bytes()
        for path in vault.rglob("*.md")
    }
    assert (
        invoke(
            monkeypatch,
            vault,
            database,
            "--inbox-to",
            "Captures",
            "--threads-to",
            "Threads",
        )
        == 0
    )
    assert {
        path.relative_to(vault).as_posix(): path.read_bytes()
        for path in vault.rglob("*.md")
    } == contents


def test_migration_refuses_different_existing_target(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / "Voice Inbox").mkdir(parents=True)
    (vault / "Voice Inbox" / "note.md").write_text("old", encoding="utf-8")
    (vault / "Captures").mkdir()
    (vault / "Captures" / "note.md").write_text("different", encoding="utf-8")
    database = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE jobs (request_id TEXT PRIMARY KEY, note_path TEXT)"
        )
    with pytest.raises(SystemExit):
        invoke(monkeypatch, vault, database, "--inbox-to", "Captures")
    assert (vault / "Voice Inbox" / "note.md").read_text(encoding="utf-8") == "old"


def make_vault(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Voice Inbox").mkdir(parents=True)
    (vault / "Voice Threads").mkdir()
    database = tmp_path / "state" / "jobs.sqlite3"
    JobStore(database)
    return vault, database


@pytest.mark.parametrize(
    "extra, missing",
    [
        (["--threads-to", "Threads"], "--inbox-to"),
        (["--inbox-to", "Captures"], "--threads-to"),
        ([], "--inbox-to"),
    ],
)
def test_migration_requires_targets_instead_of_guessing_names(
    tmp_path, monkeypatch, capsys, extra, missing
):
    vault, database = make_vault(tmp_path)
    monkeypatch.delenv("VOICE_INBOX", raising=False)
    monkeypatch.delenv("VOICE_THREADS", raising=False)
    with pytest.raises(SystemExit) as exit_info:
        invoke(monkeypatch, vault, database, *extra)
    assert exit_info.value.code == 2
    assert f"{missing} is required" in capsys.readouterr().err
    assert (vault / "Voice Inbox").is_dir() and (vault / "Voice Threads").is_dir()


def test_migration_takes_targets_from_environment(tmp_path, monkeypatch):
    vault, database = make_vault(tmp_path)
    monkeypatch.setenv("VOICE_INBOX", "Captures")
    monkeypatch.setenv("VOICE_THREADS", "Threads")
    assert invoke(monkeypatch, vault, database) == 0
    assert (vault / "Captures").is_dir() and (vault / "Threads").is_dir()
    assert not (vault / "Voice Inbox").exists()


@pytest.mark.parametrize(
    "extra, option",
    [
        (["--inbox-to", "Voice Inbox", "--threads-to", "Threads"], "--inbox-to"),
        (["--inbox-to", "Captures", "--threads-to", "Voice Threads"], "--threads-to"),
    ],
)
def test_migration_refuses_target_equal_to_source(
    tmp_path, monkeypatch, capsys, extra, option
):
    vault, database = make_vault(tmp_path)
    with pytest.raises(SystemExit) as exit_info:
        invoke(monkeypatch, vault, database, *extra)
    assert exit_info.value.code == 2
    assert f"{option} must differ from the source folder" in capsys.readouterr().err
    assert (vault / "Voice Inbox").is_dir() and (vault / "Voice Threads").is_dir()
