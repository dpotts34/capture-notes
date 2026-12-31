import hashlib
import os
import sqlite3
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from voice_note_intake.api import (
    CONFIG_KEY,
    PUBLISH_DELETION_KEY,
    STORE_KEY,
    _upload,
    create_api,
)
from voice_note_intake.config import Config
from voice_note_intake.spool import spool_stream
from voice_note_intake import spool as spool_module
from voice_note_intake.store import Job, JobStore


@pytest.fixture
def config(tmp_path: Path) -> Config:
    base = Config.from_env()
    return replace(
        base,
        state_dir=tmp_path / "state",
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        max_upload_bytes=8,
    )


async def post_audio(
    client: TestClient,
    data: bytes,
    request_id: str | None = None,
    filename: str = "memo.m4a",
):
    form = FormData()
    if request_id is not None:
        form.add_field("request_id", request_id)
    form.add_field("audio", data, filename=filename, content_type="audio/mp4")
    return await client.post("/v1/voice-notes", data=form)


@pytest.mark.asyncio
async def test_upload_is_durable_before_202(config: Config):
    store = JobStore(config.state_dir / "jobs.sqlite3")
    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await post_audio(client, b"12345678")
        assert response.status == 202
        payload = await response.json()
        assert "notification_nonce" not in payload
        assert "notification_summary" not in payload
        assert "note_sha256" not in payload
        assert "note_path" in payload
    job = store.get(payload["request_id"])
    assert job is not None
    assert Path(job.spool_path).read_bytes() == b"12345678"
    assert (
        job.sha256 == "ef797c8118f02dfb649607dd5d3f8c7623048c9c063d532cc95c5ed7a898a64f"
    )


@pytest.mark.asyncio
async def test_forward_rejects_both_typed_and_spoken_comments(config: Config):
    store = JobStore(config.state_dir / "jobs.sqlite3")
    form = FormData()
    form.add_field("forwarded_text", b"shared", filename="forwarded.txt")
    form.add_field("comment", b"typed comment", filename="comment.txt")
    form.add_field("comment_audio", b"audio", filename="comment.wav")
    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await client.post("/v1/voice-notes", data=form)
    assert response.status == 400
    assert store.list_jobs() == []


@pytest.mark.asyncio
async def test_forward_text_limit_rejects_without_storing(config: Config):
    config = replace(config, max_text_bytes=5)
    store = JobStore(config.state_dir / "jobs.sqlite3")
    form = FormData()
    form.add_field("forwarded_text", b"four", filename="forwarded.txt")
    form.add_field("comment", b"xy", filename="comment.txt")
    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await client.post("/v1/voice-notes", data=form)
        message = await response.text()
    assert response.status == 413
    assert "VOICE_MAX_TEXT_BYTES" in message
    assert "5-byte" in message
    assert store.list_jobs() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value,status", [(b"", 400), (b"123456789", 413)])
async def test_upload_rejects_empty_and_oversize(
    config: Config, value: bytes, status: int
):
    async with TestClient(
        TestServer(create_api(config, JobStore(config.state_dir / "jobs.sqlite3")))
    ) as client:
        response = await post_audio(client, value)
        assert response.status == status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_id",
    [
        "not-a-uuid",
        "123E4567-E89B-12D3-A456-426614174000",
        "123e4567-e89b-12d3-A456-426614174000",
        "{123e4567-e89b-12d3-a456-426614174000}",
    ],
)
async def test_upload_rejects_noncanonical_uuid(config: Config, request_id: str):
    async with TestClient(
        TestServer(create_api(config, JobStore(config.state_dir / "jobs.sqlite3")))
    ) as client:
        response = await post_audio(client, b"abc", request_id)
        assert response.status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["request_id", "thread_id"])
@pytest.mark.parametrize("padding", [" ", "\t", "\n"])
async def test_upload_rejects_whitespace_around_uuid(
    config: Config, field: str, padding: str
):
    canonical = "123e4567-e89b-12d3-a456-426614174000"
    form = FormData()
    form.add_field(field, f"{padding}{canonical}{padding}")
    form.add_field("audio", b"abc", filename="memo.m4a", content_type="audio/mp4")
    async with TestClient(
        TestServer(create_api(config, JobStore(config.state_dir / "jobs.sqlite3")))
    ) as client:
        assert (await client.post("/v1/voice-notes", data=form)).status == 400


