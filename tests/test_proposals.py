from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from voice_note_intake.config import Config
from voice_note_intake.main import STORE_KEY, create_app
from voice_note_intake.proposal_runs import ProposalRunError, ProposalRunner
from voice_note_intake.proposals import capture_context_for_job, create_proposer
from voice_note_intake.store import Job, JobStore


@pytest.fixture
def available_config(tmp_path: Path):
    archive = tmp_path / "archive"
    vault = tmp_path / "vault"
    archive.mkdir()
    vault.mkdir()
    return replace(
        Config.from_env(),
        state_dir=tmp_path / "state",
        archive_dir=archive,
        vault_dir=vault,
        bind_host="127.0.0.1",
        bind_port=0,
        require_nfs_mount=False,
        max_upload_bytes=1024 * 1024,
    )


def test_proposals_off_skips_factory_resolution(available_config, monkeypatch):
    monkeypatch.setenv("VOICE_PROPOSER_FACTORY", "unavailable_proposer:create_proposer")
    config = replace(available_config, proposals_enabled=False)
    assert create_proposer(config) is None


async def test_capture_context_includes_proposal_history(available_config):
    store = JobStore(available_config.state_dir / "jobs.sqlite3")
    note_path = available_config.inbox / "existing.md"
    note_file = available_config.vault_dir / note_path
    note_file.parent.mkdir(parents=True, exist_ok=True)
    note_text = "# Existing capture\\n\\nThe note body.\\n"
    note_bytes = note_text.encode("utf-8")
    note_file.write_bytes(note_bytes)
    request_id = str(uuid.uuid4())
    job = Job(
        request_id=request_id,
        thread_id=request_id,
        sha256="a" * 64,
        original_filename="capture.wav",
        stored_filename="capture.wav",
        content_type="audio/wav",
        byte_count=12,
        spool_path="",
        text="The owner's words.",
        note_path=note_path.as_posix(),
        note_sha256=hashlib.sha256(note_bytes).hexdigest(),
        status="completed",
    )
    store.create_or_get(job)
    prior = store.create_proposals(
        request_id,
        [
            {
                "kind": "research_note",
                "reason": "Earlier idea",
                "content": "Research the earlier idea.",
                "proposed_at": None,
            }
        ],
    )[0]
    assert store.decide_proposal(
        prior["proposal_id"], "skipped", comment="Already handled."
    )

    context = await asyncio.wait_for(
        asyncio.to_thread(capture_context_for_job, available_config, store, job),
        timeout=2,
    )

    assert context.proposal_history[0]["status"] == "skipped"
    assert context.proposal_history[0]["comments"][0]["text"] == "Already handled."
    assert context.proposal_history[0]["kind"] == "research_note"


async def fake_dependencies():
    remote = web.Application()
    events: list[dict[str, str]] = []

    async def llm(request):
        payload = await request.json()
        assert (
            "typed note as the owner's own words" in payload["messages"][0]["content"]
        )
        return web.json_response(
            {
                "choices": [
                    {
                        "message": {
                            "content": '{"title":"A typed capture","body":"A short note.","tags":["capture"],"summary":"A short summary"}'
                        }
                    }
                ]
            }
        )

    async def asr(_request):
        return web.json_response({"text": "A spoken decision comment."})

    async def ntfy_history(_request):
        return web.Response(text="\n".join(json.dumps(event) for event in events))

    async def ntfy(request):
        event = {
            "event": "message",
            "id": f"event-{len(events) + 1}",
            "title": request.headers.get("Title", ""),
            "message": await request.text(),
            "tags": request.headers.get("Tags", "").split(","),
            "click": request.headers.get("Click", ""),
        }
        events.append(event)
        return web.json_response({"id": event["id"]})

    remote.router.add_post("/llm", llm)
    remote.router.add_post("/asr", asr)
    remote.router.add_get("/ntfy/json", ntfy_history)
    remote.router.add_post("/ntfy", ntfy)
    return remote, events


async def submit_typed(client: TestClient, request_id: str) -> None:
    form = FormData()
    form.add_field("request_id", request_id)
    form.add_field("thread_id", request_id)
    form.add_field(
        "text",
        "A capture to review.",
        filename="capture.txt",
        content_type="text/plain",
    )
    response = await client.post("/v1/voice-notes", data=form)
    assert response.status == 202, await response.text()


async def wait_for_job(client: TestClient, request_id: str) -> dict[str, Any]:
    for _ in range(300):
        response = await client.get(f"/v1/jobs/{request_id}")
        payload = await response.json()
        if payload["status"] in {"completed", "failed"}:
            return payload
        await asyncio.sleep(0.01)
    raise AssertionError("capture worker did not finish")


async def wait_for_proposals(client: TestClient, count: int) -> list[dict[str, Any]]:
    for _ in range(300):
        response = await client.get("/v1/proposals?status=all")
        payload = await response.json()
        if len(payload["proposals"]) >= count:
            return payload["proposals"]
        await asyncio.sleep(0.01)
    store = client.server.app[STORE_KEY]
    with store._connect() as db:
        runs = [
            dict(row)
            for row in db.execute(
                "SELECT request_id, status, error FROM proposer_runs ORDER BY created_at"
            ).fetchall()
        ]
    raise AssertionError(f"proposer did not finish: {runs}")


