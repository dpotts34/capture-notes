from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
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

    async def llm(_request):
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
                # Browsers never open file: links from a web page, so the
                # reference is shown as copyable text instead of a dead link.
                field = page.locator("#proposer-session-field")
                await field.wait_for()
                reference = field.locator(".session-ref")
                assert await reference.text_content() == session_ref
                assert await reference.is_visible()
                assert not await page.get_by_role(
                    "link", name="Open proposer session"
                ).is_visible()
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
                field = page.locator("#proposer-session-field")
                await field.wait_for()
                link = page.get_by_role("link", name="Open proposer session")
                reference = field.locator(".session-ref")
                if schemes:
                    assert await link.get_attribute("href") == session_ref
                    assert not await reference.is_visible()
                else:
                    assert not await link.is_visible()
                    assert await reference.text_content() == session_ref
                    assert await reference.is_visible()
                text = await page.locator("#proposal-text").inner_text()
                assert "Questions for you:\n- Which model?" in text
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
                    await page.get_by_text("Recording…").wait_for()
                    await page.wait_for_timeout(700)
                    await page.get_by_role("button", name="Stop").click()
                    await page.get_by_text("Spoken comment ready.").wait_for()
                    assert await page.locator("#comment-preview").is_visible()
                    await page.get_by_role("button", name="Skip").click()
                    await page.get_by_text("Decision saved.").wait_for(timeout=15000)
                    assert await page.get_by_text("Spoken comment ready.").count() == 0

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