@pytest.mark.asyncio
async def test_upload_accepts_canonical_uuid(config: Config):
    request_id = "123e4567-e89b-12d3-a456-426614174000"
    thread_id = "123e4567-e89b-12d3-a456-426614174001"
    form = FormData()
    form.add_field("request_id", request_id)
    form.add_field("thread_id", thread_id)
    form.add_field("audio", b"abc", filename="memo.m4a", content_type="audio/mp4")
    async with TestClient(
        TestServer(create_api(config, JobStore(config.state_dir / "jobs.sqlite3")))
    ) as client:
        response = await client.post("/v1/voice-notes", data=form)
        assert response.status == 202
        payload = await response.json()
        assert payload["request_id"] == request_id
        assert payload["thread_id"] == thread_id
        assert payload["form"] == "voice"


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_id", ["", "   "])
async def test_upload_rejects_explicit_blank_thread_id(config: Config, thread_id: str):
    form = FormData()
    form.add_field("thread_id", thread_id)
    form.add_field("audio", b"abc", filename="memo.m4a", content_type="audio/mp4")
    async with TestClient(
        TestServer(create_api(config, JobStore(config.state_dir / "jobs.sqlite3")))
    ) as client:
        assert (await client.post("/v1/voice-notes", data=form)).status == 400


@pytest.mark.asyncio
async def test_upload_defaults_absent_thread_id_to_request_id(config: Config):
    async with TestClient(
        TestServer(create_api(config, JobStore(config.state_dir / "jobs.sqlite3")))
    ) as client:
        response = await post_audio(client, b"abc")
        payload = await response.json()
    assert response.status == 202
    assert payload["thread_id"] == payload["request_id"]


@pytest.mark.asyncio
async def test_filename_cannot_escape_spool(config: Config):
    store = JobStore(config.state_dir / "jobs.sqlite3")
    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await post_audio(client, b"abc", filename="../../owned")
        job = store.get((await response.json())["request_id"])
    assert Path(job.spool_path).parent == config.state_dir / "spool"
    assert not (config.state_dir.parent / "owned").exists()


@pytest.mark.asyncio
async def test_retry_returns_existing_without_rewrite(config: Config):
    request_id = str(uuid.uuid4())
    store = JobStore(config.state_dir / "jobs.sqlite3")
    async with TestClient(TestServer(create_api(config, store))) as client:
        first = await post_audio(client, b"first", request_id)
        job = store.get(request_id)
        stat = os.stat(job.spool_path)
        second = await post_audio(client, b"second", request_id)
        assert first.status == second.status == 202
        assert (await second.json())["idempotent"] is True
    assert Path(job.spool_path).read_bytes() == b"first"
    assert os.stat(job.spool_path).st_ino == stat.st_ino
    assert len(store.list_jobs()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "corrupt"])
async def test_retry_rejects_missing_or_corrupt_authoritative_spool(
    config: Config, damage: str
):
    request_id = str(uuid.uuid4())
    store = JobStore(config.state_dir / "jobs.sqlite3")
    async with TestClient(TestServer(create_api(config, store))) as client:
        first = await post_audio(client, b"first", request_id)
        spool = Path(store.get(request_id).spool_path)
        if damage == "missing":
            spool.unlink()
        else:
            spool.write_bytes(b"corrupt")

        retry = await post_audio(client, b"first", request_id)

    assert first.status == 202
    assert retry.status == 409
    assert len(store.list_jobs()) == 1
    assert (
        not spool.exists() if damage == "missing" else spool.read_bytes() == b"corrupt"
    )


@pytest.mark.asyncio
async def test_concurrent_apps_same_id_keep_winning_row_and_spool_consistent(
    config: Config,
):
    request_id = str(uuid.uuid4())
    barrier = __import__("threading").Barrier(2)
    calls = []

    class ConcurrentStore(JobStore):
        def install_spool_and_create(self, job, incoming, final):
            calls.append(job.request_id)
            barrier.wait(timeout=5)
            return super().install_spool_and_create(job, incoming, final)

    first_store = ConcurrentStore(config.state_dir / "jobs.sqlite3")
    second_store = ConcurrentStore(config.state_dir / "jobs.sqlite3")
    async with (
        TestClient(TestServer(create_api(config, first_store))) as first_client,
        TestClient(TestServer(create_api(config, second_store))) as second_client,
    ):
        responses = await __import__("asyncio").gather(
            post_audio(first_client, b"first", request_id),
            post_audio(second_client, b"other", request_id),
        )
        assert [response.status for response in responses] == [202, 202]

    saved = JobStore(config.state_dir / "jobs.sqlite3").get(request_id)
    final = Path(saved.spool_path).read_bytes()
    assert len(first_store.list_jobs()) == 1
    assert calls == [request_id, request_id]
    assert saved.byte_count == len(final)
    assert saved.sha256 == __import__("hashlib").sha256(final).hexdigest()
    assert final in {b"first", b"other"}