@pytest.mark.asyncio
async def test_completed_capture_is_not_held_by_proposer_and_each_proposal_notifies(
    available_config, monkeypatch
):
    import voice_note_intake.main as main_module

    started = threading.Event()
    release = threading.Event()
    calls = []

    class SlowProposer:
        def propose(self, capture):
            calls.append(capture)
            started.set()
            release.wait(timeout=5)
            return [
                {
                    "kind": "research_note",
                    "reason": "Explore the idea",
                    "content": "A research proposal.",
                },
                {
                    "kind": "reminder",
                    "reason": "Return to the idea",
                    "content": "Continue exploring.",
                    "proposed_at": "2031-02-03T12:30:00+00:00",
                },
            ]

    proposer = SlowProposer()
    monkeypatch.setattr(main_module, "create_proposer", lambda _config: proposer)
    remote, events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(TestServer(create_app(config))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            job = await wait_for_job(client, request_id)
            assert job["status"] == "completed"
            assert await asyncio.to_thread(started.wait, timeout=2)
            assert len(calls) == 1
            assert calls[0].job.request_id == request_id
            assert "A capture to review." in calls[0].note_text
            assert (await (await client.get("/v1/proposals?status=all")).json())[
                "proposals"
            ] == []
            release.set()
            proposals = await wait_for_proposals(client, 2)
            for _ in range(100):
                proposal_events = [
                    event for event in events if event["title"].startswith("Proposal:")
                ]
                if len(proposal_events) == 2:
                    break
                await asyncio.sleep(0.01)
            assert len(proposal_events) == 2
            assert {event["title"] for event in proposal_events} == {
                "Proposal: Research Note",
                "Proposal: Reminder",
            }
            assert {event["click"].rsplit("/", 1)[-1] for event in proposal_events} == {
                item["proposal_id"] for item in proposals
            }
            for _ in range(100):
                proposals = await wait_for_proposals(client, 2)
                if all(item["notification_event_id"] for item in proposals):
                    break
                await asyncio.sleep(0.01)
            assert all(item["notification_event_id"] for item in proposals)
            assert (await (await client.get(f"/v1/jobs/{request_id}")).json())[
                "status"
            ] == "completed"


@pytest.mark.asyncio
async def test_empty_proposals_and_proposer_failure_do_not_fail_capture(
    available_config, monkeypatch
):
    import voice_note_intake.main as main_module

    remote, events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )

        class EmptyProposer:
            def propose(self, _capture):
                return []

        monkeypatch.setattr(
            main_module, "create_proposer", lambda _config: EmptyProposer()
        )
        async with TestClient(TestServer(create_app(config))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            finished = None
            for _ in range(100):
                run = client.server.app[STORE_KEY]
                with run._connect() as db:
                    finished = db.execute(
                        "SELECT status FROM proposer_runs WHERE request_id = ?",
                        (request_id,),
                    ).fetchone()
                if finished is not None and finished["status"] == "completed":
                    break
                await asyncio.sleep(0.01)
            assert finished is not None and finished["status"] == "completed"
            assert (await (await client.get("/v1/proposals?status=all")).json())[
                "proposals"
            ] == []
            assert not any(
                event["title"].startswith(("Proposal:", "Capture proposer"))
                for event in events
            )

        class FailingProposer:
            def propose(self, _capture):
                raise RuntimeError("test failure")

        monkeypatch.setattr(
            main_module, "create_proposer", lambda _config: FailingProposer()
        )
        async with TestClient(TestServer(create_app(config))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            for _ in range(100):
                if any(event["title"] == "Capture proposer failed" for event in events):
                    break
                await asyncio.sleep(0.01)
            assert (await (await client.get(f"/v1/jobs/{request_id}")).json())[
                "status"
            ] == "completed"
            assert [
                event["title"]
                for event in events
                if event["title"] == "Capture proposer failed"
            ] == ["Capture proposer failed"]


@pytest.mark.asyncio
async def test_no_proposer_disables_proposal_routes(available_config, monkeypatch):
    import voice_note_intake.main as main_module

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: None)
    async with TestClient(TestServer(create_app(available_config))) as client:
        response = await client.get("/")
        assert "Proposals" not in await response.text()
        assert (await client.get("/proposals")).status == 404
        assert (await client.get("/v1/proposals")).status == 404


@pytest.mark.asyncio
async def test_spoken_comment_is_transcribed_and_stored(available_config, monkeypatch):
    import voice_note_intake.main as main_module

    class Proposer:
        def propose(self, _capture):
            return [
                {
                    "kind": "research_note",
                    "reason": "Follow up",
                    "content": "Explore this.",
                }
            ]

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: Proposer())
    remote, _events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(TestServer(create_app(config))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            (proposal,) = await wait_for_proposals(client, 1)
            form = FormData()
            form.add_field("action", "skip")
            form.add_field(
                "audio", b"fake-audio", filename="comment.wav", content_type="audio/wav"
            )
            response = await client.post(
                f"/v1/proposals/{proposal['proposal_id']}/decision", data=form
            )
            assert response.status == 200, await response.text()
            result = await response.json()
            assert result["status"] == "skipped"
            assert result["comments"][0]["text"] == "A spoken decision comment."
            assert result["comments"][0]["comment_type"] == "spoken"
            with client.server.app[STORE_KEY]._connect() as db:
                audio_path = Path(
                    db.execute(
                        "SELECT audio_path FROM proposal_comments WHERE proposal_id = ?",
                        (proposal["proposal_id"],),
                    ).fetchone()["audio_path"]
                )
            assert audio_path.read_bytes() == b"fake-audio"


@pytest.mark.asyncio
async def test_browser_can_edit_reminder_approve_and_skip(
    available_config, monkeypatch
):
    playwright_api = pytest.importorskip("playwright.async_api")
    import voice_note_intake.main as main_module

    class Proposer:
        def propose(self, _capture):
            return [
                {
                    "kind": "reminder",
                    "reason": "Return to this thought",
                    "content": "Continue the research.",
                    "proposed_at": "2031-02-03T12:30:00+00:00",
                },
                {
                    "kind": "research_note",
                    "reason": "Read later",
                    "content": "A useful source.",
                },
            ]

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: Proposer())
    remote, events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        clock = lambda: datetime(2030, 1, 1, tzinfo=UTC)
        async with TestClient(TestServer(create_app(config, clock=clock))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            proposals = await wait_for_proposals(client, 2)
            reminder = next(item for item in proposals if item["kind"] == "reminder")
            research = next(
                item for item in proposals if item["kind"] == "research_note"
            )
            assert not any(event["title"] == "Reminder" for event in events)
            async with playwright_api.async_playwright() as playwright:
                executable = Path(playwright.chromium.executable_path)
                if not executable.is_file():
                    pytest.skip("Playwright Chromium is not installed")
                browser = await playwright.chromium.launch()
                try:
                    browser_context = await browser.new_context(timezone_id="UTC")
                    page = await browser_context.new_page()
                    await page.goto(str(client.make_url("/proposals")))
                    # One note with two proposals is one row; its timeline has both.
                    await page.get_by_role("heading", name="1 needs you").wait_for()
                    await page.get_by_role("link", name="2 proposals").click()
                    steps = page.locator("#note-steps li")
                    await (
                        steps.filter(has_text="Return to this thought")
                        .get_by_role("link", name="Review proposal")
                        .click()
                    )
                    await page.get_by_label("Remind me").fill("2029-04-03T12:30")
                    await page.get_by_role("textbox", name="Add a comment").fill(
                        "I will revisit this."
                    )
                    await page.get_by_role("button", name="Set reminder").click()
                    await page.get_by_text("Reminder set.").wait_for()
                    current = None
                    for _ in range(100):
                        current = await (
                            await client.get(f"/v1/proposals/{reminder['proposal_id']}")
                        ).json()
                        if current["status"] == "done":
                            break
                        await asyncio.sleep(0.01)
                    assert current is not None and current["status"] == "done"
                    assert current["proposed_at"] == "2029-04-03T12:30:00+00:00"
                    assert current["comments"][0]["text"] == "I will revisit this."
                    assert current["comments"][0]["comment_type"] == "typed"
                    reminder_events = [
                        event for event in events if event["title"] == "Reminder"
                    ]
                    assert len(reminder_events) == 1
                    # A decided reminder shows its time as text, not as an input.
                    await page.goto(
                        str(client.make_url(f"/proposals/{reminder['proposal_id']}"))
                    )
                    await page.get_by_text("Reminder sent Jan 1, 2030").wait_for()
                    assert await page.get_by_label("Remind me").count() == 0
                    assert request_id in reminder_events[0]["click"]
                    assert "Continue the research." in reminder_events[0]["message"]

                    await page.goto(str(client.make_url("/proposals")))
                    await page.locator("#history-list a").click()
                    await page.get_by_role("link", name="Review proposal").click()
                    await page.get_by_role("textbox", name="Add a comment").fill(
                        "Skip this for now."
                    )
                    skip = page.get_by_role("button", name="Skip", exact=True)
                    comment = page.get_by_role("textbox", name="Add a comment")
                    # Skip asks first, keeping what was typed; Cancel decides nothing.
                    await skip.click()
                    assert await comment.input_value() == "Skip this for now."
                    await page.get_by_role("button", name="Cancel").click()
                    await skip.click()
                    await page.get_by_role("button", name="Skip proposal").click()
                    await page.get_by_text("You skipped it").wait_for()
                    skipped = await (
                        await client.get(f"/v1/proposals/{research['proposal_id']}")
                    ).json()
                    assert skipped["status"] == "skipped"
                    assert skipped["comments"][0]["text"] == "Skip this for now."

                    await page.locator(
                        f"#note-steps a[href='/proposals/{research['proposal_id']}']"
                    ).click()
                    await page.get_by_role("button", name="Reopen proposal").click()
                    await skip.wait_for()
                    detail = f"/v1/proposals/{research['proposal_id']}"
                    reopened = await (await client.get(detail)).json()
                    assert reopened["status"] == "pending"
                    # The comment stays, and only a skipped proposal can be reopened.
                    assert len(reopened["comments"]) == 1
                    again = await client.post(
                        f"{detail}/decision", json={"action": "reopen"}
                    )
                    assert again.status == 409
                finally:
                    await browser.close()


@pytest.mark.asyncio
async def test_research_run_reports_completion_and_retries_with_another_runner(
    available_config, monkeypatch
):
    import voice_note_intake.main as main_module

    model = "test-provider/small"

    class Proposer:
        def propose(self, _capture):
            return [
                {
                    "kind": "research_note",
                    "reason": "Follow up on the idea",
                    "content": "Research the proposed topic.",
                }
            ]

    class FakeRunner:
        def __init__(self):
            self.calls = asyncio.Queue()
            self.release = {}

        def capabilities(self):
            return {
                "coder": {
                    "label": "Coding agent",
                    "available": True,
                    "models": ["test-provider/small", "test-provider/large"],
                    "efforts": ["medium", "high"],
                    "default_model": "test-provider/large",
                    "default_effort": "medium",
                },
                "chat": {"label": "Chat assistant", "available": True},
            }

        async def run(self, proposal, runner, options):
            finished = asyncio.Event()
            self.release[options["run_id"]] = finished
            await self.calls.put((proposal, runner, options))
            await finished.wait()

    proposer = Proposer()
    runner = FakeRunner()
    monkeypatch.setattr(main_module, "create_proposer", lambda _config: proposer)
    monkeypatch.setattr(main_module, "create_runner", lambda _config: runner)
    remote, events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(TestServer(create_app(config))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            (proposal,) = await wait_for_proposals(client, 1)
            detail = await (
                await client.get(f"/v1/proposals/{proposal['proposal_id']}")
            ).json()
            assert detail["runners"]["chat"] == {
                "label": "Chat assistant",
                "available": True,
                "models": [],
                "efforts": [],
                "default_model": None,
                "default_effort": None,
            }
            assert detail["runners"]["coder"]["label"] == "Coding agent"
            assert detail["runners"]["coder"]["models"] == [
                "test-provider/small",
                "test-provider/large",
            ]
            assert detail["last_runner_options"] == {}
            assert detail["runners"]["coder"]["default_model"] == "test-provider/large"
            assert detail["runners"]["coder"]["default_effort"] == "medium"

            rejected = await client.post(
                f"/v1/proposals/{proposal['proposal_id']}/decision",
                json={
                    "action": "approve",
                    "runner": "coder",
                    "model": "not-allowed/model",
                    "effort": "high",
                },
            )
            assert rejected.status == 400
            assert (
                await (
                    await client.get(f"/v1/proposals/{proposal['proposal_id']}")
                ).json()
            )["status"] == "pending"

            approved = await client.post(
                f"/v1/proposals/{proposal['proposal_id']}/decision",
                json={
                    "action": "approve",
                    "runner": "coder",
                    "model": model,
                    "effort": "high",
                    "comment": "Compare current sources.",
                },
            )
            assert approved.status == 202, await approved.text()
            running = await approved.json()
            assert running["status"] == "running"
            assert "run_token_hash" not in running
            first_proposal, first_runner, first_options = await asyncio.wait_for(
                runner.calls.get(), timeout=2
            )
            assert first_runner == "coder"
            assert first_options["model"] == model
            assert first_options["effort"] == "high"
            assert first_proposal["comments"][0]["text"] == "Compare current sources."

            first_report_path = urlsplit(first_options["report_url"]).path
            first_report = await client.post(
                first_report_path,
                json={
                    "status": "started",
                    "session_ref": "https://sessions.example.invalid/failed-run",
                },
                headers={"Authorization": f"Bearer {first_options['report_token']}"},
            )
            assert first_report.status == 200
            runner.release[first_options["run_id"]].set()
            failed = None
            for _ in range(200):
                failed = await (
                    await client.get(f"/v1/proposals/{proposal['proposal_id']}")
                ).json()
                if failed["status"] == "failed":
                    break
                await asyncio.sleep(0.01)
            assert failed is not None and failed["status"] == "failed"
            assert (
                failed["runner_session_ref"]
                == "https://sessions.example.invalid/failed-run"
            )

            retry = await client.post(
                f"/v1/proposals/{proposal['proposal_id']}/decision",
                json={
                    "action": "retry",
                    "runner": "chat",
                    "comment": "Use recent sources only.",
                },
            )
            assert retry.status == 202, await retry.text()
            retry_proposal, retry_runner, retry_options = await asyncio.wait_for(
                runner.calls.get(), timeout=2
            )
            assert retry_runner == "chat"
            assert retry_proposal["comments"][-1]["text"] == "Use recent sources only."
            assert "model" not in retry_options and "effort" not in retry_options

            result_path = "Research Notes/Verified result.md"
            result_file = config.vault_dir / result_path
            result_file.parent.mkdir()
            result_file.write_text("# Verified result\n\nFindings.\n", encoding="utf-8")
            report_path = urlsplit(retry_options["report_url"]).path
            headers = {"Authorization": f"Bearer {retry_options['report_token']}"}
            started = await client.post(
                report_path,
                json={
                    "status": "started",
                    "session_ref": "https://sessions.example.invalid/successful-run",
                },
                headers=headers,
            )
            assert started.status == 200
            completed = await client.post(
                report_path,
                json={"status": "done", "result_note_path": result_path},
                headers=headers,
            )
            assert completed.status == 200
            result = await completed.json()
            assert result["status"] == "done"
            assert result["result_note_path"] == result_path
            assert (
                result["runner_session_ref"]
                == "https://sessions.example.invalid/successful-run"
            )
            runner.release[retry_options["run_id"]].set()

            job = client.server.app[STORE_KEY].get(request_id)
            indexed = (config.vault_dir / Path(job.note_path)).read_text(
                encoding="utf-8"
            )
            assert indexed.count("## Proposals") == 1
            assert indexed.count("<!-- voice-note-intake:proposals:start -->") == 1
            assert "research note — done" in indexed
            assert "[[Research Notes/Verified result]]" in indexed
            assert "A short note." in indexed
            refreshed = await (
                await client.get(f"/v1/proposals/{proposal['proposal_id']}")
            ).json()
            assert refreshed["last_runner_options"] == {
                "coder": {"model": model, "effort": "high"}
            }
            run_events = [
                event
                for event in events
                if event["title"] in {"Research note ready", "Research note failed"}
            ]
            assert [event["title"] for event in run_events].count(
                "Research note failed"
            ) == 1
            assert [event["title"] for event in run_events].count(
                "Research note ready"
            ) == 1
            success = next(
                event for event in run_events if event["title"] == "Research note ready"
            )
            assert (
                success["click"]
                == "obsidian://open?file=Research%20Notes/Verified%20result.md"
            )
            listing = await (await client.get("/v1/proposals?status=all")).json()
            assert "run_token_hash" not in listing["proposals"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_name", ["coder", "chat"])
@pytest.mark.parametrize(
    ("kind", "result_path", "title"),
    [
        ("learning_material", "Learning Materials/Intro.md", "Learning material"),
        ("project_update", "projects/Garden.md", "Project update"),
    ],
)
async def test_learning_and_project_runs_report_results_like_research_notes(
    available_config, monkeypatch, kind, result_path, title, runner_name
):
    import voice_note_intake.main as main_module

    class Proposer:
        def propose(self, _capture):
            return [{"kind": kind, "reason": "Worth doing", "content": "Do it."}]

    class FakeRunner:
        def __init__(self):
            self.calls = asyncio.Queue()
            self.finished = asyncio.Event()

        def capabilities(self):
            return {
                "coder": {
                    "label": "Coding agent",
                    "available": True,
                    "models": ["test-provider/small"],
                    "efforts": ["medium"],
                },
                "chat": {"label": "Chat assistant", "available": True},
            }

        async def run(self, proposal, runner, options):
            await self.calls.put((proposal, runner, options))
            await self.finished.wait()

    runner = FakeRunner()
    monkeypatch.setattr(main_module, "create_proposer", lambda _config: Proposer())
    monkeypatch.setattr(main_module, "create_runner", lambda _config: runner)
    remote, events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(TestServer(create_app(config))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            (proposal,) = await wait_for_proposals(client, 1)
            assert proposal["kind"] == kind
            decision = {"action": "approve", "runner": runner_name}
            if runner_name == "coder":
                decision |= {"model": "test-provider/small", "effort": "medium"}
            approved = await client.post(
                f"/v1/proposals/{proposal['proposal_id']}/decision", json=decision
            )
            assert approved.status == 202, await approved.text()
            called, called_runner, options = await asyncio.wait_for(
                runner.calls.get(), timeout=2
            )
            assert (called["kind"], called_runner) == (kind, runner_name)

            note_path = client.server.app[STORE_KEY].get(request_id).note_path
            result = config.vault_dir / result_path
            result.parent.mkdir(exist_ok=True)
            result.write_text(
                f"---\nproposal_id: {proposal['proposal_id']}\n---\n\n"
                f"# {title}\n\n[[{Path(note_path).with_suffix('').as_posix()}]]\n",
                encoding="utf-8",
            )
            report_path = urlsplit(options["report_url"]).path
            headers = {"Authorization": f"Bearer {options['report_token']}"}
            done = await client.post(
                report_path,
                json={"status": "done", "result_note_path": result_path},
                headers=headers,
            )
            assert done.status == 200, await done.text()
            finished = await done.json()
            assert finished["status"] == "done"
            assert finished["result_note_path"] == result_path

            indexed = (config.vault_dir / Path(note_path)).read_text(encoding="utf-8")
            assert f"{title.lower()} — done" in indexed
            assert f"[[{Path(result_path).with_suffix('').as_posix()}]]" in indexed
            ready = [event for event in events if event["title"] == f"{title} ready"]
            assert len(ready) == 1
            assert result_path in ready[0]["message"]
            runner.finished.set()


@pytest.mark.asyncio
async def test_browser_offers_runners_for_learning_and_project_updates(
    available_config, monkeypatch
):
    import voice_note_intake.main as main_module

    playwright_api = pytest.importorskip("playwright.async_api")

    class Proposer:
        def propose(self, _capture):
            return [
                {"kind": "learning_material", "reason": "Learn", "content": "Teach."},
                {"kind": "project_update", "reason": "Update", "content": "Add."},
            ]

    class FakeRunner:
        def capabilities(self):
            return {
                "coder": {
                    "label": "Coding agent",
                    "available": True,
                    "models": ["test-provider/small"],
                    "efforts": ["medium"],
                },
                "chat": {"label": "Chat assistant", "available": True},
            }

        async def run(self, _proposal, _runner, _options):
            return None

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: Proposer())
    monkeypatch.setattr(main_module, "create_runner", lambda _config: FakeRunner())
    remote, _events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(TestServer(create_app(config))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            proposals = await wait_for_proposals(client, 2)
            async with playwright_api.async_playwright() as playwright:
                executable = Path(playwright.chromium.executable_path)
                if not executable.is_file():
                    pytest.skip("Playwright Chromium is not installed")
                browser = await playwright.chromium.launch(headless=True)
                try:
                    page = await browser.new_page()
                    for proposal in proposals:
                        await page.goto(
                            str(
                                client.make_url(f"/proposals/{proposal['proposal_id']}")
                            )
                        )
                        await page.get_by_text(
                            proposal["kind"].replace("_", " ").capitalize()
                        ).first.wait_for()
                        await page.get_by_role(
                            "button", name="Approve with Coding agent"
                        ).wait_for()
                        await page.get_by_label("Run with").select_option("chat")
                        await page.get_by_role(
                            "button", name="Approve with Chat assistant"
                        ).wait_for()
                        assert (
                            await page.get_by_role(
                                "button", name="Approve", exact=True
                            ).count()
                            == 0
                        )
                finally:
                    await browser.close()


@pytest.mark.asyncio
async def test_scheduler_fails_stale_research_run(available_config, monkeypatch):
    import voice_note_intake.main as main_module

    class Proposer:
        def propose(self, _capture):
            return [
                {
                    "kind": "research_note",
                    "reason": "Check a claim",
                    "content": "Research the claim.",
                }
            ]

    class FakeRunner:
        def __init__(self):
            self.calls = asyncio.Queue()
            self.release = {}

        def capabilities(self):
            return {
                "coder": {
                    "available": True,
                    "models": ["test-provider/large"],
                    "efforts": ["medium"],
                    "default_model": "test-provider/large",
                    "default_effort": "medium",
                }
            }

        async def run(self, _proposal, _runner, options):
            finished = asyncio.Event()
            self.release[options["run_id"]] = finished
            await self.calls.put(options)
            await finished.wait()

    runner = FakeRunner()
    monkeypatch.setattr(main_module, "create_proposer", lambda _config: Proposer())
    monkeypatch.setattr(main_module, "create_runner", lambda _config: runner)
    remote, events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            proposal_run_stale_seconds=60,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(TestServer(create_app(config))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            (proposal,) = await wait_for_proposals(client, 1)
            response = await client.post(
                f"/v1/proposals/{proposal['proposal_id']}/decision",
                json={
                    "action": "approve",
                    "runner": "coder",
                    "model": "test-provider/large",
                    "effort": "medium",
                },
            )
            assert response.status == 202
            options = await asyncio.wait_for(runner.calls.get(), timeout=2)
            scheduler = client.server.app[main_module.PROPOSAL_SCHEDULER_KEY]
            scheduler.clock = lambda: datetime.now(UTC) + timedelta(seconds=120)
            await scheduler.run_once()

            failed = await (
                await client.get(f"/v1/proposals/{proposal['proposal_id']}")
            ).json()
            assert failed["status"] == "failed"
            assert "stale-run timeout of 60 seconds" in failed["run_error"]
            runner.release[options["run_id"]].set()
            failure_events = [
                event for event in events if event["title"] == "Research note failed"
            ]
            assert len(failure_events) == 1
            job = client.server.app[STORE_KEY].get(request_id)
            indexed = (config.vault_dir / Path(job.note_path)).read_text(
                encoding="utf-8"
            )
            assert "research note — failed" in indexed


@pytest.mark.asyncio
async def test_browser_preselects_last_runner_choices(available_config, monkeypatch):
    import voice_note_intake.main as main_module

    playwright_api = pytest.importorskip("playwright.async_api")

    class Proposer:
        def propose(self, _capture):
            return [
                {
                    "kind": "research_note",
                    "reason": "First research",
                    "content": "Research the first topic.",
                },
                {
                    "kind": "research_note",
                    "reason": "Second research",
                    "content": "Research the second topic.",
                },
            ]

    class FakeRunner:
        def __init__(self):
            self.calls = []

        def capabilities(self):
            return {
                "coder": {
                    "label": "Coding agent",
                    "available": True,
                    "models": ["test-provider/small", "test-provider/large"],
                    "efforts": ["medium", "high"],
                    "default_model": "test-provider/large",
                    "default_effort": "medium",
                },
                "chat": {"label": "Chat assistant", "available": False},
            }

        async def run(self, _proposal, _runner, options):
            self.calls.append(options)

    runner = FakeRunner()
    monkeypatch.setattr(main_module, "create_proposer", lambda _config: Proposer())
    monkeypatch.setattr(main_module, "create_runner", lambda _config: runner)
    remote, _events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(TestServer(create_app(config))) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            proposals = await wait_for_proposals(client, 2)
            first = next(
                item for item in proposals if item["reason"] == "First research"
            )
            second = next(
                item for item in proposals if item["reason"] == "Second research"
            )
            approved = await client.post(
                f"/v1/proposals/{first['proposal_id']}/decision",
                json={
                    "action": "approve",
                    "runner": "coder",
                    "model": "test-provider/small",
                    "effort": "high",
                },
            )
            assert approved.status == 202
            failed = None
            for _ in range(200):
                failed = await (
                    await client.get(f"/v1/proposals/{first['proposal_id']}")
                ).json()
                if failed["status"] == "failed":
                    break
                await asyncio.sleep(0.01)
            assert failed is not None and failed["status"] == "failed"

            async with playwright_api.async_playwright() as playwright:
                executable = Path(playwright.chromium.executable_path)
                if not executable.is_file():
                    pytest.skip("Playwright Chromium is not installed")
                browser = await playwright.chromium.launch(headless=True)
                try:
                    page = await browser.new_page()
                    await page.goto(
                        str(client.make_url(f"/proposals/{second['proposal_id']}"))
                    )
                    model = page.get_by_label("Model")
                    effort = page.get_by_label("Effort")
                    await model.wait_for()
                    assert await model.input_value() == "test-provider/small"
                    assert await effort.input_value() == "high"
                    assert await model.locator("option").all_text_contents() == [
                        "test-provider/small",
                        "test-provider/large",
                    ]
                    # Only one runner is available, so there is nothing to choose.
                    assert await page.get_by_label("Run with").count() == 0
                    await page.get_by_role("button", name="Approve", exact=True).click()
                    await page.get_by_text("Run started.").wait_for()
                    for _ in range(200):
                        if len(runner.calls) == 2:
                            break
                        await asyncio.sleep(0.01)
                    assert len(runner.calls) == 2
                    assert runner.calls[1]["model"] == "test-provider/small"
                    assert runner.calls[1]["effort"] == "high"
                finally:
                    await browser.close()


GENERIC_RUNNERS = {
    "alpha": {
        "label": "Alpha agent",
        "available": True,
        "models": ["a-1", "a-2"],
        "efforts": ["low", "high"],
        "default_model": "a-2",
        "default_effort": "high",
    },
    "beta": {"label": "Beta", "available": True, "models": ["b-1", "b-2"]},
    "plain": {"label": "Plain assistant", "available": True},
    "offline": {"label": "Offline tool", "available": False, "models": ["o-1"]},
}


class StubRunnerPlugin:
    """A runner plug-in with fixed capabilities that records the runs it is given."""

    def __init__(self, capabilities):
        self._capabilities = capabilities
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def capabilities(self):
        return self._capabilities

    async def run(self, _proposal, runner, options):
        self.calls.append((runner, dict(options)))


class ResearchProposer:
    def __init__(self, count: int = 1):
        self.count = count

    def propose(self, _capture):
        return [
            {
                "kind": "research_note",
                "reason": f"Research {number}",
                "content": "Research it.",
            }
            for number in range(self.count)
        ]


@contextlib.asynccontextmanager
async def intake_with(available_config, monkeypatch, *, runner, proposer):
    import voice_note_intake.main as main_module

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: proposer)
    monkeypatch.setattr(main_module, "create_runner", lambda _config: runner)
    remote, _events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(TestServer(create_app(config))) as client:
            yield client, config


async def capture_with_proposals(client: TestClient, count: int):
    request_id = str(uuid.uuid4())
    await submit_typed(client, request_id)
    assert (await wait_for_job(client, request_id))["status"] == "completed"
    return request_id, await wait_for_proposals(client, count)


def runner_service(capabilities) -> ProposalRunner:
    plugin = None if capabilities is None else StubRunnerPlugin(capabilities)
    return ProposalRunner(None, None, None, plugin, None)


def test_capabilities_offer_any_runner_names_with_labels_and_choices():
    service = runner_service(
        {
            "alpha": {
                **GENERIC_RUNNERS["alpha"],
                "efforts": ("low", "high"),
                "key": "x",
            },
            "unlabelled": {"available": 1},
        }
    )

    assert service.capabilities() == {
        "alpha": {
            "label": "Alpha agent",
            "available": True,
            "models": ["a-1", "a-2"],
            "efforts": ["low", "high"],
            "default_model": "a-2",
            "default_effort": "high",
        },
        "unlabelled": {
            "label": "unlabelled",
            "available": False,
            "models": [],
            "efforts": [],
            "default_model": None,
            "default_effort": None,
        },
    }
    assert runner_service(None).capabilities() == {}


@pytest.mark.parametrize(
    ("capabilities", "message"),
    [
        (["alpha"], "must be an object"),
        ({"": {"available": True}}, "runner names"),
        ({"alpha": "yes"}, "alpha runner capabilities must be an object"),
        ({"alpha": {"label": " "}}, "alpha runner label must be text"),
        ({"alpha": {"models": "a-1"}}, "alpha runner models must be a list of text"),
        ({"alpha": {"efforts": ["low", 3]}}, "alpha runner efforts must be a list"),
        (
            {"alpha": {"models": ["a-1"], "default_model": "a-2"}},
            "default_model must be one of its models",
        ),
        (
            {"alpha": {"default_effort": "low"}},
            "default_effort must be one of its efforts",
        ),
    ],
)
def test_malformed_capabilities_are_refused(capabilities, message):
    with pytest.raises(ValueError, match=message):
        runner_service(capabilities).capabilities()


@pytest.mark.parametrize(
    ("runner", "model", "effort", "message"),
    [
        ("missing", None, None, "unknown runner"),
        ("offline", "o-1", None, "Offline tool runner is unavailable"),
        ("alpha", "a-3", "low", "model is not allowed by the Alpha agent runner"),
        ("alpha", "a-1", "max", "effort is not allowed by the Alpha agent runner"),
        ("alpha", None, "low", "model is not allowed"),
        ("alpha", "a-1", None, "effort is not allowed"),
        ("beta", "b-1", "low", "Beta runner has no effort choices"),
        ("plain", "a-1", None, "Plain assistant runner has no model choices"),
        ("plain", None, "low", "Plain assistant runner has no effort choices"),
    ],
)
def test_choices_outside_the_runner_declared_lists_are_refused(
    runner, model, effort, message
):
    with pytest.raises(ProposalRunError, match=message):
        runner_service(GENERIC_RUNNERS).validate_options(runner, model, effort)
    with pytest.raises(ProposalRunError, match="no runner plug-in is configured"):
        runner_service(None).validate_options(runner, model, effort)


def test_choices_the_runner_declares_are_accepted():
    service = runner_service(GENERIC_RUNNERS)

    assert service.validate_options("alpha", "a-1", "low") == ("a-1", "low")
    assert service.validate_options("beta", "b-2", None) == ("b-2", None)
    assert service.validate_options("plain", None, None) == (None, None)


@pytest.mark.asyncio
async def test_decisions_naming_runners_or_choices_the_plugin_lacks_are_refused(
    available_config, monkeypatch
):
    plugin = StubRunnerPlugin(GENERIC_RUNNERS)
    async with intake_with(
        available_config, monkeypatch, runner=plugin, proposer=ResearchProposer()
    ) as (client, _config):
        _request_id, (proposal,) = await capture_with_proposals(client, 1)
        url = f"/v1/proposals/{proposal['proposal_id']}/decision"
        for choice in (
            {},
            {"runner": "missing"},
            {"runner": "offline", "model": "o-1"},
            {"runner": "alpha", "model": "a-1"},
            {"runner": "alpha", "effort": "low"},
            {"runner": "alpha", "model": "a-3", "effort": "low"},
            {"runner": "alpha", "model": "a-1", "effort": "max"},
            {"runner": "beta", "model": "b-1", "effort": "low"},
            {"runner": "plain", "model": "a-1"},
            {"runner": ["alpha"]},
            {"runner": "alpha", "model": 3, "effort": "low"},
        ):
            refused = await client.post(url, json={"action": "approve", **choice})
            assert refused.status == 400, (choice, await refused.text())
        pending = await (
            await client.get(f"/v1/proposals/{proposal['proposal_id']}")
        ).json()
        assert pending["status"] == "pending"
        assert plugin.calls == []

        started = await client.post(url, json={"action": "approve", "runner": "plain"})
        assert started.status == 202, await started.text()
        for _ in range(200):
            failed = await (
                await client.get(f"/v1/proposals/{proposal['proposal_id']}")
            ).json()
            if failed["status"] == "failed":
                break
            await asyncio.sleep(0.01)
        # The stub returns without reporting, which fails the run.
        assert failed["run_error"] == "Runner exited without reporting a result."
        assert [(runner, set(options)) for runner, options in plugin.calls] == [
            ("plain", {"run_id", "report_token", "report_url"})
        ]


@pytest.mark.asyncio
async def test_approving_without_a_runner_plugin_records_the_decision(
    available_config, monkeypatch
):
    async with intake_with(
        available_config, monkeypatch, runner=None, proposer=ResearchProposer(2)
    ) as (client, config):
        request_id, proposals = await capture_with_proposals(client, 2)
        first, second = sorted(proposals, key=lambda item: item["reason"])
        detail = await (
            await client.get(f"/v1/proposals/{first['proposal_id']}")
        ).json()
        assert detail["runners"] == {}

        approved = await client.post(
            f"/v1/proposals/{first['proposal_id']}/decision",
            json={"action": "approve", "comment": "Worth doing."},
        )
        assert approved.status == 200, await approved.text()
        recorded = await approved.json()
        assert recorded["status"] == "approved"
        assert recorded["runner"] is None
        assert recorded["comments"][0]["text"] == "Worth doing."
        note = (
            config.vault_dir / client.server.app[STORE_KEY].get(request_id).note_path
        ).read_text(encoding="utf-8")
        assert "research note — approved" in note
        again = await client.post(
            f"/v1/proposals/{first['proposal_id']}/decision",
            json={"action": "approve"},
        )
        assert again.status == 409

        named = await client.post(
            f"/v1/proposals/{second['proposal_id']}/decision",
            json={"action": "approve", "runner": "alpha"},
        )
        assert named.status == 400
        assert "no runner plug-in is configured" in await named.text()
        untouched = await (
            await client.get(f"/v1/proposals/{second['proposal_id']}")
        ).json()
        assert untouched["status"] == "pending"


@pytest.mark.asyncio
async def test_browser_builds_runner_controls_from_capabilities(
    available_config, monkeypatch
):
    playwright_api = pytest.importorskip("playwright.async_api")
    plugin = StubRunnerPlugin(GENERIC_RUNNERS)
    async with intake_with(
        available_config, monkeypatch, runner=plugin, proposer=ResearchProposer()
    ) as (client, _config):
        _request_id, (proposal,) = await capture_with_proposals(client, 1)
        async with playwright_api.async_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                pytest.skip("Playwright Chromium is not installed")
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.goto(
                    str(client.make_url(f"/proposals/{proposal['proposal_id']}"))
                )
                run_with = page.get_by_label("Run with")
                model, effort = page.get_by_label("Model"), page.get_by_label("Effort")
                await run_with.wait_for()
                assert await run_with.locator("option").all_text_contents() == [
                    "Alpha agent",
                    "Beta",
                    "Plain assistant",
                ]
                assert await model.input_value() == "a-2"
                assert await effort.input_value() == "high"
                assert await model.locator("option").all_text_contents() == [
                    "a-1",
                    "a-2",
                ]
                await page.get_by_role(
                    "button", name="Approve with Alpha agent"
                ).wait_for()
                await run_with.select_option("plain")
                await page.get_by_role(
                    "button", name="Approve with Plain assistant"
                ).wait_for()
                assert await model.count() == await effort.count() == 0
                await run_with.select_option("beta")
                assert await model.input_value() == "b-1"
                assert await effort.count() == 0
                await model.select_option("b-2")
                await page.get_by_role("button", name="Approve with Beta").click()
                await page.get_by_text("Run started.").wait_for()
                for _ in range(200):
                    detail = await (
                        await client.get(f"/v1/proposals/{proposal['proposal_id']}")
                    ).json()
                    if detail["status"] == "failed":
                        break
                    await asyncio.sleep(0.01)
                assert plugin.calls[0][0] == "beta"
                assert plugin.calls[0][1]["model"] == "b-2"
                assert "effort" not in plugin.calls[0][1]

                # The failed run waits on the timeline, and can be retried or skipped.
                await page.get_by_text("The run failed").wait_for(timeout=10000)
                await page.get_by_role("link", name="Review run").click()
                await run_with.select_option("beta")
                await page.get_by_role("button", name="Retry with Beta").wait_for()
                assert await model.input_value() == "b-2"
                assert await page.get_by_role("button", name="Revise").count() == 0
                await page.get_by_role("button", name="Skip").click()
                await page.get_by_role("button", name="Skip proposal").click()
                await page.get_by_text("You skipped it").wait_for()
                assert (
                    await (
                        await client.get(f"/v1/proposals/{proposal['proposal_id']}")
                    ).json()
                )["status"] == "skipped"
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_browser_approve_without_a_runner_plugin_records_the_decision(
    available_config, monkeypatch
):
    playwright_api = pytest.importorskip("playwright.async_api")
    async with intake_with(
        available_config, monkeypatch, runner=None, proposer=ResearchProposer()
    ) as (client, _config):
        _request_id, (proposal,) = await capture_with_proposals(client, 1)
        async with playwright_api.async_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                pytest.skip("Playwright Chromium is not installed")
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.goto(
                    str(client.make_url(f"/proposals/{proposal['proposal_id']}"))
                )
                await page.get_by_text(
                    "approving only records your decision"
                ).wait_for()
                assert await page.get_by_label("Run with").count() == 0
                await page.get_by_role("button", name="Approve", exact=True).click()
                await page.get_by_text("Proposal approved").wait_for()
                saved = await (
                    await client.get(f"/v1/proposals/{proposal['proposal_id']}")
                ).json()
                assert saved["status"] == "approved"
                assert saved["runner"] is None
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_browser_links_only_web_session_references(available_config, monkeypatch):
    playwright_api = pytest.importorskip("playwright.async_api")
    async with intake_with(
        available_config,
        monkeypatch,
        runner=StubRunnerPlugin(GENERIC_RUNNERS),
        proposer=ResearchProposer(),
    ) as (client, _config):
        _request_id, (proposal,) = await capture_with_proposals(client, 1)
        store = client.server.app[STORE_KEY]
        token_hash = hashlib.sha256(b"token").hexdigest()
        run_id = str(uuid.uuid4())
        assert store.start_proposal_run(
            proposal["proposal_id"], "plain", None, None, run_id, token_hash
        )
        async with playwright_api.async_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                pytest.skip("Playwright Chromium is not installed")
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                for reference, linked in (
                    ("workbench://session/1", False),
                    ("not a url", False),
                    ("https://sessions.example.invalid/run/1", True),
                    ("file:///tmp/session-1.log", False),
                ):
                    store.report_proposal_run(
                        proposal["proposal_id"],
                        run_id,
                        token_hash,
                        "started",
                        session_ref=reference,
                    )
                    await page.goto(
                        str(client.make_url(f"/proposals/{proposal['proposal_id']}"))
                    )
                    await page.get_by_text("Research note, running").wait_for()
                    link = page.get_by_role("link", name="Open run")
                    assert await link.count() == (1 if linked else 0), reference
                    if linked:
                        assert await link.get_attribute("href") == reference
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_revision_replaces_proposal_and_records_owner_comment(
    available_config, monkeypatch
):
    import voice_note_intake.main as main_module

    now = datetime(2030, 1, 1, tzinfo=UTC)
    calls = []

    class Proposer:
        def propose(self, capture):
            calls.append(capture)
            if len(calls) == 1:
                return [
                    {
                        "kind": "research_note",
                        "reason": "Explore the idea.",
                        "content": "Research the idea.",
                    }
                ]
            return [
                {
                    "kind": "reminder",
                    "reason": "Come back to the idea.",
                    "content": "Review the research.",
                    "proposed_at": "2030-01-03T12:00:00+00:00",
                }
            ]

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: Proposer())
    remote, events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(
            TestServer(create_app(config, clock=lambda: now))
        ) as client:
            request_id = str(uuid.uuid4())
            await submit_typed(client, request_id)
            assert (await wait_for_job(client, request_id))["status"] == "completed"
            (old,) = await wait_for_proposals(client, 1)
            response = await client.post(
                f"/v1/proposals/{old['proposal_id']}/decision",
                json={"action": "revise", "comment": "Make this a reminder."},
            )
            assert response.status == 200, await response.text()
            replacement = await response.json()
            revised = await (
                await client.get(f"/v1/proposals/{old['proposal_id']}")
            ).json()
            assert revised["status"] == "revised"
            assert revised["comments"][0]["text"] == "Make this a reminder."
            assert replacement["kind"] == "reminder"
            assert replacement["request_id"] == request_id
            assert replacement["revises_proposal_id"] == old["proposal_id"]
            assert calls[1].proposal_comment == "Make this a reminder."
            assert calls[1].proposal_history[0]["comments"][0]["text"] == (
                "Make this a reminder."
            )
            proposal_events = [
                event for event in events if event["title"].startswith("Proposal:")
            ]
            assert len(proposal_events) == 2
            assert len({event["click"] for event in proposal_events}) == 2


@pytest.mark.asyncio
async def test_expiry_and_expired_approvals_preserve_runner_rules(
    available_config, monkeypatch
):
    import voice_note_intake.main as main_module
    from voice_note_intake.main import PROPOSAL_SCHEDULER_KEY

    monkeypatch.setattr(
        main_module,
        "create_proposer",
        lambda _config: type("P", (), {"propose": lambda *_: []})(),
    )
    monkeypatch.setattr(main_module, "create_runner", lambda _config: None)
    now = [datetime(2030, 1, 1, tzinfo=UTC)]
    remote, events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        app = create_app(config, clock=lambda: now[0])
        store = app[STORE_KEY]
        request_id = str(uuid.uuid4())
        (expired_research,) = store.create_proposals(
            request_id,
            [
                {
                    "kind": "research_note",
                    "reason": "Old research",
                    "content": "Research this.",
                }
            ],
            now=now[0] - timedelta(days=15),
        )
        (reminder,) = store.create_proposals(
            request_id,
            [
                {
                    "kind": "reminder",
                    "reason": "Return later.",
                    "content": "Read this again.",
                    "proposed_at": "2030-01-01T01:00:00+00:00",
                }
            ],
            now=now[0] - timedelta(days=1),
        )
        (active,) = store.create_proposals(
            request_id,
            [{"kind": "project_update", "reason": "Current", "content": "Keep it."}],
            now=now[0],
        )
        async with TestClient(TestServer(app)) as client:
            scheduler = app[PROPOSAL_SCHEDULER_KEY]
            await scheduler.run_once()
            expired = await (
                await client.get(f"/v1/proposals/{expired_research['proposal_id']}")
            ).json()
            assert expired["status"] == "expired"
            assert expired["owner_signal"] == "weak_not_interested"

            unavailable = await client.post(
                f"/v1/proposals/{expired_research['proposal_id']}/decision",
                json={
                    "action": "approve",
                    "runner": "coder",
                    "model": "test-provider/model",
                    "effort": "medium",
                },
            )
            assert unavailable.status == 400
            assert "no runner plug-in is configured" in await unavailable.text()
            still_expired = store.get_proposal(expired_research["proposal_id"])
            assert still_expired["status"] == "expired"
            assert still_expired["owner_signal"] == "weak_not_interested"

            # With no runner plug-in an expired proposal can still be approved: the
            # decision is recorded and nothing runs.
            recorded = await client.post(
                f"/v1/proposals/{expired_research['proposal_id']}/decision",
                json={"action": "approve", "comment": "Still interesting."},
            )
            assert recorded.status == 200, await recorded.text()
            approved_research = store.get_proposal(expired_research["proposal_id"])
            assert approved_research["status"] == "approved"
            assert approved_research["runner"] is None
            assert approved_research["comments"][0]["text"] == "Still interesting."

            now[0] += timedelta(hours=1)
            await scheduler.run_once()
            past = await (await client.get("/v1/proposals?status=past")).json()
            assert {item["proposal_id"] for item in past["proposals"]} == {
                expired_research["proposal_id"],
                reminder["proposal_id"],
            }
            missing_time = await client.post(
                f"/v1/proposals/{reminder['proposal_id']}/decision",
                json={"action": "approve"},
            )
            assert missing_time.status == 400
            approved_reminder = await client.post(
                f"/v1/proposals/{reminder['proposal_id']}/decision",
                json={
                    "action": "approve",
                    "proposed_at": "2030-01-01T03:00:00+00:00",
                },
            )
            assert approved_reminder.status == 200
            now[0] += timedelta(hours=2)
            await scheduler.run_once()
            done = store.get_proposal(reminder["proposal_id"])
            assert done["status"] == "done"
            reminder_events = [
                event for event in events if event["title"] == "Reminder"
            ]
            assert len(reminder_events) == 1
            assert request_id in reminder_events[0]["click"]
            assert store.get_proposal(active["proposal_id"])["status"] == "pending"


@pytest.mark.asyncio
async def test_browser_needs_you_count_and_expired_reminder_approval(
    available_config, monkeypatch
):
    playwright_api = pytest.importorskip("playwright.async_api")
    import voice_note_intake.main as main_module
    from voice_note_intake.main import PROPOSAL_SCHEDULER_KEY

    monkeypatch.setattr(
        main_module,
        "create_proposer",
        lambda _config: type("P", (), {"propose": lambda *_: []})(),
    )
    monkeypatch.setattr(main_module, "create_runner", lambda _config: None)
    now = datetime(2030, 1, 1, tzinfo=UTC)
    remote, _events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        app = create_app(config, clock=lambda: now)
        store = app[STORE_KEY]
        request_id = str(uuid.uuid4())
        (expired_note,) = store.create_proposals(
            request_id,
            [
                {
                    "kind": "research_note",
                    "reason": "Expired idea",
                    "content": "Research.",
                }
            ],
            now=now - timedelta(days=15),
        )
        (expired_reminder,) = store.create_proposals(
            request_id,
            [
                {
                    "kind": "reminder",
                    "reason": "Expired reminder",
                    "content": "Review this again.",
                    "proposed_at": "2029-12-31T23:00:00+00:00",
                }
            ],
            now=now - timedelta(days=1),
        )
        (pending,) = store.create_proposals(
            request_id,
            [
                {
                    "kind": "project_update",
                    "reason": "Still pending",
                    "content": "Keep it.",
                }
            ],
            now=now,
        )
        store.expire_pending_proposals(now, config.proposal_expiry_days)
        async with TestClient(TestServer(app)) as client:
            scheduler = app[PROPOSAL_SCHEDULER_KEY]
            await scheduler.run_once()
            async with playwright_api.async_playwright() as playwright:
                executable = Path(playwright.chromium.executable_path)
                if not executable.is_file():
                    pytest.skip("Playwright Chromium is not installed")
                browser = await playwright.chromium.launch()
                try:
                    page = await browser.new_page(timezone_id="UTC")

                    requests = 0

                    async def slow_list(route):
                        nonlocal requests
                        requests += 1
                        await asyncio.sleep(0.3)
                        await route.continue_()

                    # A slow server lets focus and visibility refreshes overlap
                    # the initial one, as on a phone opening the app.
                    await page.route("**/v1/proposals?status=all", slow_list)
                    await page.goto(str(client.make_url("/")))
                    await page.evaluate(
                        "window.dispatchEvent(new Event('focus'));"
                        "document.dispatchEvent(new Event('visibilitychange'));"
                        "window.dispatchEvent(new Event('focus'));"
                    )
                    await page.get_by_label("1 need you").wait_for()
                    assert requests <= 2
                    await page.get_by_role("link", name="History").click()
                    await page.get_by_role("heading", name="1 needs you").wait_for()
                    await page.locator("#history-list a").click()
                    # The timeline names each proposal, as the note has several.
                    steps = page.locator("#note-steps li")
                    await (
                        steps.filter(has_text="Expired reminder")
                        .get_by_role("link", name="Review proposal")
                        .click()
                    )
                    await page.get_by_text("Reminder, expired").wait_for()
                    time_input = page.get_by_label("Remind me")
                    assert await time_input.input_value() == ""
                    assert await page.get_by_role("button", name="Skip").count() == 0
                    approve = page.get_by_role("button", name="Set reminder")
                    await approve.click()
                    await page.get_by_text("Choose a time for the reminder.").wait_for()
                    await time_input.fill("2030-01-01T02:00")
                    await approve.click()
                    await page.get_by_text(
                        "Reminder set for Jan 1, 2030, 2:00 AM"
                    ).wait_for()
                    # History keeps the chosen tab when coming back from a note.
                    await page.goto(str(client.make_url("/history")))
                    await page.get_by_role("button", name="All", exact=True).click()
                    await page.locator("#history-list a").click()
                    await page.get_by_text("Expired reminder").wait_for()
                    await page.go_back()
                    await page.locator('[data-tab="all"][aria-pressed="true"]').wait_for()
                    assert (
                        store.get_proposal(expired_reminder["proposal_id"])["status"]
                        == "approved"
                    )
                    assert (
                        store.get_proposal(expired_note["proposal_id"])["status"]
                        == "expired"
                    )
                    assert (
                        store.get_proposal(pending["proposal_id"])["status"]
                        == "pending"
                    )
                finally:
                    await browser.close()


@pytest.mark.asyncio
async def test_manual_note_research_proposal_runs_without_capture_id(
    available_config, monkeypatch
):
    import voice_note_intake.main as main_module

    class Proposer:
        def propose(self, _capture):
            return []

    class FakeRunner:
        def __init__(self):
            self.calls = asyncio.Queue()
            self.release = asyncio.Event()

        def capabilities(self):
            return {
                "coder": {
                    "available": True,
                    "models": ["test-provider/model"],
                    "efforts": ["medium"],
                }
            }

        async def run(self, proposal, runner, options):
            await self.calls.put((proposal, runner, options))
            await self.release.wait()

    runner = FakeRunner()
    monkeypatch.setattr(main_module, "create_proposer", lambda _config: Proposer())
    monkeypatch.setattr(main_module, "create_runner", lambda _config: runner)
    source = available_config.vault_dir / "projects" / "source.md"
    source.parent.mkdir()
    source.write_text("# Source note\n\nReference material.\n", encoding="utf-8")
    remote, _events = await fake_dependencies()
    async with TestServer(remote) as remote_server:
        config = replace(
            available_config,
            llm_url=str(remote_server.make_url("/llm")),
            asr_url=str(remote_server.make_url("/asr")),
            ntfy_url=str(remote_server.make_url("/ntfy")),
        )
        async with TestClient(TestServer(create_app(config))) as client:
            store = client.server.app[STORE_KEY]
            (proposal,) = store.create_proposals(
                None,
                [
                    {
                        "kind": "research_note",
                        "reason": "Research the source.",
                        "content": "Compare this topic with recent sources.",
                    }
                ],
                note_path="projects/source.md",
            )
            approved = await client.post(
                f"/v1/proposals/{proposal['proposal_id']}/decision",
                json={
                    "action": "approve",
                    "runner": "coder",
                    "model": "test-provider/model",
                    "effort": "medium",
                },
            )
            assert approved.status == 202, await approved.text()
            captured, runner_name, options = await asyncio.wait_for(
                runner.calls.get(), timeout=2
            )
            assert runner_name == "coder"
            assert captured["capture"]["job"].form == "vault_note"
            assert captured["capture"]["note_text"] == (
                "# Source note\n\nReference material.\n"
            )

            result_path = "Research Notes/Source research.md"
            result = config.vault_dir / result_path
            result.parent.mkdir()
            result.write_text("# Research\n\nFindings.\n", encoding="utf-8")
            try:
                report_path = urlsplit(options["report_url"]).path
                completed = await client.post(
                    report_path,
                    json={"status": "done", "result_note_path": result_path},
                    headers={"Authorization": f"Bearer {options['report_token']}"},
                )
                assert completed.status == 200, await completed.text()
                assert (await completed.json())["status"] == "done"
            finally:
                runner.release.set()