@pytest.mark.asyncio
async def test_capture_app_type_outbox_threads_retention_and_export(available_config):
    from voice_note_intake.main import create_app

    async with async_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
        if not executable.is_file():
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
                intake = create_app(config)
                async with TestServer(intake) as server:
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
                    await page.get_by_role("heading", name="Type").wait_for()
                    await page.wait_for_function(
                        "navigator.serviceWorker.controller !== null", timeout=10000
                    )
                    manifest = await page.request.get(
                        str(server.make_url("/manifest.webmanifest"))
                    )
                    assert manifest.status == 200
                    assert (await manifest.json())["start_url"] == "./"

                    first_text = "A browser-created typed capture."
                    await page.get_by_label("Your note").fill(first_text)
                    await page.get_by_role("button", name="Send note").click()
                    first_item = page.locator(".capture").filter(has_text=first_text)
                    await (
                        page.locator("#compose-message")
                        .get_by_text("Sent.", exact=False)
                        .wait_for(timeout=10000)
                    )
                    await first_item.get_by_text("Done", exact=True).wait_for(
                        timeout=20000
                    )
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
                    await page.locator("#thread-choice").select_option(first_thread)
                    await page.get_by_label("Your note").fill(second_text)

                    async def fail_upload(route):
                        await route.abort("failed")

                    await page.route("**/v1/voice-notes", fail_upload)
                    await page.get_by_role("button", name="Send note").click()
                    second_item = page.locator(".capture").filter(has_text=second_text)
                    await second_item.get_by_text(
                        "Waiting to send", exact=True
                    ).wait_for(timeout=10000)
                    await page.get_by_text("1 waiting", exact=True).wait_for()
                    await (
                        page.locator("#compose-message")
                        .get_by_text(
                            "It will send when the intake is reachable.", exact=False
                        )
                        .wait_for(timeout=10000)
                    )
                    await page.unroute("**/v1/voice-notes", fail_upload)
                    await second_item.get_by_text("Done", exact=True).wait_for(
                        timeout=20000
                    )
                    await page.get_by_text("0 waiting", exact=True).wait_for()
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
                    second_note_text = second_note.read_text()
                    assert f'thread_id: "{first_thread}"' in second_note_text
                    assert (
                        f"[[{config.inbox.as_posix()}/{second_note.stem}]]"
                        in (
                            config.vault_dir / config.threads / f"{first_thread}.md"
                        ).read_text()
                    )

                    async with page.expect_download() as download_info:
                        await first_item.get_by_role("button", name="Export").click()
                    download = await download_info.value
                    assert Path(await download.path()).read_text() == first_text

                    await page.evaluate("""async () => {
                      const db = await new Promise((resolve, reject) => {
                        const request = indexedDB.open('capture-outbox', 1);
                        request.onsuccess = () => resolve(request.result);
                        request.onerror = () => reject(request.error);
                      });
                      await new Promise((resolve, reject) => {
                        const transaction = db.transaction('captures', 'readwrite');
                        transaction.objectStore('captures').put({
                          requestId: 'expired-capture', threadId: 'expired-thread',
                          text: 'expired local copy',
                          createdAt: new Date(Date.now() - 32 * 86400000).toISOString(),
                          completedAt: new Date(Date.now() - 31 * 86400000).toISOString(),
                          received: true, status: 'completed'
                        });
                        transaction.oncomplete = resolve;
                        transaction.onerror = () => reject(transaction.error);
                      });
                      db.close();
                    }""")
                    await page.reload()
                    await page.wait_for_function(
                        "!document.body.innerText.includes('expired local copy')"
                    )
                    exists = await page.evaluate("""async () => {
                      const db = await new Promise((resolve, reject) => {
                        const request = indexedDB.open('capture-outbox', 1);
                        request.onsuccess = () => resolve(request.result);
                        request.onerror = () => reject(request.error);
                      });
                      const found = await new Promise((resolve, reject) => {
                        const request = db.transaction('captures', 'readonly').objectStore('captures').get('expired-capture');
                        request.onsuccess = () => resolve(request.result !== undefined);
                        request.onerror = () => reject(request.error);
                      });
                      db.close();
                      return found;
                    }""")
                    assert not exists
                    await context.close()
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_record_and_forward_capture_media_and_shortcut_handoff(available_config):
    from voice_note_intake.main import create_app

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
                    capture_retention_days=30,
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

                    await page.goto(str(server.make_url("/")))
                    await page.get_by_role("button", name="Record", exact=True).click()
                    await page.get_by_role("button", name="Start recording").click()
                    await page.wait_for_timeout(300)
                    await page.get_by_role("button", name="Stop recording").click()
                    await page.locator("#recording-preview").wait_for(state="visible")
                    await page.get_by_role("button", name="Send recording").click()
                    voice_item = page.locator(".capture").filter(has_text="Voice note")
                    await voice_item.get_by_text("Done", exact=True).wait_for(
                        timeout=20000
                    )
                    assert accepted[0]["form"] == "voice"
                    assert await voice_item.locator("audio").count() == 1
                    voice_thread = accepted[0]["thread_id"]

                    await page.goto(str(server.make_url("/?text=Shortcut%20handoff")))
                    await page.get_by_role("heading", name="Forward").wait_for()
                    assert (
                        await page.locator("#forwarded-text").input_value()
                        == "Shortcut handoff"
                    )
                    await page.get_by_role("button", name="Read clipboard").click()
                    assert (
                        await page.locator("#forwarded-text").input_value()
                        == "https://example.invalid/article"
                    )
                    await page.wait_for_function(
                        "threadId => [...document.querySelector('#forward-thread-choice').options].some(option => option.value === threadId)",
                        arg=voice_thread,
                        timeout=12000,
                    )
                    await page.locator("#forward-thread-choice").select_option(
                        voice_thread
                    )
                    await page.get_by_label("Your comment (optional)").fill(
                        "Keep this for later."
                    )
                    await page.get_by_role("button", name="Send forward").click()
                    forward_item = page.locator(".capture").filter(
                        has_text="Keep this for later."
                    )
                    await forward_item.get_by_text("Done", exact=True).wait_for(
                        timeout=20000
                    )
                    assert accepted[1]["form"] == "forwarded"
                    assert accepted[1]["thread_id"] == voice_thread

                    await page.locator("#forwarded-text").fill(
                        "https://example.invalid/spoken"
                    )
                    await page.get_by_role(
                        "button", name="Record spoken comment"
                    ).click()
                    await page.wait_for_timeout(300)
                    await page.get_by_role("button", name="Stop comment").click()
                    await page.locator("#comment-preview").wait_for(state="visible")
                    await page.get_by_role("button", name="Send forward").click()
                    spoken_item = page.locator(".capture").filter(
                        has_text="https://example.invalid/spoken"
                    )
                    await spoken_item.get_by_text("Done", exact=True).wait_for(
                        timeout=20000
                    )
                    assert accepted[2]["form"] == "forwarded"
                    assert await spoken_item.locator("audio").count() == 1
                    await context.close()
        finally:
            await browser.close()