@pytest.mark.asyncio
async def test_fields_may_follow_audio(config: Config):
    request_id = str(uuid.uuid4())
    store = JobStore(config.state_dir / "jobs.sqlite3")
    form = FormData()
    form.add_field("audio", b"abc", filename="memo.m4a", content_type="audio/mp4")
    form.add_field("request_id", request_id)
    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await client.post("/v1/voice-notes", data=form)
        assert response.status == 202
        assert (await response.json())["request_id"] == request_id
    assert store.get(request_id) is not None


@pytest.mark.asyncio
async def test_job_lookup_validates_uuid(config: Config):
    async with TestClient(
        TestServer(create_api(config, JobStore(config.state_dir / "jobs.sqlite3")))
    ) as client:
        assert (await client.get("/v1/jobs/nope")).status == 400
        assert (await client.get(f"/v1/jobs/{uuid.uuid4()}")).status == 404


@pytest.mark.asyncio
async def test_recent_threads_groups_by_thread_and_honors_limit(config: Config):
    store = JobStore(config.state_dir / "jobs.sqlite3")
    first_thread = str(uuid.uuid4())
    second_thread = str(uuid.uuid4())

    def add(request_id: str, thread_id: str, created_at: str, summary: str):
        store.create_or_get(
            Job(
                request_id=request_id,
                thread_id=thread_id,
                sha256="a" * 64,
                original_filename="memo.m4a",
                stored_filename=f"{request_id}.audio",
                content_type="audio/mp4",
                byte_count=3,
                spool_path=str(config.state_dir / "spool" / f"{request_id}.audio"),
                status="completed",
                created_at=created_at,
                updated_at=created_at,
                notification_summary=summary,
            )
        )

    add(str(uuid.uuid4()), first_thread, "2026-09-09T01:00:00+00:00", "older note")
    add(str(uuid.uuid4()), second_thread, "2026-09-09T02:00:00+00:00", "other thread")
    latest_request = str(uuid.uuid4())
    add(latest_request, first_thread, "2026-09-09T03:00:00+00:00", "latest note")

    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await client.get("/v1/threads?limit=1")
        payload = await response.json()

    assert response.status == 200
    assert payload == {
        "threads": [
            {
                "thread_id": first_thread,
                "latest_request_id": latest_request,
                "recording_count": 2,
                "latest_status": "completed",
                "updated_at": "2026-09-09T03:00:00+00:00",
                "preview": "latest note",
            }
        ]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["nope", "0", "21"])
async def test_recent_threads_rejects_invalid_limit(config: Config, limit: str):
    async with TestClient(
        TestServer(create_api(config, JobStore(config.state_dir / "jobs.sqlite3")))
    ) as client:
        response = await client.get(f"/v1/threads?limit={limit}")
    assert response.status == 400


@pytest.mark.asyncio
async def test_multipart_failure_after_audio_durably_removes_private_incoming_spool(
    config: Config, monkeypatch
):
    class AudioPart:
        name = "audio"
        filename = "memo.m4a"
        headers = {"Content-Type": "audio/mp4"}
        sent = False

        async def read_chunk(self, _size):
            if self.sent:
                return b""
            self.sent = True
            return b"voice"

    class BrokenReader:
        calls = 0

        async def next(self):
            self.calls += 1
            if self.calls == 1:
                return AudioPart()
            raise RuntimeError("malformed later part")

    class Request:
        content_type = "multipart/form-data"
        app = {
            CONFIG_KEY: config,
            STORE_KEY: JobStore(config.state_dir / "jobs.sqlite3"),
        }

        async def multipart(self):
            return BrokenReader()

    events = []
    real_unlink = Path.unlink
    real_sync = spool_module._fsync_directory

    def unlink(path, *args, **kwargs):
        if path.name.startswith(".incoming-"):
            events.append("unlink")
        return real_unlink(path, *args, **kwargs)

    def sync(directory):
        events.append(
            "sync-present" if list(directory.glob(".incoming-*")) else "sync-absent"
        )
        real_sync(directory)

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(spool_module, "_fsync_directory", sync)

    with pytest.raises(RuntimeError, match="malformed later part"):
        await _upload(Request())
    assert list((config.state_dir / "spool").glob(".incoming-*")) == []
    assert events == ["unlink", "sync-absent"]


