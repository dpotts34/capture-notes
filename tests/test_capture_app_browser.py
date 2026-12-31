from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from aiohttp import ClientSession, FormData, web
from aiohttp.test_utils import TestServer

playwright_api = pytest.importorskip("playwright.async_api")
async_playwright = playwright_api.async_playwright


@pytest.fixture
def available_config(tmp_path: Path):
    from voice_note_intake.config import Config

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
    )


async def fake_services():
    remote = web.Application()

    async def asr(_request):
        return web.json_response({"text": "unused by typed notes"})

    async def llm(request):
        if "response_format" not in await request.json():
            return web.json_response(
                {"choices": [{"message": {"content": "Heard, then cleaned up."}}]}
            )
        return web.json_response(
            {
                "choices": [
                    {
                        "message": {
                            "content": '{"title":"Typed browser capture","body":"Saved typed text.","tags":["capture"],"summary":"A typed capture."}'
                        }
                    }
                ]
            }
        )

    async def ntfy(_request):
        return web.json_response({"id": "browser-event"})

    async def ntfy_history(_request):
        return web.Response(text="")

    remote.router.add_post("/asr", asr)
    remote.router.add_post("/llm", llm)
    remote.router.add_post("/ntfy", ntfy)
    remote.router.add_get("/ntfy/json", ntfy_history)
    return remote


@pytest.mark.asyncio
async def test_proposal_page_shows_file_session_reference_as_text(available_config, monkeypatch):
    import voice_note_intake.main as main_module
    from voice_note_intake.api import STORE_KEY
    from voice_note_intake.main import create_app

    class IdleProposer:
        def propose(self, _capture):
            return []

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: IdleProposer())
    app = create_app(available_config)
    store = app[STORE_KEY]
    request_id = "17c1f5bb-5f12-4a4b-b760-0e451d324c52"
    session_ref = "file:///tmp/proposer-session.jsonl"
    proposal = store.create_proposals(
        request_id,
        [
            {
                "kind": "research_note",
                "reason": "Explore the related idea.",
                "content": "Research the idea.",
                "proposed_at": None,
                "proposer_session_ref": session_ref,
            }
        ],
    )[0]
    store.mark_proposal_notified(proposal["proposal_id"], "test-notification")

    async with async_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
        if not executable.is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            async with TestServer(app) as server:
                page = await browser.new_page()
                await page.goto(
                    str(server.make_url(f"/proposals/{proposal['proposal_id']}"))
                )
                # Browsers never open file: links from a web page, so there is a
                # Copy button instead of a dead link; the long path stays hidden.
                copy = page.get_by_role("button", name="Copy proposer session reference")
                await copy.wait_for()
                reference = page.locator(".links code")
                assert await reference.text_content() == session_ref
                assert not await reference.is_visible()
                assert not await page.get_by_role(
                    "link", name="Open proposer session"
                ).is_visible()
                # When copying is refused, the text appears so it can be selected.
                await page.evaluate(
                    "() => { navigator.clipboard.writeText = () => Promise.reject(new Error('no')); }"
                )
                await copy.click()
                await reference.wait_for()
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("schemes", [(), ("myapp",)])
async def test_proposal_page_opens_app_session_links_only_when_configured(
    available_config, monkeypatch, schemes
):
    import voice_note_intake.main as main_module
    from voice_note_intake.api import STORE_KEY
    from voice_note_intake.main import create_app

    class IdleProposer:
        def propose(self, _capture):
            return []

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: IdleProposer())
    app = create_app(replace(available_config, session_link_schemes=schemes))
    store = app[STORE_KEY]
    session_ref = "myapp://agent?session=abc123"
    proposal = store.create_proposals(
        "37c1f5bb-5f12-4a4b-b760-0e451d324c52",
        [
            {
                "kind": "research_note",
                "reason": "Explore the related idea.",
                "content": "Research the idea.\nQuestions for you:\n- Which model?",
                "proposed_at": None,
                "proposer_session_ref": session_ref,
            }
        ],
    )[0]
    store.mark_proposal_notified(proposal["proposal_id"], "test-notification")

    async with async_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
        if not executable.is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            async with TestServer(app) as server:
                page = await browser.new_page()
                await page.goto(
                    str(server.make_url(f"/proposals/{proposal['proposal_id']}"))
                )
                await page.get_by_role("button", name="Copy").wait_for()
                link = page.get_by_role("link", name="Open proposer session")
                reference = page.locator(".links code")
                if schemes:
                    assert await link.get_attribute("href") == session_ref
                    assert not await reference.is_visible()
                else:
                    assert not await link.is_visible()
                    assert await reference.text_content() == session_ref
                    assert not await reference.is_visible()
                # The question sits directly above the box that answers it.
                await page.get_by_text("1 question at the end").wait_for()
                answer = page.get_by_role("region", name="Your decision")
                await answer.get_by_role("heading", name="One question for you").wait_for()
                await answer.get_by_text("Which model?").wait_for()
                await answer.get_by_role("textbox", name="Your answer").wait_for()
                assert await page.locator(".prose").inner_text() == "Research the idea."
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_proposal_page_records_a_spoken_comment(available_config, monkeypatch):
    import sqlite3

    import voice_note_intake.main as main_module
    from voice_note_intake.api import STORE_KEY
    from voice_note_intake.main import create_app

    class IdleProposer:
        def propose(self, _capture):
            return []

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: IdleProposer())
    async with async_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
        if not executable.is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch(
            args=[
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
            ]
        )
        try:
            remote = await fake_services()
            async with TestServer(remote) as fake_server:
                config = replace(
                    available_config,
                    asr_url=str(fake_server.make_url("/asr")),
                    llm_url=str(fake_server.make_url("/llm")),
                    ntfy_url=str(fake_server.make_url("/ntfy")),
                )
                app = create_app(config)
                store = app[STORE_KEY]
                proposal = store.create_proposals(
                    "27c1f5bb-5f12-4a4b-b760-0e451d324c52",
                    [
                        {
                            "kind": "research_note",
                            "reason": "Explore the related idea.",
                            "content": "Research the idea.",
                            "proposed_at": None,
                        }
                    ],
                )[0]
                store.mark_proposal_notified(
                    proposal["proposal_id"], "test-notification"
                )
                async with TestServer(app) as server:
                    page = await browser.new_page()
                    await page.goto(
                        str(server.make_url(f"/proposals/{proposal['proposal_id']}"))
                    )
                    record = page.get_by_role("button", name="Record spoken comment")
                    await record.wait_for()
                    assert await page.locator('input[type="file"]').count() == 0
                    await record.click()
                    await page.wait_for_timeout(700)
                    await page.get_by_role("button", name="Stop recording").click()
                    await page.get_by_role(
                        "button", name="Play spoken comment"
                    ).wait_for()
                    await page.get_by_role("button", name="Skip").click()
                    await page.get_by_role("button", name="Skip proposal").click()
                    await page.get_by_text("Skipped.").wait_for(timeout=15000)
                    await page.get_by_text("You skipped it").wait_for()

                db = sqlite3.connect(store.path)
                try:
                    rows = db.execute(
                        "SELECT comment_type, audio_path FROM proposal_comments "
                        "WHERE proposal_id = ?",
                        (proposal["proposal_id"],),
                    ).fetchall()
                    status = db.execute(
                        "SELECT status FROM proposals WHERE proposal_id = ?",
                        (proposal["proposal_id"],),
                    ).fetchone()[0]
                finally:
                    db.close()
                assert status == "skipped"
                assert len(rows) == 1
                assert rows[0][0] != "typed"
                assert rows[0][1]
        finally:
            await browser.close()


