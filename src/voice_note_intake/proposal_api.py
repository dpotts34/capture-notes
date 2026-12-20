from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp import web

from .clients import ExternalClients
from .config import Config
from .proposals import ProposalService, capture_url
from .spool import EmptyUpload, UploadTooLarge, durable_unlink, spool_stream
from .store import RUNNER_KINDS, JobStore

STATIC = Path(__file__).with_name("static")
log = logging.getLogger(__name__)


def _public_proposal(proposal: dict[str, Any]) -> dict[str, Any]:
    result = dict(proposal)
    for field in (
        "run_token_hash",
        "notification_claimed_until",
        "reminder_claimed_until",
    ):
        result.pop(field, None)
    return result


def _optional_text(name: str, value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text")
    return value.strip() or None


def _proposal_id(value: str) -> str | None:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        return None
    return str(parsed) if str(parsed) == value else None


def add_proposal_routes(
    app: web.Application,
    config: Config,
    store: JobStore,
    clients: ExternalClients,
    proposal_service: ProposalService,
    clock: Callable[[], datetime],
    wake_scheduler,
    run_service=None,
) -> None:
    async def listing(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(
            STATIC / "proposals.html", headers={"Cache-Control": "no-cache"}
        )

    async def detail_page(request: web.Request) -> web.FileResponse:
        if _proposal_id(request.match_info["proposal_id"]) is None:
            raise web.HTTPNotFound()
        return web.FileResponse(
            STATIC / "proposal.html", headers={"Cache-Control": "no-cache"}
        )

    async def asset(request: web.Request) -> web.FileResponse:
        name = request.match_info["name"]
        if name not in {"proposals.js", "proposals.css"}:
            raise web.HTTPNotFound()
        return web.FileResponse(STATIC / name)

    async def list_api(request: web.Request) -> web.Response:
        status = request.query.get("status", "pending")
        if status not in {"pending", "past", "all"}:
            raise web.HTTPBadRequest(text="invalid status filter")
        return web.json_response(
            {
                "proposals": [
                    _public_proposal(item) for item in store.list_proposals(status)
                ],
                "pending_count": store.pending_proposal_count(),
            }
        )

    async def detail_api(request: web.Request) -> web.Response:
        proposal_id = _proposal_id(request.match_info["proposal_id"])
        if proposal_id is None:
            raise web.HTTPNotFound()
        proposal = store.get_proposal(proposal_id)
        if proposal is None:
            raise web.HTTPNotFound()
        request_id = proposal.get("request_id")
        proposal["capture_url"] = (
            capture_url(config, request_id) if request_id is not None else None
        )
        proposal["runners"] = run_service.capabilities() if run_service else {}
        proposal["last_runner_options"] = store.last_runner_options()
        return web.json_response(_public_proposal(proposal))

    async def decision(request: web.Request) -> web.Response:
        proposal_id = _proposal_id(request.match_info["proposal_id"])
        if proposal_id is None:
            raise web.HTTPNotFound()
        now = clock()
        expired = store.expire_pending_proposals(now, config.proposal_expiry_days)
        if expired and run_service is not None:
            await run_service.update_expired_captures(now)
        proposal = store.get_proposal(proposal_id)
        if proposal is None:
            raise web.HTTPNotFound()
        action = None
        runner_name = None
        model = None
        effort = None
        comment = None
        proposed_at = None
        audio = None
        audio_path = None
        content_type = "audio/webm"
        try:
            if request.content_type == "multipart/form-data":
                reader = await request.multipart()
                async for part in reader:
                    if part.name == "action":
                        action = (await part.text()).strip()
                    elif part.name == "runner":
                        runner_name = (await part.text()).strip()
                    elif part.name == "model":
                        model = (await part.text()).strip()
                    elif part.name == "effort":
                        effort = (await part.text()).strip()
                    elif part.name == "comment":
                        comment = await part.text()
                    elif part.name == "proposed_at":
                        proposed_at = (await part.text()).strip() or None
                    elif part.name == "audio":
                        if audio is not None:
                            raise ValueError("only one audio comment is allowed")
                        if not part.filename:
                            continue
                        content_type = part.headers.get(
                            "Content-Type", "application/octet-stream"
                        )
                        if not content_type.startswith("audio/"):
                            raise ValueError("spoken comments must be audio")

                        async def audio_chunks():
                            while chunk := await part.read_chunk():
                                yield chunk

                        audio = await spool_stream(
                            audio_chunks(),
                            config.state_dir / "proposal-comments",
                            f"{uuid.uuid4().hex}.audio",
                            config.max_upload_bytes,
                        )
                        audio_path = str(audio.path)
            else:
                payload = await request.json()
                if not isinstance(payload, dict):
                    raise ValueError("decision must be an object")
                action = payload.get("action")
                runner_name = payload.get("runner")
                model = payload.get("model")
                effort = payload.get("effort")
                comment = payload.get("comment")
                proposed_at = payload.get("proposed_at")
            if action not in {"approve", "retry", "skip", "revise"}:
                raise ValueError("action must be approve, retry, skip, or revise")
            if comment is not None and not isinstance(comment, str):
                raise ValueError("comment must be text")
            if comment and comment.strip() and audio is not None:
                raise ValueError("choose either a typed or spoken comment")
            comment_type = "typed"
            if audio is not None:
                comment = await clients.transcribe(
                    audio.path,
                    content_type,
                    audio.sha256,
                    audio.byte_count,
                )
                comment_type = "spoken"
            if comment is not None:
                comment = comment.strip() or None

            runner_action = (
                action in {"approve", "retry"} and proposal["kind"] in RUNNER_KINDS
            )
            if (
                runner_action
                and action == "approve"
                and not runner_name
                and not (run_service is not None and run_service.capabilities())
            ):
                # No runner plug-in offers a runner, so there is nothing to run:
                # approving only records the decision.
                runner_action = False
            if runner_action:
                if run_service is None:
                    raise web.HTTPServiceUnavailable(
                        text="runner plug-in is unavailable"
                    )
                runner_name = _optional_text("runner", runner_name)
                if runner_name is None:
                    raise ValueError("runner is required")
                model = _optional_text("model", model)
                effort = _optional_text("effort", effort)
                if action == "retry" and proposal["status"] != "failed":
                    raise web.HTTPConflict(text="only failed runs can be retried")
                if action == "approve" and proposal["status"] not in {
                    "pending",
                    "expired",
                }:
                    raise web.HTTPConflict(text="proposal was already decided")
                result = run_service.start(
                    proposal_id,
                    runner_name,
                    model=model,
                    effort=effort,
                    comment=comment,
                    comment_type=comment_type,
                    audio_path=audio_path,
                )
                wake_scheduler()
                return web.json_response(_public_proposal(result), status=202)

            if action == "approve" and proposal["kind"] == "reminder":
                expired = proposal["status"] == "expired"
                if proposed_at is None and not expired:
                    proposed_at = proposal["proposed_at"]
                if not isinstance(proposed_at, str):
                    raise ValueError("a new reminder time is required")
                try:
                    parsed = datetime.fromisoformat(proposed_at)
                except ValueError as error:
                    raise ValueError(
                        "reminder time must be an ISO timestamp"
                    ) from error
                if parsed.tzinfo is None:
                    raise ValueError("reminder time must include a timezone")
                if expired and parsed.astimezone(UTC) <= now.astimezone(UTC):
                    raise ValueError("new reminder time must be in the future")
                proposed_at = parsed.astimezone(UTC).isoformat()
            else:
                proposed_at = None
            if action == "retry":
                raise ValueError("only runner proposals can be retried")
            if action == "revise":
                if comment is None:
                    raise ValueError("a comment is required to revise a proposal")
                replacement = await proposal_service.revise(
                    proposal_id,
                    comment,
                    comment_type=comment_type,
                    audio_path=audio_path,
                )
                if replacement is None:
                    raise web.HTTPConflict(text="proposal was already decided")
                wake_scheduler()
                return web.json_response(replacement)
            changed = store.decide_proposal(
                proposal_id,
                "approved" if action == "approve" else "skipped",
                comment=comment,
                comment_type=comment_type,
                audio_path=audio_path,
                proposed_at=proposed_at,
                now=now,
            )
            if not changed:
                raise web.HTTPConflict(text="proposal was already decided")
            request_id = proposal.get("request_id")
            if run_service is not None and isinstance(request_id, str):
                try:
                    await asyncio.to_thread(run_service.note_index.update, request_id)
                except Exception:
                    log.exception(
                        "could not update proposal section for %s", proposal_id
                    )
            wake_scheduler()
            return web.json_response(_public_proposal(store.get_proposal(proposal_id)))
        except (ValueError, EmptyUpload, UploadTooLarge) as error:
            if audio is not None and not store.proposal_has_audio_comment(
                proposal_id, str(audio.path)
            ):
                durable_unlink(audio.path)
            raise web.HTTPBadRequest(text=str(error)) from error
        except Exception:
            if audio is not None and not store.proposal_has_audio_comment(
                proposal_id, str(audio.path)
            ):
                durable_unlink(audio.path)
            raise

    async def run_report(request: web.Request) -> web.Response:
        proposal_id = _proposal_id(request.match_info["proposal_id"])
        run_id = _proposal_id(request.match_info["run_id"])
        if proposal_id is None or run_id is None:
            raise web.HTTPNotFound()
        if run_service is None:
            raise web.HTTPServiceUnavailable(text="runner plug-in is unavailable")
        authorization = request.headers.get("Authorization", "")
        scheme, separator, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not separator or not token:
            raise web.HTTPUnauthorized(text="runner report token is required")
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("run report must be an object")
            status = payload.get("status")
            session_ref = payload.get("session_ref")
            result_note_path = payload.get("result_note_path")
            error = payload.get("error")
            if any(
                value is not None and not isinstance(value, str)
                for value in (status, session_ref, result_note_path, error)
            ):
                raise ValueError("run report fields must be text")
            if not isinstance(status, str):
                raise ValueError("run report status is required")
            result = await run_service.report(
                proposal_id,
                run_id,
                token,
                status,
                session_ref=session_ref,
                result_note_path=result_note_path,
                error=error,
            )
        except PermissionError as error:
            raise web.HTTPUnauthorized(text=str(error)) from error
        except (ValueError, EmptyUpload) as error:
            raise web.HTTPBadRequest(text=str(error)) from error
        return web.json_response(_public_proposal(result))

    app.router.add_get("/proposals", listing)
    app.router.add_get("/proposals/{proposal_id}", detail_page)
    app.router.add_get("/proposal-assets/{name}", asset)
    app.router.add_get("/v1/proposals", list_api)
    app.router.add_get("/v1/proposals/{proposal_id}", detail_api)
    app.router.add_post("/v1/proposals/{proposal_id}/decision", decision)
    app.router.add_post("/v1/proposals/{proposal_id}/runs/{run_id}/report", run_report)