@pytest.mark.asyncio
async def test_spool_removes_renamed_file_when_directory_fsync_fails(
    tmp_path: Path, monkeypatch
):
    async def chunks():
        yield b"voice"

    real_fsync = os.fsync
    calls = 0

    def fail_second_fsync(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("directory fsync failed")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_second_fsync)
    with pytest.raises(OSError, match="directory fsync failed"):
        await spool_stream(chunks(), tmp_path, "final.audio", 100)

    assert not (tmp_path / "final.audio").exists()
    assert calls == 3


@pytest.mark.asyncio
async def test_oversize_spool_durably_removes_temporary_file(
    tmp_path: Path, monkeypatch
):
    async def chunks():
        yield b"too large"

    events = []
    real_unlink = os.unlink
    real_fsync = os.fsync

    def unlink(path, *args, **kwargs):
        result = real_unlink(path, *args, **kwargs)
        if str(path).startswith(".upload-"):
            events.append("unlink")
        return result

    def fsync(fd):
        if events:
            events.append(
                "sync-absent"
                if not list(tmp_path.glob(".upload-*"))
                else "sync-present"
            )
        real_fsync(fd)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(spool_module.UploadTooLarge):
        await spool_stream(chunks(), tmp_path, "final.audio", 1)

    assert events == ["unlink", "sync-absent"]


async def post_with_headers(client: TestClient, headers: dict[str, str]):
    form = FormData()
    form.add_field("audio", b"1234", filename="memo.m4a", content_type="audio/mp4")
    return await client.post("/v1/voice-notes", data=form, headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://attacker.example"},
        {"Origin": "http://127.0.0.1:1"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://attacker.example", "Sec-Fetch-Site": "same-origin"},
    ],
)
async def test_cross_origin_writes_are_refused_without_storing(
    config: Config, headers: dict[str, str]
):
    store = JobStore(config.state_dir / "jobs.sqlite3")
    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await post_with_headers(client, headers)
    assert response.status == 403
    assert store.list_jobs() == []


@pytest.mark.asyncio
async def test_same_origin_and_headerless_writes_are_accepted(config: Config):
    store = JobStore(config.state_dir / "jobs.sqlite3")
    config = replace(config, capture_app_url="https://notes.example.invalid")
    async with TestClient(TestServer(create_api(config, store))) as client:
        origin = f"http://{client.server.host}:{client.server.port}"
        for headers in (
            {},
            {"Origin": origin, "Sec-Fetch-Site": "same-origin"},
            {"Origin": "https://notes.example.invalid"},
        ):
            response = await post_with_headers(client, headers)
            assert response.status == 202, headers
        # Reads are not restricted by the guard.
        response = await client.get(
            "/v1/threads", headers={"Origin": "https://attacker.example"}
        )
        assert response.status == 200


@pytest.mark.asyncio
async def test_lists_captures_from_every_client_newest_first(config: Config):
    store = JobStore(config.state_dir / "jobs.sqlite3")
    transcript = config.state_dir / "heard.txt"
    transcript.write_text("w" * 500, encoding="utf-8")

    def add(minute: int, **details) -> str:
        request_id = str(uuid.uuid4())
        at = f"2026-09-09T01:{minute:02}:00+00:00"
        store.create_or_get(
            Job(
                request_id=request_id,
                thread_id=request_id,
                sha256="a" * 64,
                original_filename="memo.m4a",
                stored_filename="",
                content_type="audio/mp4",
                byte_count=3,
                spool_path="",
                created_at=at,
                updated_at=at,
                **details,
            )
        )
        return request_id

    add(0, form="typed", text="beyond the limit")
    unheard = add(1)
    link = add(2, form="forwarded", forwarded_text="https://example.invalid")
    commented = add(3, form="forwarded", forwarded_text="shared", comment="my words")
    spoken = add(4, transcript_path=str(transcript), status="completed")

    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await client.get("/v1/jobs?limit=4")
        payload = await response.json()
        rejected = [
            (await client.get(f"/v1/jobs?limit={limit}")).status
            for limit in ("nope", "0", "201")
        ]

    assert [(job["request_id"], job["preview"]) for job in payload["jobs"]] == [
        (spoken, "w" * 240),
        (commented, "my words"),
        (link, "https://example.invalid"),
        (unheard, None),
    ]
    assert payload["jobs"][0] == {
        "request_id": spoken,
        "form": "voice",
        "status": "completed",
        "note_path": None,
        "created_at": "2026-09-09T01:04:00+00:00",
        "updated_at": "2026-09-09T01:04:00+00:00",
        "preview": "w" * 240,
    }
    assert rejected == [400, 400, 400]


