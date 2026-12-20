from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import hashlib
import importlib
import inspect
import logging
import os
from pathlib import Path
import stat
import uuid
from typing import Any, Callable, Mapping, Protocol

from .clients import ExternalClients
from .config import Config
from .store import Job, JobStore

KINDS = {"research_note", "learning_material", "project_update", "reminder"}
log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CaptureForProposal:
    job: Job
    note_path: str
    note_text: str
    capture_url: str
    proposal_history: tuple[Mapping[str, Any], ...] = ()
    proposal_comment: str | None = None


@dataclass(frozen=True, slots=True)
class ProposalDraft:
    kind: str
    reason: str
    content: str
    proposed_at: str | None = None
    proposer_session_ref: str | None = None


class Proposer(Protocol):
    def propose(self, capture: CaptureForProposal) -> Any: ...


class Runner(Protocol):
    """Carries out approved research notes, learning material and project updates.

    ``capabilities()`` maps each runner name the plug-in offers to a descriptor:
    ``label`` (display text, default the name), ``available`` (bool), and
    optionally ``models`` and ``efforts`` (lists of text the owner chooses from,
    with ``default_model`` / ``default_effort`` among them). ``run`` receives the
    chosen runner name; ``options`` holds ``run_id``, ``report_token`` and
    ``report_url``, plus ``model`` / ``effort`` for a runner that lists them. It
    must not return before the run has been reported, and may be ``async``.
    """

    def capabilities(self) -> Mapping[str, Mapping[str, Any]]: ...

    def run(
        self, proposal: Mapping[str, Any], runner: str, options: Mapping[str, Any]
    ) -> Any: ...


def _factory(name: str):
    setting = os.environ.get(name)
    if setting is None:
        return None
    module_name, separator, attribute = setting.partition(":")
    if not separator or not module_name or not attribute or ":" in attribute:
        raise ValueError(f"{name} must be formatted as module:callable")
    try:
        factory = getattr(importlib.import_module(module_name), attribute)
    except (ImportError, AttributeError, ValueError) as error:
        raise ValueError(f"{name} could not resolve {setting!r}: {error}") from error
    if not callable(factory):
        raise ValueError(f"{name} target {setting!r} is not callable")
    return factory


def create_proposer(config: Config) -> Proposer | None:
    if not config.proposals_enabled:
        return None
    factory = _factory("VOICE_PROPOSER_FACTORY")
    if factory is None:
        return None
    proposer = factory(config=config)
    if not callable(getattr(proposer, "propose", None)):
        raise ValueError(
            "VOICE_PROPOSER_FACTORY must return an object with propose(capture)"
        )
    return proposer


def create_runner(config: Config) -> Runner | None:
    factory = _factory("VOICE_RUNNER_FACTORY")
    if factory is None:
        return None
    runner = factory(config=config)
    if not callable(getattr(runner, "run", None)) or not callable(
        getattr(runner, "capabilities", None)
    ):
        raise ValueError(
            "VOICE_RUNNER_FACTORY must return an object with capabilities() and run(proposal, runner, options)"
        )
    return runner


