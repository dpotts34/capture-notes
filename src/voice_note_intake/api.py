from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from dataclasses import asdict
from pathlib import Path, PurePath
from urllib.parse import urlsplit

from aiohttp import web

from .config import Config
from .mounts import archive_available
from .spool import EmptyUpload, UploadTooLarge, durable_unlink, spool_stream
from .store import CaptureBusy, Job, JobStore, SpoolIntegrityError
from .writer import InboxWriter

CONFIG_KEY = web.AppKey("config", Config)
STORE_KEY = web.AppKey("store", JobStore)
WAKE_KEY = web.AppKey("wake_worker", object)
# Publishes a deleted note; None when the configured sync refuses deletions.
PUBLISH_DELETION_KEY = web.AppKey("publish_deletion", object)

log = logging.getLogger(__name__)


def _uuid(value: str | None, *, generate: bool = False) -> str:
    if value is None and generate:
        return str(uuid.uuid4())
    if value is None:
        raise ValueError("missing UUID")
    parsed = uuid.UUID(value)
    if str(parsed) != value:
        raise ValueError("UUID must use canonical form")
    return value


def _job_json(job: Job, idempotent: bool = False) -> dict:
    data = asdict(job)
    data.pop("notification_nonce")
    data.pop("notification_summary")
    data.pop("note_sha256")
    data["idempotent"] = idempotent
    return data


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


@web.middleware
async def reject_cross_origin_writes(request: web.Request, handler):
    """Stop other websites from posting to the intake through a visitor's browser.

    Browsers always send Origin (and Sec-Fetch-Site) on cross-site form posts.
    Clients that send neither, such as curl or iOS Shortcuts, are unaffected.
    """
    if request.method not in SAFE_METHODS:
        origin = request.headers.get("Origin")
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            raise web.HTTPForbidden(text="cross-site requests are not allowed")
        if origin is not None:
            allowed = {request.host.lower()}
            allowed.add(
                urlsplit(request.app[CONFIG_KEY].capture_app_url).netloc.lower()
            )
            if origin == "null" or urlsplit(origin).netloc.lower() not in allowed:
                raise web.HTTPForbidden(text="cross-origin requests are not allowed")
    return await handler(request)


def create_api(config: Config, store: JobStore) -> web.Application:
    app = web.Application(
        client_max_size=config.max_upload_bytes + config.max_text_bytes + 1024 * 1024,
        middlewares=[reject_cross_origin_writes],
    )
    app[CONFIG_KEY] = config
    app[STORE_KEY] = store

    app.router.add_post("/v1/voice-notes", _upload)
    app.router.add_get("/v1/threads", _get_threads)
    app.router.add_get("/v1/jobs", _get_jobs)
    app.router.add_get("/v1/jobs/{request_id}", _get_job)
    app.router.add_delete("/v1/jobs/{request_id}", _delete_job)
    app.router.add_post("/v1/jobs/{request_id}/retry", _retry_job)
    return app


