from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import logging
import os
from pathlib import Path
import secrets
import stat
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping
from urllib.parse import quote

from .clients import ExternalClients
from .config import Config
from .proposals import capture_context_for_job, capture_context_for_note, proposal_url
from .store import JobStore
from .writer import InboxWriter

log = logging.getLogger(__name__)


class ProposalRunError(ValueError):
    pass


def _choices(name: str, field: str, value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or any(
        not isinstance(choice, str) or not choice.strip() for choice in value
    ):
        raise ValueError(f"{name} runner {field} must be a list of text")
    return list(value)


def _descriptor(name: Any, value: Any) -> dict[str, Any]:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("runner names must be non-empty text")
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} runner capabilities must be an object")
    label = value.get("label", name)
    if not isinstance(label, str) or not label.strip():
        raise ValueError(f"{name} runner label must be text")
    models = _choices(name, "models", value.get("models"))
    efforts = _choices(name, "efforts", value.get("efforts"))
    descriptor = {
        "label": label,
        "available": value.get("available") is True,
        "models": models,
        "efforts": efforts,
    }
    for field, choices_field, choices in (
        ("default_model", "models", models),
        ("default_effort", "efforts", efforts),
    ):
        default = value.get(field)
        if default is not None and default not in choices:
            raise ValueError(
                f"{name} runner {field} must be one of its {choices_field}"
            )
        descriptor[field] = default
    return descriptor


def _selected(
    kind: str, value: str | None, allowed: list[str], label: str
) -> str | None:
    if not allowed:
        if value is not None:
            raise ProposalRunError(f"the {label} runner has no {kind} choices")
        return None
    if value not in allowed:
        raise ProposalRunError(f"{kind} is not allowed by the {label} runner")
    return value


class ProposalNoteIndex:
    def __init__(
        self,
        config: Config,
        store: JobStore,
        writer: InboxWriter,
        syncer=None,
    ) -> None:
        self.config = config
        self.store = store
        self.writer = writer
        self.syncer = syncer
        self._lock = threading.RLock()

    def update(self, request_id: str) -> None:
        with self._lock:
            job = self.store.get(request_id)
            if job is None or job.status != "completed":
                raise OSError("completed capture is unavailable")
            proposals = self.store.proposals_for_capture(request_id)
            if not proposals:
                return
            digest, _changed = self.writer.update_proposal_section(
                job,
                proposals,
                self.config.capture_app_url.rstrip("/") + "/proposals",
            )
            if digest != job.note_sha256 and not self.store.update_capture_note_sha256(
                request_id, job.note_sha256, digest
            ):
                raise OSError("capture note metadata changed during proposal update")
            if self.syncer is not None:
                self.syncer.run()