@pytest.mark.asyncio
async def test_search_finds_every_word_and_shows_where(config: Config):
    store = JobStore(config.state_dir / "jobs.sqlite3")
    transcript = config.state_dir / "heard.txt"
    transcript.write_text("so " * 200 + "Buy a RAIN barrel.", encoding="utf-8")

    def add(minute: int, **details) -> str:
        request_id = str(uuid.uuid4())
        at = f"2026-09-09T01:{minute:02}:00+00:00"
        store.create_or_get(
            Job(
                request_id=request_id,
                thread_id=request_id,
                sha256="a" * 64,
                original_filename="",
                stored_filename="",
                content_type="",
                byte_count=0,
                spool_path="",
                created_at=at,
                updated_at=at,
                **details,
            )
        )
        return request_id

    spoken = add(0, transcript_path=str(transcript))
    titled = add(1, form="typed", text="For the shed.", note_path="Captures/Rain barrel.md")
    add(2, form="typed", text="A barrel of apples.")

    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await client.get("/v1/jobs", params={"q": " barrel  rain ", "limit": 5})
        found = (await response.json())["jobs"]
        nothing = await (await client.get("/v1/jobs?q=pears")).json()

    assert [job["request_id"] for job in found] == [titled, spoken]
    assert found[0]["preview"] == "For the shed."
    assert found[1]["preview"].startswith("…")
    assert found[1]["preview"].endswith("Buy a RAIN barrel.")
    assert nothing == {"jobs": []}


def finished_capture(config: Config, store: JobStore, **details) -> Job:
    """A recording that became a note, with every file it leaves behind."""
    request_id = str(uuid.uuid4())
    for folder in ("spool", "transcripts", "proposal-comments"):
        (config.state_dir / folder).mkdir(parents=True, exist_ok=True, mode=0o700)
    for folder in (config.archive_dir, config.vault_dir / "Captures"):
        folder.mkdir(parents=True, exist_ok=True)
    name = f"{request_id}.audio"
    heard = config.state_dir / "transcripts" / f"{request_id}.txt"
    for path in (config.state_dir / "spool" / name, config.archive_dir / name):
        path.write_bytes(b"sound")
    for path in (heard, heard.with_suffix(".clean.txt")):
        path.write_text("Heard.", encoding="utf-8")
    thread_id = details.pop("thread_id", request_id)
    note = config.vault_dir / "Captures" / f"Note {request_id}.md"
    note.write_text(
        f'---\nrequest_id: "{request_id}"\nthread_id: "{thread_id}"\n'
        'created_at: "2026-09-09T01:00:00+00:00"\n---\n\n# Note\n\n> Summary.\n',
        encoding="utf-8",
    )
    job = Job(
        request_id=request_id,
        thread_id=thread_id,
        sha256=hashlib.sha256(b"sound").hexdigest(),
        original_filename="memo.m4a",
        stored_filename=name,
        content_type="audio/mp4",
        byte_count=5,
        spool_path=str(config.state_dir / "spool" / name),
        archive_path=str(config.archive_dir / name),
        transcript_path=str(heard),
        note_path=f"Captures/{note.name}",
        note_sha256="b" * 64,
        **{"status": "completed", **details},
    )
    return store.create_or_get(job)[0]


def traces(config: Config, request_id: str) -> list[str]:
    """Files that carry the capture's ID in their name."""
    roots = (config.state_dir, config.archive_dir, config.vault_dir)
    return sorted(
        path.relative_to(root).parent.as_posix() + "/" + path.name.replace(request_id, "")
        for root in roots
        for path in root.rglob(f"*{request_id}*")
    )


@pytest.fixture
def deletion_config(config: Config) -> Config:
    config.vault_dir.mkdir()
    return replace(
        config, inbox=Path("Captures"), threads=Path("Threads"), require_nfs_mount=False
    )