async def _upload(request: web.Request) -> web.Response:
    if not request.content_type.startswith("multipart/"):
        raise web.HTTPBadRequest(text="multipart form required")
    config = request.app[CONFIG_KEY]
    store = request.app[STORE_KEY]
    reader = await request.multipart()
    request_id: str | None = None
    thread_id: str | None = None
    audio = None
    audio_field: str | None = None
    typed_text: str | None = None
    forwarded_text: str | None = None
    comment: str | None = None
    text_parts: set[str] = set()
    text_bytes = 0
    spooled = None
    supplied_filename = "recording"
    content_type = "application/octet-stream"
    try:
        while part := await reader.next():
            if part.name == "request_id":
                request_id = await part.text()
            elif part.name == "thread_id":
                thread_id = await part.text()
            elif part.name in {"text", "forwarded_text", "comment"}:
                if part.name in text_parts:
                    raise web.HTTPBadRequest(
                        text=f"{part.name} field may only be sent once"
                    )
                text_parts.add(part.name)
                raw_text = await part.read(decode=False)
                try:
                    decoded = raw_text.decode("utf-8")
                except UnicodeDecodeError:
                    raise web.HTTPBadRequest(text=f"{part.name} field must be UTF-8")
                if part.name in {"text", "forwarded_text"} and not raw_text:
                    raise web.HTTPBadRequest(text=f"{part.name} field is empty")
                if part.name == "text" and typed_text is None:
                    typed_text = decoded
                    text_bytes += len(raw_text)
                elif part.name == "forwarded_text" and forwarded_text is None:
                    forwarded_text = decoded
                    text_bytes += len(raw_text)
                elif part.name == "comment" and comment is None:
                    comment = decoded or None
                    text_bytes += len(raw_text)
            elif part.name in {"audio", "comment_audio"}:
                if audio is not None:
                    raise web.HTTPBadRequest(text="only one audio field may be sent")
                audio = part
                audio_field = part.name
                supplied_filename = PurePath(
                    (part.filename or "recording").replace("\\", "/")
                ).name[:255]
                content_type = part.headers.get(
                    "Content-Type", "application/octet-stream"
                )[:255]

                async def chunks():
                    while chunk := await part.read_chunk(64 * 1024):
                        yield chunk

                try:
                    spooled = await spool_stream(
                        chunks(),
                        config.state_dir / "spool",
                        f".incoming-{uuid.uuid4()}.audio",
                        config.max_upload_bytes,
                    )
                except EmptyUpload:
                    raise web.HTTPBadRequest(text="audio is empty")
                except UploadTooLarge:
                    raise web.HTTPRequestEntityTooLarge(
                        max_size=config.max_upload_bytes,
                        actual_size=config.max_upload_bytes + 1,
                    )
    except BaseException:
        if spooled:
            durable_unlink(spooled.path)
        raise
    try:
        request_id = _uuid(request_id, generate=True)
        thread_id = _uuid(request_id if thread_id is None else thread_id)
    except (ValueError, AttributeError):
        if spooled:
            durable_unlink(spooled.path)
        raise web.HTTPBadRequest(
            text="request_id and thread_id must be canonical UUIDs"
        )
    voice_audio = audio is not None and audio_field == "audio"
    forms = sum((voice_audio, typed_text is not None, forwarded_text is not None))
    invalid_comment_audio = audio_field == "comment_audio" and (
        forwarded_text is None or "comment" in text_parts
    )
    invalid_comment_text = "comment" in text_parts and forwarded_text is None
    invalid_voice_audio = audio_field == "audio" and (
        forwarded_text is not None or typed_text is not None
    )
    if (
        forms != 1
        or invalid_comment_audio
        or invalid_comment_text
        or invalid_voice_audio
    ):
        if spooled:
            durable_unlink(spooled.path)
        raise web.HTTPBadRequest(
            text="provide exactly one of audio, text, or forwarded_text (comment requires forwarded_text)"
        )
    if text_bytes > config.max_text_bytes:
        if spooled:
            durable_unlink(spooled.path)
        raise web.HTTPRequestEntityTooLarge(
            max_size=config.max_text_bytes,
            actual_size=text_bytes,
            text=f"text exceeds the {config.max_text_bytes}-byte VOICE_MAX_TEXT_BYTES limit",
        )
    if typed_text is not None:
        encoded_text = typed_text.encode("utf-8")
        job = Job(
            request_id=request_id,
            thread_id=thread_id,
            sha256=hashlib.sha256(encoded_text).hexdigest(),
            original_filename="typed-note",
            stored_filename="",
            content_type="text/plain; charset=utf-8",
            byte_count=len(encoded_text),
            spool_path="",
            form="typed",
            text=typed_text,
        )
        saved, created = await asyncio.to_thread(store.create_or_get, job)
    elif forwarded_text is not None and audio_field == "comment_audio":
        final = config.state_dir / "spool" / f"{request_id}.audio"
        job = Job(
            request_id=request_id,
            thread_id=thread_id,
            sha256=spooled.sha256,
            original_filename=supplied_filename,
            stored_filename=final.name,
            content_type=content_type,
            byte_count=spooled.byte_count,
            spool_path=str(final),
            form="forwarded",
            forwarded_text=forwarded_text,
            comment_audio=True,
        )
        try:
            try:
                saved, created = await asyncio.to_thread(
                    store.install_spool_and_create, job, spooled.path, final
                )
            except SpoolIntegrityError as error:
                raise web.HTTPConflict(text=str(error))
        finally:
            durable_unlink(spooled.path)
    elif forwarded_text is not None:
        digest = hashlib.sha256()
        digest.update(b"forwarded_text\\0")
        digest.update(forwarded_text.encode("utf-8"))
        digest.update(b"\\0comment\\0")
        digest.update((comment or "").encode("utf-8"))
        job = Job(
            request_id=request_id,
            thread_id=thread_id,
            sha256=digest.hexdigest(),
            original_filename="forwarded-text",
            stored_filename="",
            content_type="text/plain; charset=utf-8",
            byte_count=text_bytes,
            spool_path="",
            form="forwarded",
            forwarded_text=forwarded_text,
            comment=comment,
        )
        saved, created = await asyncio.to_thread(store.create_or_get, job)
    else:
        final = config.state_dir / "spool" / f"{request_id}.audio"
        job = Job(
            request_id=request_id,
            thread_id=thread_id,
            sha256=spooled.sha256,
            original_filename=supplied_filename,
            stored_filename=final.name,
            content_type=content_type,
            byte_count=spooled.byte_count,
            spool_path=str(final),
            form="voice",
        )
        try:
            try:
                saved, created = await asyncio.to_thread(
                    store.install_spool_and_create, job, spooled.path, final
                )
            except SpoolIntegrityError as error:
                raise web.HTTPConflict(text=str(error))
        finally:
            durable_unlink(spooled.path)
    if created and (wake := request.app.get(WAKE_KEY)):
        wake()
    return web.json_response(_job_json(saved, not created), status=202)