async def send_typed(page, text):
    await page.get_by_role("button", name="Type").click()
    await page.get_by_label("Your note").fill(text)
    await page.get_by_role("button", name="Send", exact=True).click()


async def show_all(page):
    await page.locator("[data-nav=history]").click()
    await page.get_by_role("button", name="All", exact=True).click()


def row(page, text):
    return page.locator("#history-list li").filter(has_text=text)


# Runs `work` against the app's own store on the device.
WITH_STORE = """
async work => {
  const db = await new Promise((resolve, reject) => {
    const request = indexedDB.open('capture-outbox', 1);
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  const transaction = db.transaction('captures', 'readwrite');
  const request = new Function('store', `return ${work}`)(transaction.objectStore('captures'));
  await new Promise((resolve, reject) => {
    transaction.oncomplete = resolve;
    transaction.onerror = () => reject(transaction.error);
  });
  db.close();
  return request.result;
}
"""


@pytest.mark.asyncio
async def test_capture_app_type_outbox_threads_retention_and_export(available_config):
    from voice_note_intake.main import create_app

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            remote = await fake_services()
            async with TestServer(remote) as fake_server:
                config = replace(
                    available_config,
                    asr_url=str(fake_server.make_url("/asr")),
                    llm_url=str(fake_server.make_url("/llm")),
                    ntfy_url=str(fake_server.make_url("/ntfy")),
                    capture_retention_days=30,
                )
                async with TestServer(create_app(config)) as server:
                    context = await browser.new_context(accept_downloads=True)
                    page = await context.new_page()
                    accepted: list[dict[str, Any]] = []

                    async def record_acceptance(response):
                        if (
                            response.url.endswith("/v1/voice-notes")
                            and response.status == 202
                        ):
                            accepted.append(await response.json())

                    page.on("response", record_acceptance)
                    await page.goto(str(server.make_url("/")))
                    await page.wait_for_function(
                        "navigator.serviceWorker.controller !== null", timeout=10000
                    )
                    manifest = await page.request.get(
                        str(server.make_url("/manifest.webmanifest"))
                    )
                    assert manifest.status == 200
                    assert (await manifest.json())["start_url"] == "./"

                    first_text = "A browser-created typed capture."
                    await send_typed(page, first_text)
                    # The capture screen follows what was just sent.
                    await page.get_by_role(
                        "link", name=f"Note written: {first_text}"
                    ).wait_for(timeout=20000)
                    assert accepted and accepted[0]["form"] == "typed"
                    first_thread = accepted[0]["thread_id"]
                    await page.wait_for_function(
                        "threadId => [...document.querySelector('#thread-choice').options].some(option => option.value === threadId)",
                        arg=first_thread,
                        timeout=12000,
                    )

                    # Fail one real upload at the browser boundary, then restore it and
                    # let the app retry the same queued request while it remains open.
                    second_text = "This note waits for the intake and then retries."

                    async def fail_upload(route):
                        await route.abort("failed")

                    await page.route("**/v1/voice-notes", fail_upload)
                    await page.get_by_role("button", name="Type").click()
                    await page.locator("#thread-choice").select_option(first_thread)
                    await page.get_by_label("Your note").fill(second_text)
                    await page.get_by_role("button", name="Send", exact=True).click()
                    waiting = page.get_by_role(
                        "link", name=f"Waiting to send: {second_text}"
                    )
                    await waiting.wait_for(timeout=10000)
                    await waiting.click()
                    await page.get_by_text(
                        "It will send when the intake is reachable", exact=False
                    ).wait_for()
                    await page.unroute("**/v1/voice-notes", fail_upload)
                    await page.get_by_text("Note written", exact=True).wait_for(
                        timeout=20000
                    )
                    assert len(accepted) == 2
                    assert accepted[1]["idempotent"] is False
                    assert accepted[1]["thread_id"] == first_thread
                    notes = list((config.vault_dir / config.inbox).glob("*.md"))
                    assert len(notes) == 2
                    second_note = next(
                        note
                        for note in notes
                        if accepted[1]["request_id"] in note.read_text()
                    )
                    assert f'thread_id: "{first_thread}"' in second_note.read_text()
                    assert (
                        f"[[{config.inbox.as_posix()}/{second_note.stem}]]"
                        in (
                            config.vault_dir / config.threads / f"{first_thread}.md"
                        ).read_text()
                    )

                    await show_all(page)
                    await row(page, first_text).get_by_role("link").click()
                    async with page.expect_download() as download_info:
                        await page.get_by_role("button", name="Export").click()
                    download = await download_info.value
                    assert Path(await download.path()).read_text() == first_text

                    await page.evaluate(
                        WITH_STORE,
                        """store.put({
                          requestId: 'expired-capture', threadId: 'expired-thread',
                          text: 'expired local copy',
                          createdAt: new Date(Date.now() - 32 * 86400000).toISOString(),
                          completedAt: new Date(Date.now() - 31 * 86400000).toISOString(),
                          received: true, status: 'completed'
                        })""",
                    )
                    await page.goto(str(server.make_url("/history#all")))
                    await page.reload()
                    await row(page, first_text).wait_for()
                    await row(page, "expired local copy").wait_for(state="detached")
                    assert (
                        await page.evaluate(WITH_STORE, "store.get('expired-capture')")
                        is None
                    )

                    # Every address opens without a network, from the stored page.
                    await context.set_offline(True)
                    await page.goto(str(server.make_url("/history#all")))
                    await row(page, first_text).wait_for()
                    await context.close()
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_record_and_forward_capture_media_and_shortcut_handoff(available_config):
    from voice_note_intake.main import create_app

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch(
            args=[
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
            ]
        )
        try:
            remote = await fake_services()
            async with TestServer(remote) as fake_server:
                config = replace(
                    available_config,
                    asr_url=str(fake_server.make_url("/asr")),
                    llm_url=str(fake_server.make_url("/llm")),
                    ntfy_url=str(fake_server.make_url("/ntfy")),
                )
                async with TestServer(create_app(config)) as server:
                    context = await browser.new_context()
                    await context.add_init_script("""Object.defineProperty(navigator, 'clipboard', {
                      configurable: true,
                      value: { readText: async () => 'https://example.invalid/article' }
                    });""")
                    page = await context.new_page()
                    accepted: list[dict[str, Any]] = []

                    async def record_acceptance(response):
                        if (
                            response.url.endswith("/v1/voice-notes")
                            and response.status == 202
                        ):
                            accepted.append(await response.json())

                    page.on("response", record_acceptance)

                    async def record_voice():
                        await page.get_by_role("button", name="Start recording").click()
                        await page.wait_for_timeout(500)
                        await page.get_by_role("button", name="Stop recording").click()
                        await page.get_by_role("button", name="Play recording").wait_for()

                    await page.goto(str(server.make_url("/")))
                    await record_voice()
                    await page.get_by_role("button", name="Discard").click()
                    await page.get_by_role("button", name="Start recording").wait_for()
                    assert not accepted
                    await record_voice()
                    await page.get_by_role("button", name="Send", exact=True).click()
                    await page.get_by_role("link", name="Note written: ").click(
                        timeout=20000
                    )
                    assert accepted[0]["form"] == "voice"
                    voice_thread = accepted[0]["thread_id"]
                    # The timeline shows the cleaned transcript, and its recording.
                    steps = page.locator("#note-steps")
                    await steps.get_by_text("Heard, then cleaned up.").wait_for()
                    await steps.get_by_role("button", name="Play voice note").wait_for()

                    # The timeline refreshes every 1.5 s, and must not replace a player
                    # that is playing, even when a capture changes meanwhile.
                    await page.evaluate("""async () => {
                      window.player = document.querySelector('#note-steps audio');
                      player.loop = true;
                      await player.play();
                    }""")
                    await page.evaluate(
                        WITH_STORE,
                        f"""Object.assign(store.get('{accepted[0]["request_id"]}'), {{
                          onsuccess: event => store.put({{ ...event.target.result, transcript: 'changed meanwhile' }})
                        }})""",
                    )
                    await page.wait_for_timeout(3500)
                    assert await page.evaluate("player.isConnected && !player.paused")
                    await page.evaluate("player.pause()")
                    await steps.get_by_text("changed meanwhile").wait_for(timeout=5000)

                    # A finished capture an earlier version stored is read once more.
                    await page.evaluate(
                        WITH_STORE,
                        f"""Object.assign(store.get('{accepted[0]["request_id"]}'), {{
                          onsuccess: event => store.put({{ ...event.target.result, detailsRead: true }})
                        }})""",
                    )
                    await steps.get_by_text("Heard, then cleaned up.").wait_for()

                    await page.goto(str(server.make_url("/?text=Shortcut%20handoff")))
                    await page.get_by_role("heading", name="Forward").wait_for()
                    forwarded = page.get_by_label("Forwarded text or link")
                    assert await forwarded.input_value() == "Shortcut handoff"
                    await page.get_by_role("button", name="Paste clipboard").click()
                    await page.wait_for_function(
                        "document.querySelector('#forwarded-text').value === 'https://example.invalid/article'"
                    )
                    await page.wait_for_function(
                        "threadId => [...document.querySelector('#forward-thread-choice').options].some(option => option.value === threadId)",
                        arg=voice_thread,
                        timeout=12000,
                    )
                    await page.locator("#forward-thread-choice").select_option(
                        voice_thread
                    )
                    why = page.get_by_role("textbox", name="Why are you keeping this?")
                    await why.fill("Keep this for later.")
                    # One comment is typed or spoken, never both.
                    mic = page.get_by_role("button", name="Record spoken comment")
                    assert not await mic.is_visible()
                    await page.get_by_role("button", name="Send", exact=True).click()
                    await page.get_by_role(
                        "link", name="Note written: Keep this for later."
                    ).wait_for(timeout=20000)
                    assert accepted[1]["form"] == "forwarded"
                    assert accepted[1]["thread_id"] == voice_thread

                    await page.get_by_role("button", name="Forward").click()
                    assert await why.input_value() == ""
                    await forwarded.fill("https://example.invalid/spoken")
                    await mic.click()
                    await page.wait_for_timeout(500)
                    await page.get_by_role("button", name="Stop recording").click()
                    await page.get_by_role(
                        "button", name="Play spoken comment"
                    ).wait_for()
                    await page.get_by_role("button", name="Send", exact=True).click()
                    # The previous capture's link gives way to this one's.
                    await page.get_by_role(
                        "link", name="Note written: Keep this for later."
                    ).wait_for(state="hidden")
                    await page.get_by_role("link", name="Note written: ").click(
                        timeout=20000
                    )
                    await steps.get_by_text("https://example.invalid/spoken").wait_for()
                    await steps.get_by_role(
                        "button", name="Play spoken comment"
                    ).wait_for()
                    await steps.get_by_role(
                        "button", name="Export spoken comment"
                    ).wait_for()
                    assert accepted[2]["form"] == "forwarded"
                    await context.close()
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_failed_capture_can_be_retried_from_the_app(available_config):
    from voice_note_intake.main import CLIENTS_KEY, create_app

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            remote = await fake_services()
            async with TestServer(remote) as fake_server:
                app = create_app(
                    replace(
                        available_config,
                        max_retries=1,
                        llm_url=str(fake_server.make_url("/down")),
                        ntfy_url=str(fake_server.make_url("/ntfy")),
                    )
                )
                async with TestServer(app) as server:
                    page = await browser.new_page()
                    await page.goto(str(server.make_url("/")))
                    await send_typed(page, "Keep this thought.")
                    failed = page.get_by_role("link", name="Failed: Keep this thought.")
                    await failed.wait_for(timeout=20000)
                    # A failure waits for the owner.
                    await page.get_by_label("1 need you").wait_for()
                    await failed.click()
                    retry = page.get_by_role("button", name="Retry")
                    await retry.wait_for()

                    clients = app[CLIENTS_KEY]
                    clients.config = replace(
                        clients.config, llm_url=str(fake_server.make_url("/llm"))
                    )
                    await retry.click()
                    await page.get_by_text("Note written", exact=True).wait_for(
                        timeout=20000
                    )
                    assert await retry.count() == 0

                    # A capture this device recorded as failed before the server
                    # finished it catches up, and a saved note says so.
                    async def saved_but_failed(route):
                        await route.fulfill(
                            json={
                                "status": "failed",
                                "note_path": "Captures/Saved.md",
                                "updated_at": "2030-01-01T00:00:00+00:00",
                            }
                        )

                    await page.route("**/v1/jobs/*", saved_but_failed)
                    await page.evaluate(
                        WITH_STORE,
                        """store.put({
                          requestId: 'old-failure', threadId: 'old-thread', form: 'typed',
                          text: 'an older failure', createdAt: new Date().toISOString(),
                          updatedAt: new Date().toISOString(),
                          received: true, status: 'failed'
                        })""",
                    )
                    await show_all(page)
                    older = row(page, "an older failure")
                    await older.get_by_text("Note saved, not finished").wait_for()
                    await older.get_by_role("link").click()
                    await page.get_by_role("button", name="Retry").wait_for()
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_revise_asks_what_to_change_in_place(available_config, monkeypatch):
    import voice_note_intake.main as main_module
    from voice_note_intake.main import create_app

    comments: list[str] = []

    class Proposer:
        def propose(self, capture):
            if capture.proposal_comment:
                comments.append(capture.proposal_comment)
            number = len(comments) + 1
            return [
                {
                    "kind": "research_note",
                    "reason": f"Plan {number}",
                    "content": "Compare: 1) cost; 2) effort.\n\nQuestions for you:\n- How soon?",
                    "proposed_at": None,
                }
            ]

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: Proposer())
    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            remote = await fake_services()
            async with TestServer(remote) as fake_server:
                config = replace(
                    available_config,
                    llm_url=str(fake_server.make_url("/llm")),
                    ntfy_url=str(fake_server.make_url("/ntfy")),
                )
                async with TestServer(create_app(config)) as server:
                    page = await browser.new_page(viewport={"width": 390, "height": 844})
                    await page.goto(str(server.make_url("/")))
                    await send_typed(page, "Think about a plan.")
                    await page.get_by_role(
                        "link", name="Proposal: Think about a plan."
                    ).click(timeout=20000)
                    await page.get_by_role("link", name="Review proposal").click()
                    await page.get_by_role("heading", name="Plan 1").wait_for()
                    assert await page.locator(".prose li").all_text_contents() == [
                        "cost",
                        "effort.",
                    ]

                    answer = page.get_by_role("textbox", name="Your answer")
                    await answer.fill("Next month.")
                    await page.get_by_role("button", name="Revise").click()
                    change = page.get_by_role("textbox", name="What should change?")
                    # What was already written comes along, both ways.
                    assert await change.input_value() == "Next month."
                    assert await change.evaluate("field => field === document.activeElement")
                    assert not await page.get_by_role("button", name="Approve").is_visible()
                    await page.get_by_role("button", name="Cancel").click()
                    assert await answer.input_value() == "Next month."

                    await answer.fill("")
                    await page.get_by_role("button", name="Revise").click()
                    await page.get_by_role("button", name="Send changes").click()
                    await page.get_by_text("Say or write what should change.").wait_for()
                    assert comments == []
                    await change.fill("Make it cheaper.")
                    await page.get_by_role("button", name="Send changes").click()

                    # Back on the timeline, with the replacement as its newest step.
                    await page.get_by_text("You asked for changes").wait_for()
                    await page.get_by_text("Make it cheaper.").wait_for()
                    assert comments == ["Make it cheaper."]
                    await page.get_by_role("link", name="Review proposal").click()
                    await page.get_by_role("heading", name="Plan 2").wait_for()
                    assert await answer.input_value() == ""

                    await page.get_by_role("link", name="Back to this note").click()
                    await page.get_by_text("You wrote", exact=True).wait_for()
                    await page.get_by_role("link", name="Back to history").click()
                    await row(page, "Think about a plan.").get_by_text(
                        "Proposal", exact=True
                    ).wait_for()

                    # The same note on a device that does not hold the capture.
                    other = await (await browser.new_context()).new_page()
                    await other.goto(str(server.make_url("/proposals")))
                    await row(other, "Plan").get_by_role("link").click()
                    await (
                        other.locator("#note-steps")
                        .get_by_text("Think about a plan.")
                        .wait_for()
                    )
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_history_keeps_the_chosen_tab_while_the_app_is_open(available_config):
    from voice_note_intake.main import create_app

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            async with TestServer(create_app(available_config)) as server:
                context = await browser.new_context()
                # Captures that cannot be sent stay under Working.
                await context.route("**/v1/voice-notes", lambda route: route.abort())
                page = await context.new_page()
                pressed = page.locator("[data-tab][aria-pressed=true]")
                history = page.locator("[data-nav=history]")
                await page.goto(str(server.make_url("/")))
                await send_typed(page, "Water the plants.")
                await page.locator("[data-nav=capture]").click()
                await history.click()
                assert await pressed.get_attribute("data-tab") == "work"

                await page.locator("[data-tab=all]").click()
                await page.locator("[data-nav=capture]").click()
                await history.click()
                assert await pressed.get_attribute("data-tab") == "all"

                await row(page, "Water the plants.").get_by_role("link").click()
                await page.locator("#view-note").wait_for()
                await history.click()
                assert await pressed.get_attribute("data-tab") == "all"

                # A notification loads a page afresh in the open app.
                await page.locator("[data-tab=done]").click()
                await page.goto(str(server.make_url("/")))
                await history.click()
                assert await pressed.get_attribute("data-tab") == "done"

                # Opened anew, the app starts on what has something in it again.
                await page.close()
                page = await context.new_page()
                await page.goto(str(server.make_url("/history")))
                await row(page, "Water the plants.").wait_for()
                assert await page.locator("[data-tab][aria-pressed=true]").get_attribute("data-tab") == "work"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_history_returns_to_the_open_note(available_config):
    from voice_note_intake.main import create_app

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            async with TestServer(create_app(available_config)) as server:
                context = await browser.new_context(
                    viewport={"width": 390, "height": 400}
                )
                await context.route("**/v1/voice-notes", lambda route: route.abort())
                page = await context.new_page()
                capture = page.locator("[data-nav=capture]")
                history = page.locator("[data-nav=history]")
                await page.goto(str(server.make_url("/")))
                await send_typed(page, "Water the plants.\n" * 60)
                await history.click()
                await row(page, "Water the plants.").get_by_role("link").click()
                await page.locator("#view-note").wait_for()
                note = page.url
                await page.locator("#note-steps").evaluate(
                    "steps => { steps.scrollTop = 120; }"
                )

                await capture.click()
                await page.locator("#view-capture").wait_for()
                await history.click()
                await page.locator("#view-note").wait_for()
                assert page.url == note
                assert (
                    await page.locator("#note-steps").evaluate("steps => steps.scrollTop")
                    == 120
                )

                # Closing the app does not lose the place.
                await capture.click()
                await page.close()
                page = await context.new_page()
                capture = page.locator("[data-nav=capture]")
                history = page.locator("[data-nav=history]")
                await page.goto(str(server.make_url("/")))
                await history.click()
                await page.locator("#view-note").wait_for()
                assert page.url == note

                # From the note, both Back and History lead to the list.
                await page.get_by_role("link", name="Back to history").click()
                await page.locator("#view-history").wait_for()
                await row(page, "Water the plants.").get_by_role("link").click()
                await history.click()
                await page.locator("#view-history").wait_for()

                # The list is then what History returns to.
                await capture.click()
                await history.click()
                await page.locator("#view-history").wait_for()

                # Nor does it return to a note that is gone.
                await page.goto(
                    str(
                        server.make_url(
                            "/?capture=00000000-0000-4000-8000-000000000000"
                        )
                    )
                )
                await page.get_by_text("This note could not be found.").wait_for()
                await page.goto(str(server.make_url("/")))
                await history.click()
                await page.locator("#view-history").wait_for()
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_a_new_version_loads_by_itself_but_never_over_a_draft(available_config):
    from voice_note_intake import capture_app
    from voice_note_intake.main import create_app

    worker_file = capture_app.STATIC / "service-worker.js"
    release = {"number": 0}

    @web.middleware
    async def releases(request, handler):
        if request.path == "/service-worker.js" and release["number"]:
            return web.Response(
                text=worker_file.read_text(encoding="utf-8").replace(
                    'const CACHE = "', f'const CACHE = "release-{release["number"]}-'
                ),
                content_type="text/javascript",
                headers={"Cache-Control": "no-cache"},
            )
        return await handler(request)

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            app = create_app(available_config)
            app.middlewares.append(releases)
            async with TestServer(app) as server:
                page = await browser.new_page()
                loads = []
                page.on("load", lambda _page: loads.append(page.url))
                controlled = "navigator.serviceWorker.controller !== null"
                cached = "async name => (await caches.keys()).join().startsWith(name)"
                foreground = "document.dispatchEvent(new Event('visibilitychange'))"
                await page.goto(str(server.make_url("/")))
                await page.wait_for_function(controlled)
                # The first install is not an update.
                await page.wait_for_timeout(2500)
                assert len(loads) == 1

                await page.reload()
                await page.get_by_role("button", name="Type").click()
                note = page.get_by_label("Your note")
                await note.fill("half-written thought")
                await note.blur()
                release["number"] = 1
                await page.evaluate(foreground)
                await page.wait_for_function(cached, arg="release-1-")
                await page.wait_for_timeout(2500)
                assert len(loads) == 2
                assert await note.input_value() == "half-written thought"

                # Once nothing would be lost it loads, once.
                async with page.expect_event("load"):
                    await note.fill("")
                    await note.blur()
                await page.wait_for_timeout(2500)
                assert len(loads) == 3
        finally:
            await browser.close()


