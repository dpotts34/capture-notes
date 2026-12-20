import hashlib
import uuid
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from voice_note_intake.config import Config
from voice_note_intake.note_action import NoteAction
from voice_note_intake.store import Job
from voice_note_intake.writer import InboxWriter, UnsafeWrite


def job(request_id=None):
    return Job(
        request_id=request_id or str(uuid.uuid4()),
        thread_id=str(uuid.uuid4()),
        sha256="a" * 64,
        original_filename="../../memo.m4a",
        stored_filename="safe.audio",
        content_type="audio/mp4",
        byte_count=42,
        spool_path="/state/spool/safe.audio",
        archive_path="2026/recording.audio",
    )


def config(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    return replace(Config.from_env(), vault_dir=vault, inbox=Path("Voice Inbox"))


def test_writer_uses_configured_capture_folders(tmp_path: Path):
    configured = replace(
        config(tmp_path), inbox=Path("Captures"), threads=Path("Threads")
    )
    item = job()
    writer = InboxWriter(configured)
    note_path = writer.write(item, NoteAction("Title", "Body", (), "Summary"))
    note = (configured.vault_dir / note_path).read_text()
    assert note_path == Path("Captures/Title.md")
    assert f'thread: "[[Threads/{item.thread_id}|Voice thread]]"' in note
    index = (configured.vault_dir / "Threads" / f"{item.thread_id}.md").read_text()
    assert "[[Captures/Title]]" in index


def test_writer_creates_safe_vault_relative_markdown(tmp_path: Path):
    item = job()
    action = NoteAction(
        "../../ Café: Plan!", "Body text", ("work", "next"), "Short summary"
    )
    relative = InboxWriter(config(tmp_path)).write(
        item, action, now=datetime(2026, 9, 3, tzinfo=UTC)
    )
    assert relative.parts[0] == "Voice Inbox"
    assert relative.name == "Café- Plan!.md"
    target = config(tmp_path).vault_dir / relative
    text = target.read_text()
    assert f'request_id: "{item.request_id}"' in text
    assert f'thread_id: "{item.thread_id}"' in text
    assert f'thread: "[[Voice Threads/{item.thread_id}|Voice thread]]"' in text
    assert "form: voice" in text
    assert 'source_filename: "memo.m4a"' in text
    assert 'source_sha256: "' + "a" * 64 + '"' in text
    assert "# ../../ Café: Plan!" in text and "Body text" in text


def test_writer_creates_chronological_thread_index(tmp_path: Path):
    configured = config(tmp_path)
    writer = InboxWriter(configured)
    thread_id = str(uuid.uuid4())
    later = replace(job(), thread_id=thread_id, created_at="2026-09-03T11:00:00+00:00")
    earlier = replace(
        job(), thread_id=thread_id, created_at="2026-09-03T10:00:00+00:00"
    )

    writer.write(later, NoteAction("Later", "Body", (), "Later summary"))
    writer.write(earlier, NoteAction("Earlier", "Body", (), "Earlier summary"))
    writer.write(earlier, NoteAction("Earlier", "Body", (), "Earlier summary"))

    index_path = configured.vault_dir / "Voice Threads" / f"{thread_id}.md"
    index = index_path.read_text()
    assert f'thread_id: "{thread_id}"' in index
    assert index.count(f"<!-- {earlier.request_id} -->") == 1
    assert index.index("[[Voice Inbox/Earlier]]") < index.index("[[Voice Inbox/Later]]")

    index_path.unlink()
    writer.ensure_thread_index(earlier)
    assert index_path.read_text() == index


def test_writer_returns_hash_of_verified_installed_bytes(tmp_path: Path):
    item = job()
    writer = InboxWriter(config(tmp_path))

    relative, digest = writer.write_verified(
        item,
        NoteAction("Title", "Body", (), "Summary"),
        now=datetime(2026, 9, 3, tzinfo=UTC),
    )

    assert (
        digest
        == hashlib.sha256((writer.config.vault_dir / relative).read_bytes()).hexdigest()
    )


@pytest.mark.parametrize("operation", ["new", "idempotent", "recovery"])
def test_writer_rejects_name_swap_at_final_file_validation(
    tmp_path: Path, monkeypatch, operation: str
):
    item = job()
    writer = InboxWriter(config(tmp_path))
    action = NoteAction("Title", "Body", (), "Summary")
    now = datetime(2026, 9, 3, tzinfo=UTC)
    persisted = None
    if operation != "new":
        relative, digest = writer.write_verified(item, action, now=now)
        persisted = replace(item, note_path=relative.as_posix(), note_sha256=digest)
    real_same_file = writer._same_file

    def swap_then_validate(directory_fd, name, file_fd):
        replacement = writer.config.vault_dir / writer.config.inbox / ".replacement"
        replacement.write_bytes(b"different bytes")
        os.replace(
            replacement.name, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd
        )
        return real_same_file(directory_fd, name, file_fd)

    monkeypatch.setattr(writer, "_same_file", swap_then_validate)

    with pytest.raises(OSError, match="note.*changed"):
        if operation == "recovery":
            writer.verify_existing(persisted)
        else:
            writer.write_verified(item, action, now=now)


def test_writer_is_exactly_once_for_request(tmp_path: Path):
    item = job()
    writer = InboxWriter(config(tmp_path))
    action = NoteAction("Title", "Body", (), "Summary")
    first = writer.write(item, action, now=datetime(2026, 9, 3, tzinfo=UTC))
    second = writer.write(item, action, now=datetime(2026, 9, 3, tzinfo=UTC))
    assert second == first
    assert len(list((config(tmp_path).vault_dir / "Voice Inbox").glob("*.md"))) == 1


def test_writer_verifies_persisted_note_path_and_request_identity(tmp_path: Path):
    item = job()
    writer = InboxWriter(config(tmp_path))
    relative, digest = writer.write_verified(
        item,
        NoteAction("Title", "Body", (), "Summary"),
        now=datetime(2026, 9, 3, tzinfo=UTC),
    )

    assert (
        writer.verify_existing(
            replace(item, note_path=relative.as_posix(), note_sha256=digest)
        )
        == relative
    )


def test_writer_rejects_appended_tamper_despite_matching_request_header(tmp_path: Path):
    item = job()
    writer = InboxWriter(config(tmp_path))
    relative, digest = writer.write_verified(
        item,
        NoteAction("Title", "Body", (), "Summary"),
        now=datetime(2026, 9, 3, tzinfo=UTC),
    )
    with (writer.config.vault_dir / relative).open("ab") as note:
        note.write(b"EXTERNAL TAMPER")

    with pytest.raises(OSError, match="integrity conflict"):
        writer.verify_existing(
            replace(item, note_path=relative.as_posix(), note_sha256=digest)
        )


def test_writer_does_not_accept_matching_note_through_symlink(tmp_path: Path):
    item = job()
    writer = InboxWriter(config(tmp_path))
    action = NoteAction("Title", "Body", (), "Summary")
    now = datetime(2026, 9, 3, tzinfo=UTC)
    relative = writer.write(item, action, now=now)
    note = writer.config.vault_dir / relative
    outside = tmp_path / "outside.md"
    note.replace(outside)
    note.symlink_to(outside)

    recovered = writer.write(item, action, now=now)

    recovered_note = writer.config.vault_dir / recovered
    assert recovered_note != note
    assert stat.S_ISREG(recovered_note.lstat().st_mode)
    assert recovered_note.read_bytes() == outside.read_bytes()


def test_writer_fails_closed_if_inbox_is_swapped_during_write(
    tmp_path: Path, monkeypatch
):
    configured = config(tmp_path)
    writer = InboxWriter(configured)
    inbox = configured.vault_dir / "Voice Inbox"
    inbox.mkdir()
    held = configured.vault_dir / "Held Inbox"
    real_inbox = writer._inbox

    def swap_after_validation(*args, **kwargs):
        result = real_inbox(*args, **kwargs)
        inbox.rename(held)
        inbox.mkdir()
        return result

    monkeypatch.setattr(writer, "_inbox", swap_after_validation)

    with pytest.raises(OSError, match="inbox.*changed"):
        writer.write(job(), NoteAction("T", "B", (), "S"))

    assert not list(inbox.glob("*.md"))


def test_writer_rejects_truncated_existing_note_with_matching_header(tmp_path: Path):
    item = job()
    writer = InboxWriter(config(tmp_path))
    inbox = config(tmp_path).vault_dir / "Voice Inbox"
    inbox.mkdir(parents=True)
    forged = inbox / "forged.md"
    truncated = f'---\nrequest_id: "{item.request_id}"\n'
    forged.write_text(truncated)

    with pytest.raises(OSError, match="conflict"):
        writer.write(
            item,
            NoteAction("Title", "Complete body", (), "Summary"),
            now=datetime(2026, 9, 3, tzinfo=UTC),
        )

    assert forged.read_text() == truncated


def test_concurrent_writers_install_exactly_one_verified_note(tmp_path: Path):
    item = job()
    writer = InboxWriter(config(tmp_path))
    barrier = __import__("threading").Barrier(8)

    def write(index):
        barrier.wait(timeout=5)
        return writer.write(
            item,
            NoteAction("Title", "Body", (), "Summary"),
            now=datetime(2026, 9, 3, tzinfo=UTC),
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        paths = list(pool.map(write, range(8)))

    notes = list((config(tmp_path).vault_dir / "Voice Inbox").glob("*.md"))
    assert len(set(paths)) == len(notes) == 1
    assert (
        notes[0]
        .read_text(encoding="utf-8")
        .startswith(f'---\nrequest_id: "{item.request_id}"\n')
    )


def test_body_mentioning_another_request_does_not_suppress_its_note(tmp_path: Path):
    first, second = job(), job()
    writer = InboxWriter(config(tmp_path))
    writer.write(
        first,
        NoteAction(
            "First",
            f'A quoted identifier: request_id: "{second.request_id}"',
            (),
            "Summary",
        ),
        now=datetime(2026, 9, 3, tzinfo=UTC),
    )

    second_path = writer.write(
        second,
        NoteAction("Second", "Own body", (), "Summary"),
        now=datetime(2026, 9, 3, tzinfo=UTC),
    )

    assert second_path.name == "Second.md"
    assert len(list((config(tmp_path).vault_dir / "Voice Inbox").glob("*.md"))) == 2


def test_writer_handles_collision_without_overwrite(tmp_path: Path):
    item = job()
    writer = InboxWriter(config(tmp_path))
    action = NoteAction("Title", "Body", (), "Summary")
    inbox = config(tmp_path).vault_dir / "Voice Inbox"
    inbox.mkdir(parents=True)
    base = inbox / "TITLE.md"
    base.write_text("unrelated")
    relative = writer.write(item, action, now=datetime(2026, 9, 3, tzinfo=UTC))
    assert relative.name == "Title (2).md"
    assert (
        writer.write(job(), action, now=datetime(2026, 9, 3, tzinfo=UTC)).name
        == "Title (3).md"
    )
    assert base.read_text() == "unrelated"


def test_writer_skips_fifo_without_waiting_for_writer(tmp_path: Path):
    writer = InboxWriter(config(tmp_path))
    inbox = writer.config.vault_dir / "Voice Inbox"
    inbox.mkdir(parents=True)
    fifo = inbox / "hostile.md"
    os.mkfifo(fifo)
    finished = __import__("threading").Event()
    result = []

    def write_note():
        try:
            result.append(
                writer.write(job(), NoteAction("Title", "Body", (), "Summary"))
            )
        finally:
            finished.set()

    thread = __import__("threading").Thread(target=write_note, daemon=True)
    thread.start()
    try:
        assert finished.wait(0.5), "writer scan blocked opening a FIFO"
        assert (writer.config.vault_dir / result[0]).is_file()
    finally:
        try:
            writer_fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            pass
        else:
            os.close(writer_fd)
        thread.join(0.5)
        fifo.unlink()
        directory_fd = os.open(inbox, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


@pytest.mark.parametrize("inbox", [Path("../outside"), Path("Nested/Inbox")])
def test_writer_rejects_unsafe_config_even_if_constructed_directly(
    tmp_path: Path, inbox: Path
):
    bad = replace(config(tmp_path), inbox=inbox)
    with pytest.raises(UnsafeWrite):
        InboxWriter(bad).write(job(), NoteAction("T", "B", (), "S"))


def test_writer_rejects_symlinked_voice_inbox(tmp_path: Path):
    configured = config(tmp_path)
    other = configured.vault_dir / "Other"
    other.mkdir()
    (configured.vault_dir / "Voice Inbox").symlink_to(other, target_is_directory=True)

    with pytest.raises(UnsafeWrite):
        InboxWriter(configured).write(job(), NoteAction("T", "B", (), "S"))
    assert list(other.iterdir()) == []


def test_writer_failure_unlinks_temp_before_directory_sync(tmp_path: Path, monkeypatch):
    writer = InboxWriter(config(tmp_path))
    inbox = config(tmp_path).vault_dir / "Voice Inbox"
    events = []
    real_unlink = os.unlink
    real_fsync = os.fsync

    def unlink(path, *args, **kwargs):
        result = real_unlink(path, *args, **kwargs)
        if str(path).startswith(".note-"):
            events.append("unlink")
        return result

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            events.append(
                "sync-absent" if not list(inbox.glob(".note-*")) else "sync-present"
            )
        return real_fsync(fd)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(
        os,
        "link",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("link failed")),
    )
    with pytest.raises(OSError, match="link failed"):
        writer.write(job(), NoteAction("T", "B", (), "S"))

    assert events == ["unlink", "sync-absent"]