PREVIEW_CHARACTERS = 240
PREVIEW_LEAD = 30


async def _get_jobs(request: web.Request) -> web.Response:
    """The latest captures from every client, newest first, each with a short preview.

    With ``q``, only those containing every word of it, previewed where it is found.
    """
    limit = _limit(request, default=50, most=200)
    words = request.query.get("q", "").casefold().split()
    store = request.app[STORE_KEY]

    def recent() -> list[dict]:
        jobs = store.recent_jobs(None if words else limit)
        if words:
            jobs = [job for job in jobs if _contains(job, words)][:limit]
        return [
            {
                "request_id": job.request_id,
                "form": job.form,
                "status": job.status,
                "note_path": job.note_path,
                "created_at": job.created_at,
                "updated_at": job.updated_at,
                "preview": _preview(job, words),
            }
            for job in jobs
        ]

    return web.json_response({"jobs": await asyncio.to_thread(recent)})


def _texts(job: Job) -> list[str]:
    """What was captured, the owner's own words first."""
    texts = (job.text, job.comment, _transcript(job), job.forwarded_text)
    return [text for text in texts if text]


def _contains(job: Job, words: list[str]) -> bool:
    title = PurePath(job.note_path).stem if job.note_path else ""
    found = "\n".join([*_texts(job), title, job.source_title or ""]).casefold()
    return all(word in found for word in words)


def _preview(job: Job, words: list[str]) -> str | None:
    """How the capture starts, or the part around the first word searched for."""
    texts = _texts(job)
    if not texts:
        return None
    if words:
        for text in texts:
            at = text.casefold().find(words[0])
            if at > PREVIEW_LEAD * 2:
                start = at - PREVIEW_LEAD
                return "…" + text[start : start + PREVIEW_CHARACTERS]
            if at >= 0:
                return text[:PREVIEW_CHARACTERS]
    return texts[0][:PREVIEW_CHARACTERS]