def _drafts(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("proposer must return a list of proposals")
    result = []
    for draft in value:
        if isinstance(draft, ProposalDraft):
            draft = {
                "kind": draft.kind,
                "reason": draft.reason,
                "content": draft.content,
                "proposed_at": draft.proposed_at,
                "proposer_session_ref": draft.proposer_session_ref,
            }
        if not isinstance(draft, Mapping):
            raise ValueError("proposal must be an object")
        kind = draft.get("kind")
        reason = draft.get("reason")
        content = draft.get("content")
        if (
            kind not in KINDS
            or not isinstance(reason, str)
            or not reason.strip()
            or not isinstance(content, str)
            or not content.strip()
        ):
            raise ValueError("proposal kind, reason, or content is invalid")
        proposed_at = draft.get("proposed_at")
        if kind == "reminder":
            if not isinstance(proposed_at, str):
                raise ValueError("reminder proposal requires a proposed_at time")
            try:
                parsed = datetime.fromisoformat(proposed_at)
            except ValueError as error:
                raise ValueError(
                    "reminder proposed_at must be an ISO timestamp"
                ) from error
            if parsed.tzinfo is None:
                raise ValueError("reminder proposed_at must include a timezone")
            proposed_at = parsed.astimezone(UTC).isoformat()
        elif proposed_at is not None:
            raise ValueError("only reminders may have a proposed_at time")
        session_ref = draft.get("proposer_session_ref")
        if session_ref is not None and not isinstance(session_ref, str):
            raise ValueError("proposer_session_ref must be text")
        result.append(
            {
                "kind": kind,
                "reason": reason.strip(),
                "content": content,
                "proposed_at": proposed_at,
                "proposer_session_ref": session_ref,
            }
        )
    return result


def validate_proposal_drafts(value: Any) -> list[dict[str, Any]]:
    """Normalize and validate values returned by a proposer plugin."""
    return _drafts(value)


def capture_url(config: Config, request_id: str) -> str:
    return f"{config.capture_app_url.rstrip('/')}/?capture={request_id}"


def proposal_url(config: Config, proposal_id: str) -> str:
    return f"{config.capture_app_url.rstrip('/')}/proposals/{proposal_id}"


def capture_context_for_job(
    config: Config, store: JobStore, job: Job
) -> CaptureForProposal:
    if not job.note_path or not job.note_sha256:
        raise ValueError("completed capture note metadata is missing")
    relative = Path(job.note_path)
    if (
        relative.is_absolute()
        or relative.as_posix() != job.note_path
        or relative.parent != config.inbox
    ):
        raise ValueError("completed capture note path is unsafe")
    path = config.vault_dir / relative
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("capture note is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read()
        if hashlib.sha256(content).hexdigest() != job.note_sha256:
            raise OSError("capture note integrity conflict")
        note_text = content.decode("utf-8")
    finally:
        os.close(fd)
    history = tuple(store.proposal_history(job.request_id))
    return CaptureForProposal(
        job=job,
        note_path=job.note_path,
        note_text=note_text,
        capture_url=capture_url(config, job.request_id),
        proposal_history=history,
    )


class ProposalService:
    def __init__(
        self,
        config: Config,
        store: JobStore,
        clients: ExternalClients,
        proposer: Proposer | None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.config = config
        self.store = store
        self.clients = clients
        self.proposer = proposer
        self.note_index = None
        self.clock = clock or (lambda: datetime.now(UTC))
        self._tasks: set[asyncio.Task] = set()

    def schedule(self, job: Job) -> None:
        if self.proposer is None:
            return
        task = asyncio.create_task(self._propose(job), name=f"propose-{job.request_id}")
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.error(
                "proposer task failed",
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _call_proposer(self, capture: CaptureForProposal) -> list[dict[str, Any]]:
        if self.proposer is None:
            raise ValueError("proposals are disabled or no proposer is configured")
        method = self.proposer.propose
        if inspect.iscoroutinefunction(method):
            result = await method(capture)
        else:
            result = await asyncio.to_thread(method, capture)
            if inspect.isawaitable(result):
                result = await result
        return _drafts(result)

    async def _notify_proposals(self, records: list[dict[str, Any]]) -> None:
        for record in records:
            proposal_id = record["proposal_id"]
            if not self.store.claim_proposal_notification(proposal_id, self.clock()):
                continue
            try:
                event_id = await self.clients.notify_proposal(
                    record, proposal_url(self.config, proposal_id)
                )
                if event_id:
                    self.store.mark_proposal_notified(proposal_id, event_id)
                else:
                    self.store.release_proposal_notification(proposal_id)
            except Exception:
                self.store.release_proposal_notification(proposal_id)
                log.exception("proposal notification failed for %s", proposal_id)

    async def _update_capture_note(self, request_id: str | None) -> None:
        if request_id is None or self.note_index is None:
            return
        try:
            await asyncio.to_thread(self.note_index.update, request_id)
        except Exception:
            log.exception("could not update proposal section for %s", request_id)

    async def propose_capture(
        self, capture: CaptureForProposal
    ) -> list[dict[str, Any]]:
        drafts = await self._call_proposer(capture)
        if capture.job.form == "vault_note":
            records = self.store.create_proposals(
                None,
                drafts,
                note_path=capture.note_path,
                now=self.clock(),
            )
        else:
            records = self.store.create_proposals(
                capture.job.request_id, drafts, now=self.clock()
            )
        if capture.job.form != "vault_note":
            await self._update_capture_note(capture.job.request_id)
        await self._notify_proposals(records)
        return records

    async def revise(
        self,
        proposal_id: str,
        comment: str,
        *,
        comment_type: str = "typed",
        audio_path: str | None = None,
    ) -> dict[str, Any] | None:
        proposal = self.store.get_proposal(proposal_id)
        if proposal is None or proposal["status"] != "pending":
            return None
        now = self.clock()
        if not self.store.add_proposal_comment(
            proposal_id,
            comment,
            comment_type=comment_type,
            audio_path=audio_path,
            now=now,
        ):
            return None
        capture = await asyncio.to_thread(self._proposal_context, proposal)
        capture = replace(capture, proposal_comment=comment)
        drafts = await self._call_proposer(capture)
        if len(drafts) != 1:
            raise ValueError("a revision must return exactly one replacement proposal")
        record = self.store.replace_proposal(proposal_id, drafts[0], now=self.clock())
        if record is None:
            return None
        await self._update_capture_note(proposal.get("request_id"))
        await self._notify_proposals([record])
        return self.store.get_proposal(record["proposal_id"]) or record

    async def _propose(self, job: Job) -> None:
        if not self.store.claim_proposer_run(job.request_id):
            return
        try:
            capture = await asyncio.to_thread(
                capture_context_for_job, self.config, self.store, job
            )
            await self.propose_capture(capture)
            self.store.finish_proposer_run(job.request_id, "completed")
        except Exception as error:
            self.store.finish_proposer_run(
                job.request_id, "failed", error=f"{type(error).__name__}: {error}"
            )
            try:
                event_id = await self.clients.notify_proposer_failure(
                    job.request_id, capture_url(self.config, job.request_id)
                )
                if event_id:
                    self.store.finish_proposer_run(
                        job.request_id,
                        "failed",
                        error=f"{type(error).__name__}: {error}",
                        notification_event_id=event_id,
                    )
            except Exception:
                log.exception(
                    "proposer failure notification failed for %s", job.request_id
                )

    def _proposal_context(self, proposal: Mapping[str, Any]) -> CaptureForProposal:
        request_id = proposal.get("request_id")
        if isinstance(request_id, str):
            job = self.store.get(request_id)
            if job is None or job.status != "completed":
                raise ValueError("proposal capture is not a completed capture")
            return capture_context_for_job(self.config, self.store, job)
        note_path = proposal.get("note_path")
        if not isinstance(note_path, str):
            raise ValueError("proposal has no capture or note reference")
        return capture_context_for_note(self.config, self.store, note_path)


def capture_context_for_note(
    config: Config, store: JobStore, note_path: str
) -> CaptureForProposal:
    root = config.vault_dir.resolve(strict=True)
    requested = Path(note_path).expanduser()
    path = requested if requested.is_absolute() else root / requested
    resolved = path.resolve(strict=True)
    try:
        relative = resolved.relative_to(root)
    except ValueError as error:
        raise ValueError("note path must be inside the configured vault") from error
    if not relative.parts:
        raise ValueError("note path must name a file")
    canonical_path = relative.as_posix()
    job = store.get_by_note_path(canonical_path)
    if job is not None:
        if job.status != "completed":
            raise ValueError("capture note does not belong to a completed capture")
        return capture_context_for_job(config, store, job)
    fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("vault note is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read()
    finally:
        os.close(fd)
    note_text = content.decode("utf-8")
    digest = hashlib.sha256(content).hexdigest()
    request_id = str(uuid.uuid4())
    return CaptureForProposal(
        job=Job(
            request_id=request_id,
            thread_id=request_id,
            sha256=digest,
            original_filename=relative.name,
            stored_filename=relative.name,
            content_type="text/markdown",
            byte_count=len(content),
            spool_path="",
            form="vault_note",
            note_path=canonical_path,
            note_sha256=digest,
            status="completed",
        ),
        note_path=canonical_path,
        note_text=note_text,
        capture_url="",
        proposal_history=tuple(store.proposal_history(note_path=canonical_path)),
    )


class ProposalScheduler:
    def __init__(
        self,
        config: Config,
        store: JobStore,
        clients: ExternalClients,
        clock: Callable[[], datetime] | None = None,
        interval: float = 1.0,
        run_service=None,
    ):
        self.config = config
        self.store = store
        self.clients = clients
        self.clock = clock or (lambda: datetime.now(UTC))
        self.interval = interval
        self.run_service = run_service
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    async def run_once(self) -> None:
        now = self.clock()
        if now.tzinfo is None:
            raise ValueError("scheduler clock must be timezone-aware")
        if self.run_service is not None:
            await self.run_service.fail_stale_runs(now)
            await self.run_service.deliver_notifications(now)
        expired = self.store.expire_pending_proposals(
            now, self.config.proposal_expiry_days
        )
        if expired and self.run_service is not None:
            await self.run_service.update_expired_captures(now)
        for proposal in self.store.unnotified_proposals():
            proposal_id = proposal["proposal_id"]
            if not self.store.claim_proposal_notification(proposal_id, now):
                continue
            try:
                event_id = await self.clients.notify_proposal(
                    proposal, proposal_url(self.config, proposal_id)
                )
                if event_id:
                    self.store.mark_proposal_notified(proposal_id, event_id)
                else:
                    self.store.release_proposal_notification(proposal_id)
            except Exception:
                self.store.release_proposal_notification(proposal_id)
                log.exception("proposal notification retry failed for %s", proposal_id)
        for proposal in self.store.claim_due_reminders(now):
            proposal_id = proposal["proposal_id"]
            try:
                request_id = proposal["request_id"]
                source_url = (
                    capture_url(self.config, request_id)
                    if request_id is not None
                    else proposal_url(self.config, proposal_id)
                )
                event_id = await self.clients.notify_reminder(proposal, source_url)
                if event_id and self.store.complete_reminder(
                    proposal_id, event_id, now
                ):
                    request_id = proposal.get("request_id")
                    if self.run_service is not None and request_id is not None:
                        try:
                            await asyncio.to_thread(
                                self.run_service.note_index.update, request_id
                            )
                        except Exception:
                            log.exception(
                                "could not update proposal section for %s", request_id
                            )
                elif not event_id:
                    self.store.release_reminder_claim(proposal_id)
            except Exception:
                self.store.release_reminder_claim(proposal_id)
                log.exception("reminder delivery failed for %s", proposal_id)

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("proposal scheduler iteration failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.interval)
            except TimeoutError:
                pass