# Holds the microphone track, so a test can take it away as a phone does.
PHONE = """
window.lock = { refuse: false, held: 0, asked: 0 };
Object.defineProperty(navigator, 'wakeLock', { configurable: true, value: {
  request: async () => {
    lock.asked += 1;
    if (lock.refuse) throw new DOMException('Low power', 'NotAllowedError');
    lock.held += 1;
    const held = new EventTarget();
    held.release = async () => { lock.held -= 1; held.dispatchEvent(new Event('release')); };
    return held;
  },
}});
const open = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
navigator.mediaDevices.getUserMedia = async options => {
  const stream = await open(options);
  window.track = stream.getAudioTracks()[0];
  return stream;
};
"""


@pytest.mark.asyncio
async def test_an_interrupted_recording_is_kept(available_config):
    from voice_note_intake.main import create_app

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch(
            args=[
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
            ]
        )
        try:
            remote = await fake_services()
            async with TestServer(remote) as fake_server:
                config = replace(
                    available_config,
                    asr_url=str(fake_server.make_url("/asr")),
                    llm_url=str(fake_server.make_url("/llm")),
                    ntfy_url=str(fake_server.make_url("/ntfy")),
                )
                async with TestServer(create_app(config)) as server:
                    context = await browser.new_context()
                    await context.add_init_script(PHONE)
                    page = await context.new_page()
                    home = str(server.make_url("/"))
                    start = page.get_by_role("button", name="Start recording")
                    stop = page.get_by_role("button", name="Stop recording")
                    play = page.get_by_role("button", name="Play recording")
                    stay_awake = page.get_by_role("button", name="keep the screen on")

                    async def seconds_kept():
                        return await page.evaluate("""async () => {
                          const audio = document.querySelector('#recording-preview audio');
                          const data = await (await fetch(audio.src)).arrayBuffer();
                          return (await new AudioContext().decodeAudioData(data)).duration;
                        }""")

                    async def saved(part, size):
                        """Wait until this much of a part is on the device."""
                        async with asyncio.timeout(20):
                            while (
                                await page.evaluate("""part => new Promise(done => {
                                  const open = indexedDB.open('capture-recording', 1);
                                  open.onsuccess = () => {
                                    const all = open.result.transaction('pieces').objectStore('pieces').getAll();
                                    all.onsuccess = () => {
                                      open.result.close();
                                      const pieces = all.result.filter(piece => Math.floor(piece.index / 1e6) === part);
                                      done(pieces.reduce((sum, piece) => sum + piece.blob.size, 0));
                                    };
                                  };
                                })""", part)
                                < size
                            ):
                                await page.wait_for_timeout(200)

                    # The screen is held on for as long as the recording runs.
                    await page.goto(home)
                    await start.click()
                    await stop.wait_for()
                    assert await page.evaluate("lock.held") == 1
                    assert await stay_awake.is_hidden()
                    await page.wait_for_timeout(500)
                    await stop.click()
                    await play.wait_for()
                    assert await page.evaluate("lock.held") == 0
                    await page.get_by_role("button", name="Discard").click()

                    # Refused, it offers a place to tap, which asks again.
                    await page.evaluate("lock.refuse = true")
                    await start.click()
                    await stay_awake.click()
                    assert await page.evaluate("lock.asked") == 3
                    assert await stop.is_visible()
                    await page.evaluate("lock.refuse = false")
                    await stay_awake.click()
                    await stay_awake.wait_for(state="hidden")
                    assert await page.evaluate("lock.held") == 1

                    # The phone takes the microphone, and the recorder never says it stopped.
                    await page.wait_for_timeout(2600)
                    await page.evaluate("""() => {
                      MediaRecorder.prototype.stop = () => {};
                      track.dispatchEvent(new Event('ended'));
                    }""")
                    await play.wait_for()
                    await page.get_by_text("The recording was cut off at").wait_for()
                    assert await seconds_kept() > 1.5

                    # Not sent before the app was closed: offered again.
                    await page.reload()
                    await page.get_by_text("Your last recording wasn").wait_for()
                    assert await seconds_kept() > 1.5
                    await page.get_by_role("button", name="Discard").click()

                    # Closed in the middle of a recording: the same, and it can be sent.
                    await start.click()
                    await page.wait_for_timeout(1000)
                    await saved(0, 40_000)
                    await page.reload()
                    await page.get_by_text("Your last recording wasn").wait_for()
                    assert await seconds_kept() > 3
                    async with page.expect_response("**/v1/voice-notes") as sent:
                        await page.get_by_role("button", name="Send", exact=True).click()
                    assert (await sent.value).status == 202
                    await start.wait_for()
                    await page.reload()
                    await start.wait_for()
                    await page.wait_for_timeout(300)
                    assert await play.count() == 0

                    # Continued: both parts become one recording, and the time carries on.
                    await start.click()
                    await page.wait_for_timeout(2600)
                    await page.evaluate("track.dispatchEvent(new Event('ended'))")
                    await play.wait_for()
                    first = await seconds_kept()
                    more = page.get_by_role("button", name="Continue", exact=True)
                    await more.click()
                    await stop.wait_for()
                    assert await page.locator("#record-title").inner_text() != "0:00"
                    await page.wait_for_timeout(2600)
                    await stop.click()
                    await play.wait_for()
                    joined = await seconds_kept()
                    assert joined > first + 1.5

                    # Closed while continuing: both parts are still there.
                    await more.click()
                    await page.wait_for_timeout(1000)
                    await saved(1, 40_000)
                    await page.reload()
                    await play.wait_for()
                    assert await seconds_kept() > joined + 1.5
                    async with page.expect_request("**/v1/voice-notes") as sent_audio:
                        await page.get_by_role("button", name="Send", exact=True).click()
                    assert (await (await sent_audio.value).response()).status == 202
                    await start.wait_for()

                    # Parts the browser cannot join become two notes in one thread.
                    accepted = []

                    async def keep(response):
                        if response.url.endswith("/v1/voice-notes"):
                            accepted.append(await response.json())

                    page.on("response", keep)
                    await start.click()
                    await page.wait_for_timeout(1000)
                    await stop.click()
                    await play.wait_for()
                    await page.evaluate(
                        """() => {
                          BaseAudioContext.prototype.decodeAudioData = async () => { throw new Error('no'); };
                        }"""
                    )
                    await more.click()
                    await stop.wait_for()
                    await page.wait_for_timeout(1000)
                    await stop.click()
                    await page.get_by_text("could not be joined").wait_for()
                    await page.get_by_role("button", name="Send", exact=True).click()
                    await start.wait_for()
                    async with asyncio.timeout(10):
                        while len(accepted) < 2:
                            await asyncio.sleep(0.1)
                    assert len({job["request_id"] for job in accepted}) == 2
                    assert len({job["thread_id"] for job in accepted}) == 1

                    # Hidden and muted, as when the screen locks: it stops there at once.
                    await start.click()
                    await stop.wait_for()
                    await page.wait_for_timeout(1000)
                    await page.evaluate("""() => {
                      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
                      track.dispatchEvent(new Event('mute'));
                    }""")
                    await page.get_by_text("The recording was cut off at").wait_for()
                    assert await play.is_visible()
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_history_lists_captures_sent_without_the_app(available_config):
    from voice_note_intake.api import STORE_KEY
    from voice_note_intake.main import create_app
    from voice_note_intake.store import Job

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            remote = await fake_services()
            async with TestServer(remote) as fake_server:
                app = create_app(
                    replace(
                        available_config,
                        max_retries=1,
                        asr_url=str(fake_server.make_url("/asr")),
                        llm_url=str(fake_server.make_url("/llm")),
                        ntfy_url=str(fake_server.make_url("/ntfy")),
                    )
                )
                async with TestServer(app) as server:

                    def failed(text, days_ago):
                        at = datetime.now(timezone.utc) - timedelta(days=days_ago)
                        request_id = str(uuid.uuid4())
                        app[STORE_KEY].create_or_get(
                            Job(
                                request_id=request_id,
                                thread_id=request_id,
                                sha256="a" * 64,
                                original_filename="typed-note",
                                stored_filename="",
                                content_type="text/plain",
                                byte_count=len(text),
                                spool_path="",
                                form="typed",
                                text=text,
                                status="failed",
                                notification_event_id="already-sent",
                                created_at=at.isoformat(),
                                updated_at=at.isoformat(),
                            )
                        )

                    failed("Failed long ago.", 60)
                    long_text = "Failed last week. " + "More words. " * 40 + "The end."
                    failed(long_text, 7)
                    # What an iPhone Shortcut sends: a file, and no Origin header.
                    request_id = str(uuid.uuid4())
                    form = FormData()
                    form.add_field("request_id", request_id)
                    form.add_field("thread_id", request_id)
                    form.add_field(
                        "audio", b"sound", filename="Memo.m4a", content_type="audio/x-m4a"
                    )
                    async with ClientSession() as session:
                        url = server.make_url("/v1/voice-notes")
                        async with session.post(url, data=form) as response:
                            assert response.status == 202

                    page = await browser.new_page()
                    await page.goto(str(server.make_url("/")))
                    # Only the recent failure asks for attention.
                    await page.get_by_label("1 need you").wait_for()
                    await show_all(page)
                    assert await page.locator("#history-list li").count() == 3
                    old = row(page, "Failed long ago.")
                    await old.get_by_text("Failed", exact=True).wait_for()
                    spoken = row(page, "Heard, then cleaned up.")
                    await spoken.get_by_text("Note written").wait_for(timeout=20000)
                    await spoken.get_by_role("link").click()
                    steps = page.locator("#note-steps")
                    await steps.get_by_text("You said").wait_for()
                    await steps.get_by_text("Typed browser capture").wait_for()
                    assert await steps.locator("audio").count() == 0

                    # A listed failure opens in full and can be retried from here.
                    await page.locator("[data-nav=history]").click()
                    await row(page, "Failed last week.").get_by_role("link").click()
                    await steps.get_by_text("The end.").wait_for()
                    await page.get_by_role("button", name="Retry").click()
                    await steps.get_by_text("Note written").wait_for(timeout=20000)
                    await page.get_by_label("1 need you").wait_for(state="hidden")
                    # Nothing was copied onto this device.
                    assert await page.evaluate(WITH_STORE, "store.count()") == 0

                    # Offline, the list stays and says it may be out of date.
                    await page.locator("[data-nav=history]").click()
                    await page.route("**/v1/**", lambda route: route.abort())
                    await page.get_by_text("Could not reach the server").wait_for(
                        timeout=10000
                    )
                    assert await page.locator("#history-list li").count() == 3
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_history_can_be_searched_and_captures_deleted(available_config):
    from voice_note_intake.main import create_app

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = await playwright.chromium.launch()
        try:
            remote = await fake_services()
            async with TestServer(remote) as fake_server:
                app = create_app(
                    replace(
                        available_config,
                        asr_url=str(fake_server.make_url("/asr")),
                        llm_url=str(fake_server.make_url("/llm")),
                        ntfy_url=str(fake_server.make_url("/ntfy")),
                    )
                )
                async with TestServer(app) as server:
                    inbox = available_config.vault_dir / available_config.inbox

                    async def post(text):
                        form = FormData()
                        form.add_field("text", text.encode(), filename="typed.txt")
                        async with ClientSession() as session:
                            url = server.make_url("/v1/voice-notes")
                            async with session.post(url, data=form) as response:
                                assert response.status == 202

                    await post("Many words first. " * 30 + "Then a rain barrel.")
                    await post("Return the library books.")
                    context = await browser.new_context(
                        viewport={"width": 390, "height": 844}
                    )
                    page = await context.new_page()
                    await page.goto(str(server.make_url("/")))
                    await send_typed(page, "Water the barrel on this phone.")
                    await page.get_by_role("link", name="Note written: ").wait_for(
                        timeout=30000
                    )
                    await show_all(page)
                    rows = page.locator("#history-list li")
                    await page.wait_for_function(
                        "document.querySelectorAll('#history-list li').length === 3"
                    )
                    for text in ("Many words first.", "Return the library books."):
                        await row(page, text).get_by_text("Note written").wait_for(
                            timeout=30000
                        )

                    # Search reaches text beyond the preview, and shows where it is.
                    field = page.get_by_label("Search history")
                    await field.fill("barrel")
                    await row(page, "Then a rain barrel.").wait_for()
                    await row(page, "Water the barrel").wait_for()
                    assert await rows.count() == 2
                    assert not await page.locator("#history-tabs").is_visible()
                    # The keyboard's search key puts it away and keeps the results.
                    await field.press("Enter")
                    assert not await field.evaluate(
                        "field => field === document.activeElement"
                    )
                    assert await rows.count() == 2
                    await field.fill("barrel pears")
                    await page.get_by_text("Nothing found for “barrel pears”.").wait_for()
                    await field.fill("rain barrel")
                    await row(page, "Then a rain barrel.").get_by_role("link").click()

                    # Changing one's mind changes nothing.
                    delete = page.locator("#delete-capture")
                    dock = page.locator("#note-delete")
                    await delete.click()
                    await dock.get_by_role("button", name="Cancel").click()
                    assert not await dock.is_visible()
                    assert await page.locator("#tabs").is_visible()

                    # Deleting it leads back to the search, now without it.
                    def notes():
                        return len(list(inbox.glob("*.md")))

                    kept = notes()
                    assert kept == 3
                    await delete.click()
                    await dock.get_by_role("button", name="Delete").click()
                    await page.get_by_text("Nothing found for “rain barrel”.").wait_for()
                    assert notes() == kept
                    await page.get_by_role("button", name="Clear search").click()
                    await page.wait_for_function(
                        "document.querySelectorAll('#history-list li').length === 2"
                    )

                    # This device's own copy goes too, and here the note as well.
                    await row(page, "Water the barrel").get_by_role("link").click()
                    await delete.click()
                    await dock.get_by_label("Also delete the note").check()
                    await page.route("**/v1/jobs/*", lambda route: route.abort())
                    await dock.get_by_role("button", name="Delete").click()
                    await dock.get_by_text("Could not reach the server.").wait_for()
                    await page.unroute("**/v1/jobs/*")
                    await dock.get_by_role("button", name="Delete").click()
                    await page.locator("#view-history").wait_for()
                    assert notes() == kept - 1
                    assert await page.evaluate(WITH_STORE, "store.count()") == 0
                    await page.reload()
                    await page.locator("[data-tab=all]").click()
                    await row(page, "Return the library books.").wait_for()
                    assert await rows.count() == 1

                    # One that was never sent is only on this device.
                    await context.route(
                        "**/v1/voice-notes", lambda route: route.abort()
                    )
                    await page.locator("[data-nav=capture]").click()
                    await send_typed(page, "Never sent.")
                    await show_all(page)
                    await row(page, "Never sent.").get_by_role("link").click()
                    await delete.click()
                    await dock.get_by_role("button", name="Delete").click()
                    await page.locator("#view-history").wait_for()
                    assert await page.evaluate(WITH_STORE, "store.count()") == 0
        finally:
            await browser.close()