async def _get_job(request: web.Request) -> web.Response:
    try:
        request_id = _uuid(request.match_info["request_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="invalid request ID")
    job = request.app[STORE_KEY].get(request_id)
    if job is None:
        raise web.HTTPNotFound()
    data = _job_json(job)
    data["transcript"] = await asyncio.to_thread(_transcript, job)
    return web.json_response(data)


def _transcript(job: Job) -> str | None:
    """What was said in the recording: cleaned up once that has run, else as heard."""
    if not job.transcript_path:
        return None
    heard = Path(job.transcript_path)
    for path in (heard.with_suffix(".clean.txt"), heard):
        try:
            if text := path.read_text(encoding="utf-8").strip():
                return text
        except (OSError, UnicodeDecodeError):
            continue
    return None


async def _retry_job(request: web.Request) -> web.Response:
    try:
        request_id = _uuid(request.match_info["request_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="invalid request ID")
    store = request.app[STORE_KEY]
    job = store.get(request_id)
    if job is None:
        raise web.HTTPNotFound()
    if job.status != "failed":
        raise web.HTTPConflict(text="only failed captures can be retried")
    writer = InboxWriter(request.app[CONFIG_KEY])
    try:
        note_sha256 = await asyncio.to_thread(writer.current_note_sha256, job)
    except (OSError, ValueError) as error:
        raise web.HTTPServiceUnavailable(
            text="the saved note could not be read"
        ) from error
    retried = await asyncio.to_thread(store.retry_failed, request_id, note_sha256)
    if retried is None:
        raise web.HTTPConflict(text="only failed captures can be retried")
    if wake := request.app.get(WAKE_KEY):
        wake()
    return web.json_response(_job_json(retried), status=202)


async def _delete_job(request: web.Request) -> web.Response:
    """Delete a finished capture; ``?note=true`` deletes its note from the vault too."""
    try:
        request_id = _uuid(request.match_info["request_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="invalid request ID")
    config = request.app[CONFIG_KEY]
    publish = request.app.get(PUBLISH_DELETION_KEY)
    with_note = request.query.get("note") == "true"
    if with_note and publish is None:
        raise web.HTTPConflict(text="the vault sync does not publish deleted notes")
    note_deleted = False

    def remove_files(job: Job, comment_audio: list[Path]) -> None:
        nonlocal note_deleted
        # Without its mount the archive looks empty, and the recording would be left behind.
        if job.archive_path and not job.archive_deleted_at:
            if not archive_available(config.archive_dir, config.require_nfs_mount)[0]:
                raise OSError("archive root is unavailable")
        if with_note:
            note_deleted = InboxWriter(config).delete_note(job)
        files = [*comment_audio]
        if job.spool_path:
            files.append(Path(job.spool_path))
        if job.transcript_path:
            heard = Path(job.transcript_path)
            files += [heard, heard.with_suffix(".clean.txt")]
        for path in files:
            durable_unlink(path)

    try:
        deleted = await asyncio.to_thread(
            request.app[STORE_KEY].delete_capture,
            request_id,
            config.archive_dir,
            remove_files,
        )
    except CaptureBusy as error:
        raise web.HTTPConflict(text=str(error)) from error
    except (OSError, ValueError) as error:
        log.exception("could not delete capture %s", request_id)
        raise web.HTTPServiceUnavailable(
            text="the capture could not be deleted"
        ) from error
    if not deleted:
        raise web.HTTPNotFound()
    if note_deleted:
        publish()
    return web.json_response({"note_deleted": note_deleted})


def _limit(request: web.Request, *, default: int, most: int) -> int:
    try:
        limit = int(request.query.get("limit", default))
    except ValueError:
        limit = 0
    if not 1 <= limit <= most:
        raise web.HTTPBadRequest(text=f"limit must be an integer from 1 to {most}")
    return limit


async def _get_threads(request: web.Request) -> web.Response:
    limit = _limit(request, default=10, most=20)
    return web.json_response({"threads": request.app[STORE_KEY].recent_threads(limit)})