@pytest.mark.asyncio
async def test_delete_removes_the_capture_and_keeps_its_note(deletion_config: Config):
    config = deletion_config
    store = JobStore(config.state_dir / "jobs.sqlite3")
    job = finished_capture(config, store)
    other = finished_capture(config, store)
    for request_id in (job.request_id, other.request_id):
        (proposal,) = store.create_proposals(
            request_id, [{"kind": "research_note", "reason": "Why", "content": "What"}]
        )
        audio = config.state_dir / "proposal-comments" / f"{request_id}.audio"
        audio.write_bytes(b"spoken")
        store.decide_proposal(
            proposal["proposal_id"],
            "skipped",
            comment="No.",
            comment_type="spoken",
            audio_path=str(audio),
        )
    before = traces(config, other.request_id)

    async with TestClient(TestServer(create_api(config, store))) as client:
        response = await client.delete(f"/v1/jobs/{job.request_id}")
        assert (response.status, await response.json()) == (200, {"note_deleted": False})
        assert (await client.delete(f"/v1/jobs/{job.request_id}")).status == 404
        assert (await client.delete("/v1/jobs/nope")).status == 400
        # Without a sync that publishes deletions, the note cannot go.
        refused = await client.delete(f"/v1/jobs/{other.request_id}?note=true")
        assert refused.status == 409

    assert traces(config, job.request_id) == ["Captures/Note .md"]
    assert traces(config, other.request_id) == before
    assert len(before) == 6
    assert [item.request_id for item in store.list_jobs()] == [other.request_id]
    with sqlite3.connect(store.path) as db:
        for table in ("proposals", "proposal_comments"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (1,)


@pytest.mark.asyncio
async def test_delete_can_take_the_note_and_its_thread_line(deletion_config: Config):
    config = deletion_config
    store = JobStore(config.state_dir / "jobs.sqlite3")
    thread_id = str(uuid.uuid4())
    first = finished_capture(config, store, thread_id=thread_id)
    second = finished_capture(config, store, thread_id=thread_id)
    index = config.vault_dir / "Threads" / f"{thread_id}.md"
    published = []
    app = create_api(config, store)
    app[PUBLISH_DELETION_KEY] = lambda: published.append(True)

    async with TestClient(TestServer(app)) as client:
        response = await client.delete(f"/v1/jobs/{first.request_id}?note=true")
        assert await response.json() == {"note_deleted": True}
        assert traces(config, first.request_id) == []
        assert second.request_id in index.read_text(encoding="utf-8")
        assert first.request_id not in index.read_text(encoding="utf-8")

        # A note the owner already removed is no obstacle.
        (config.vault_dir / second.note_path).unlink()
        response = await client.delete(f"/v1/jobs/{second.request_id}?note=true")
        assert await response.json() == {"note_deleted": False}
    assert published == [True]

    third = finished_capture(config, store, thread_id=thread_id)
    async with TestClient(TestServer(app)) as client:
        await client.delete(f"/v1/jobs/{third.request_id}?note=true")
    assert not index.exists()


@pytest.mark.asyncio
async def test_delete_waits_for_work_and_survives_a_missing_archive(
    deletion_config: Config, monkeypatch
):
    config = deletion_config
    store = JobStore(config.state_dir / "jobs.sqlite3")
    working = finished_capture(config, store, status="formatting")
    proposing = finished_capture(config, store)
    assert store.claim_proposer_run(proposing.request_id)
    stranded = finished_capture(config, store)
    assert store.claim_proposer_run(stranded.request_id)
    with sqlite3.connect(store.path) as db:
        db.execute(
            "UPDATE proposer_runs SET updated_at = '2026-01-01' WHERE request_id = ?",
            (stranded.request_id,),
        )

    async with TestClient(TestServer(create_api(config, store))) as client:
        for job in (working, proposing):
            before = traces(config, job.request_id)
            assert (await client.delete(f"/v1/jobs/{job.request_id}")).status == 409
            assert traces(config, job.request_id) == before

        before = traces(config, stranded.request_id)
        with monkeypatch.context() as patch:
            patch.setattr(
                "voice_note_intake.api.archive_available", lambda *_: (False, {})
            )
            response = await client.delete(f"/v1/jobs/{stranded.request_id}")
            assert response.status == 503
        assert traces(config, stranded.request_id) == before
        assert store.get(stranded.request_id) is not None
        # A restart cut its proposer off long ago, so nothing is in the way now.
        assert (await client.delete(f"/v1/jobs/{stranded.request_id}")).status == 200