class ProposalRunner:
    def __init__(
        self,
        config: Config,
        store: JobStore,
        clients: ExternalClients,
        runner,
        note_index: ProposalNoteIndex,
    ) -> None:
        self.config = config
        self.store = store
        self.clients = clients
        self.runner = runner
        self.note_index = note_index
        self._tasks: set[asyncio.Task] = set()

    def capabilities(self) -> dict[str, dict[str, Any]]:
        if self.runner is None:
            return {}
        raw = self.runner.capabilities()
        if not isinstance(raw, Mapping):
            raise ValueError("runner capabilities must be an object")
        return {name: _descriptor(name, value) for name, value in raw.items()}

    def validate_options(
        self, runner_name: str, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if self.runner is None:
            raise ProposalRunError("no runner plug-in is configured")
        descriptor = self.capabilities().get(runner_name)
        if descriptor is None:
            raise ProposalRunError(f"unknown runner {runner_name!r}")
        label = descriptor["label"]
        if not descriptor["available"]:
            raise ProposalRunError(f"the {label} runner is unavailable")
        return (
            _selected("model", model, descriptor["models"], label),
            _selected("effort", effort, descriptor["efforts"], label),
        )

    def start(
        self,
        proposal_id: str,
        runner_name: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        comment: str | None = None,
        comment_type: str = "typed",
        audio_path: str | None = None,
    ) -> dict[str, Any]:
        model, effort = self.validate_options(runner_name, model, effort)
        run_id = str(uuid.uuid4())
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        if not self.store.start_proposal_run(
            proposal_id,
            runner_name,
            model,
            effort,
            run_id,
            token_hash,
            comment=comment,
            comment_type=comment_type,
            audio_path=audio_path,
        ):
            raise ProposalRunError("proposal is not available to run or retry")
        proposal = self.store.get_proposal(proposal_id)
        task = asyncio.create_task(
            self._execute(proposal, run_id, token, runner_name, model, effort),
            name=f"proposal-run-{run_id}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return proposal

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.error(
                "proposal runner task failed",
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _update_capture_note(self, proposal: Mapping[str, Any]) -> None:
        request_id = proposal.get("request_id")
        if isinstance(request_id, str):
            await asyncio.to_thread(self.note_index.update, request_id)

    async def update_expired_captures(self, now: datetime) -> None:
        for request_id in self.store.expired_capture_request_ids(now):
            try:
                await self._update_capture_note({"request_id": request_id})
            except Exception:
                log.exception(
                    "could not update expired proposal section for %s", request_id
                )

    async def _execute(
        self,
        proposal: dict[str, Any],
        run_id: str,
        token: str,
        runner_name: str,
        model: str | None,
        effort: str | None,
    ) -> None:
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        try:
            await self._update_capture_note(proposal)
            request_id = proposal.get("request_id")
            if isinstance(request_id, str):
                job = self.store.get(request_id)
                if job is None:
                    raise OSError("capture for proposal is unavailable")
                capture = await asyncio.to_thread(
                    capture_context_for_job, self.config, self.store, job
                )
            else:
                note_path = proposal.get("note_path")
                if not isinstance(note_path, str):
                    raise OSError("proposal source note is unavailable")
                capture = await asyncio.to_thread(
                    capture_context_for_note, self.config, self.store, note_path
                )
            proposal["capture"] = {
                "job": capture.job,
                "note_path": capture.note_path,
                "note_text": capture.note_text,
                "capture_url": capture.capture_url,
            }
            proposal["comments"] = self.store.get_proposal(proposal["proposal_id"])[
                "comments"
            ]
            options = {
                "run_id": run_id,
                "report_token": token,
                "report_url": (
                    f"{self.config.capture_app_url.rstrip('/')}/v1/proposals/"
                    f"{proposal['proposal_id']}/runs/{run_id}/report"
                ),
            }
            if model is not None:
                options["model"] = model
            if effort is not None:
                options["effort"] = effort
            method = self.runner.run
            if inspect.iscoroutinefunction(method):
                await method(proposal, runner_name, options)
            else:
                result = await asyncio.to_thread(method, proposal, runner_name, options)
                if inspect.isawaitable(result):
                    await result
            current = self.store.get_proposal(proposal["proposal_id"])
            if (
                current
                and current["run_id"] == run_id
                and current["status"] == "running"
            ):
                await self.report(
                    proposal["proposal_id"],
                    run_id,
                    token,
                    "failed",
                    error="Runner exited without reporting a result.",
                )
        except Exception as error:
            current = self.store.get_proposal(proposal["proposal_id"])
            if (
                current
                and current["run_id"] == run_id
                and current["status"] == "running"
            ):
                await self.report(
                    proposal["proposal_id"],
                    run_id,
                    token,
                    "failed",
                    error=f"{type(error).__name__}: {error}"[:2000],
                )
            else:
                log.exception("proposal runner failed after a terminal report")

    async def report(
        self,
        proposal_id: str,
        run_id: str,
        token: str,
        status: str,
        *,
        session_ref: str | None = None,
        result_note_path: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        try:
            token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        except UnicodeEncodeError as token_error:
            raise PermissionError("run report token is invalid") from token_error
        authorized = self.store.get_proposal(proposal_id)
        if (
            authorized is None
            or authorized["run_id"] != run_id
            or not hmac.compare_digest(
                authorized.get("run_token_hash") or "", token_hash
            )
        ):
            raise PermissionError("run report token or run reference is invalid")
        if status == "done":
            result_note_path = self._validate_result_note(result_note_path)
        reported = self.store.report_proposal_run(
            proposal_id,
            run_id,
            token_hash,
            status,
            session_ref=session_ref,
            result_note_path=result_note_path,
            error=error[:2000] if error else error,
        )
        if reported is None:
            raise PermissionError("run report token or run reference is invalid")
        proposal, changed = reported
        if changed:
            if status == "done":
                try:
                    await self._update_capture_note(proposal)
                except Exception as sync_error:
                    self.store.fail_proposal_run(
                        proposal_id,
                        run_id,
                        f"Result could not be published: {type(sync_error).__name__}: {sync_error}"[
                            :2000
                        ],
                    )
                    try:
                        await asyncio.to_thread(
                            self.note_index.update, proposal["request_id"]
                        )
                    except Exception:
                        log.exception(
                            "could not update proposal section after publish failure for %s",
                            proposal_id,
                        )
            elif status == "failed":
                try:
                    await self._update_capture_note(proposal)
                except Exception:
                    log.exception(
                        "could not update failed proposal section for %s", proposal_id
                    )
            await self.deliver_notifications()
        return self.store.get_proposal(proposal_id)

    def _validate_result_note(self, value: str | None) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ProposalRunError("result note path is required")
        relative = Path(value)
        if (
            relative.is_absolute()
            or relative.as_posix() != value
            or relative.suffix != ".md"
            or any(
                part in {"", ".", ".."} or part.startswith(".")
                for part in relative.parts
            )
        ):
            raise ProposalRunError(
                "result note path must be a visible vault-relative markdown path"
            )
        target = self.config.vault_dir / relative
        try:
            if target.resolve(strict=True) != target.absolute():
                raise ProposalRunError("result note path must not contain symlinks")
            fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except OSError as error:
            raise ProposalRunError(
                "result note is not available in the vault"
            ) from error
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ProposalRunError("result note must be a regular file")
        finally:
            os.close(fd)
        return relative.as_posix()

    async def fail_stale_runs(self, now: datetime) -> None:
        cutoff = now - timedelta(seconds=self.config.proposal_run_stale_seconds)
        reason = (
            "Run exceeded the stale-run timeout of "
            f"{self.config.proposal_run_stale_seconds} seconds."
        )
        stale = self.store.fail_stale_proposal_runs(cutoff, now, reason)
        for proposal in stale:
            try:
                await asyncio.to_thread(self.note_index.update, proposal["request_id"])
            except Exception:
                log.exception(
                    "could not update stale proposal section for %s",
                    proposal["proposal_id"],
                )
        if stale:
            await self.deliver_notifications(now)

    async def deliver_notifications(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        for proposal in self.store.unnotified_run_events():
            run_id = proposal["run_id"]
            if not self.store.claim_run_notification(run_id, now):
                continue
            try:
                if proposal["status"] == "done":
                    result_url = "obsidian://open?file=" + quote(
                        proposal["result_note_path"], safe="/"
                    )
                    event_id = await self.clients.notify_proposal_run(
                        proposal, result_url
                    )
                else:
                    event_id = await self.clients.notify_proposal_run(
                        proposal,
                        proposal_url(self.config, proposal["proposal_id"]),
                    )
                if event_id:
                    self.store.mark_run_notified(run_id, event_id)
                else:
                    self.store.release_run_notification(run_id)
            except Exception:
                self.store.release_run_notification(run_id)
                log.exception(
                    "proposal run notification failed for %s", proposal["proposal_id"]
                )
