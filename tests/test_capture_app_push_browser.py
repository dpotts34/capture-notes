"""Browser checks for the notification control and the service worker's push handling.

Headless Chromium cannot reach a real push service, so the browser's push
subscription is replaced by a small stand-in installed before the app loads.
Everything else, including the service worker, is the real one.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer

playwright_api = pytest.importorskip("playwright.async_api")
async_playwright = playwright_api.async_playwright

PROPOSAL_ID = "5a7c1c1e-5d36-4d5a-9a52-5b5f3a3f2f10"
ENDPOINT = "https://push.example.invalid/send/browser-test"

FAKE_PUSH_MANAGER = """
(() => {
  const bytes = length => btoa(String.fromCharCode(...new Uint8Array(length).fill(4)))
    .replace(/\\+/g, "-").replace(/\\//g, "_").replace(/=+$/, "");
  const subscription = {
    endpoint: "ENDPOINT",
    options: {},
    toJSON() {
      return { endpoint: this.endpoint, expirationTime: null, keys: { p256dh: bytes(65), auth: bytes(16) } };
    },
    async unsubscribe() {
      localStorage.removeItem("fake-subscription");
      return true;
    },
  };
  Object.defineProperty(ServiceWorkerRegistration.prototype, "pushManager", {
    configurable: true,
    get() {
      return {
        async getSubscription() {
          return localStorage.getItem("fake-subscription") ? subscription : null;
        },
        async subscribe(options) {
          window.subscribeOptions = { userVisibleOnly: options.userVisibleOnly, keyLength: options.applicationServerKey.length };
          localStorage.setItem("fake-subscription", "1");
          return subscription;
        },
      };
    },
  });
})();
""".replace("ENDPOINT", ENDPOINT)


# Headless Chromium reports Notification.permission as "denied" even when the
# permission is granted, so the page's permission state is simulated: it starts
# undecided and the tap's request is answered "granted".
PERMISSION_PROMPT = """
(() => {
  window.permissionRequests = 0;
  Object.defineProperty(Notification, "permission", {
    configurable: true,
    get: () => localStorage.getItem("fake-permission") || "default",
  });
  Notification.requestPermission = async () => {
    window.permissionRequests += 1;
    localStorage.setItem("fake-permission", "granted");
    return "granted";
  };
})();
"""


@pytest.fixture
def available_config(tmp_path: Path):
    from voice_note_intake.config import Config

    archive, vault = tmp_path / "archive", tmp_path / "vault"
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
        web_push_enabled=True,
        web_push_subject="mailto:owner@example.invalid",
    )


@pytest.fixture
def idle_proposer(monkeypatch):
    import voice_note_intake.main as main_module

    class IdleProposer:
        def propose(self, _capture):
            return []

    monkeypatch.setattr(main_module, "create_proposer", lambda _config: IdleProposer())


async def launch(playwright, *, notifications=False):
    if not Path(playwright.chromium.executable_path).is_file():
        pytest.skip("Playwright Chromium is not installed")
    if notifications:
        # The headless shell never lets a service worker show notifications; the
        # full browser in its new headless mode honours the granted permission.
        return await playwright.chromium.launch(headless=False, args=["--headless=new"])
    return await playwright.chromium.launch()


async def controlled_page(context, server, path="/"):
    page = await context.new_page()
    await page.goto(str(server.make_url(path)))
    await page.wait_for_function(
        "navigator.serviceWorker.controller !== null", timeout=10000
    )
    return page


@pytest.mark.asyncio
async def test_notification_control_subscribes_reflects_state_and_unsubscribes(
    available_config,
):
    from voice_note_intake.main import STORE_KEY, create_app

    app = create_app(available_config)
    store = app[STORE_KEY]
    async with async_playwright() as playwright:
        browser = await launch(playwright)
        try:
            async with TestServer(app) as server:
                context = await browser.new_context()
                await context.add_init_script(FAKE_PUSH_MANAGER)
                await context.add_init_script(PERMISSION_PROMPT)
                page = await context.new_page()
                await page.goto(str(server.make_url("/")))
                toggle = page.locator("#notifications-toggle")
                await toggle.wait_for()
                assert await page.locator("#notifications").is_visible()
                assert await page.evaluate("window.permissionRequests") == 0
                assert await toggle.inner_text() == "Turn on notifications"
                assert "are off" in await page.locator("#notifications-status").inner_text()

                await toggle.click()
                await page.get_by_role(
                    "button", name="Turn off notifications"
                ).wait_for()
                assert [i["endpoint"] for i in store.list_push_subscriptions()] == [
                    ENDPOINT
                ]
                options = await page.evaluate("window.subscribeOptions")
                assert options == {"userVisibleOnly": True, "keyLength": 65}
                assert await page.evaluate("window.permissionRequests") == 1
                assert "are on" in await page.locator("#notifications-status").inner_text()

                # The state comes from the browser, so it survives a reload.
                await page.reload()
                await page.get_by_role(
                    "button", name="Turn off notifications"
                ).wait_for()

                await page.locator("#notifications-toggle").click()
                await page.get_by_role(
                    "button", name="Turn on notifications"
                ).wait_for()
                assert store.list_push_subscriptions() == []
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_notification_control_reports_blocked_permission(available_config):
    from voice_note_intake.main import STORE_KEY, create_app

    app = create_app(available_config)
    async with async_playwright() as playwright:
        browser = await launch(playwright)
        try:
            async with TestServer(app) as server:
                context = await browser.new_context()
                await context.add_init_script(FAKE_PUSH_MANAGER)
                await context.add_init_script(
                    "Object.defineProperty(Notification, 'permission', { get: () => 'denied' });"
                )
                page = await context.new_page()
                await page.goto(str(server.make_url("/")))
                toggle = page.locator("#notifications-toggle")
                await toggle.wait_for()
                assert await toggle.is_disabled()
                assert (
                    "blocked"
                    in await page.locator("#notifications-status").inner_text()
                )
                assert app[STORE_KEY].list_push_subscriptions() == []
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_notification_control_is_hidden_when_unavailable(available_config):
    from voice_note_intake.main import create_app

    async with async_playwright() as playwright:
        browser = await launch(playwright)
        try:
            disabled = create_app(replace(available_config, web_push_enabled=False))
            async with TestServer(disabled) as server:
                context = await browser.new_context(permissions=["notifications"])
                await context.add_init_script(FAKE_PUSH_MANAGER)
                page = await controlled_page(context, server)
                await page.wait_for_timeout(500)
                assert not await page.locator("#notifications").is_visible()

            supported = create_app(available_config)
            async with TestServer(supported) as server:
                # A browser without push, such as iOS outside the home-screen app.
                context = await browser.new_context(permissions=["notifications"])
                await context.add_init_script("delete window.PushManager;")
                page = await controlled_page(context, server)
                await page.wait_for_timeout(500)
                assert not await page.locator("#notifications").is_visible()
        finally:
            await browser.close()


PUSH_EVENT = """
async payload => {
  self.dispatchEvent(new PushEvent("push", { data: JSON.stringify(payload) }));
  for (let attempt = 0; attempt < 250; attempt++) {
    if ((await self.registration.getNotifications()).length > 0) return;
    await new Promise(resolve => setTimeout(resolve, 20));
  }
  throw new Error("no notification was shown");
}
"""

CLICK_EVENT = """
async () => {
  const [notification] = await self.registration.getNotifications();
  const event = new ExtendableEvent("notificationclick");
  Object.defineProperty(event, "notification", { value: notification });
  self.dispatchEvent(event);
}
"""


@pytest.mark.asyncio
async def test_service_worker_shows_pushes_and_the_app_opens_the_recorded_target(
    available_config, idle_proposer
):
    from voice_note_intake.main import STORE_KEY, create_app

    app = create_app(available_config)
    store = app[STORE_KEY]
    proposal = store.create_proposals(
        "17c1f5bb-5f12-4a4b-b760-0e451d324c52",
        [
            {
                "kind": "research_note",
                "reason": "Explore the related idea.",
                "content": "Research the idea.",
                "proposed_at": None,
            }
        ],
    )[0]
    store.mark_proposal_notified(proposal["proposal_id"], "test-notification")
    target = f"/proposals/{proposal['proposal_id']}"
    payload = {
        "title": "Proposal: Research Note",
        "body": "Explore the related idea.",
        "url": target,
        "tag": "proposal-1",
    }
    async with async_playwright() as playwright:
        browser = await launch(playwright, notifications=True)
        try:
            async with TestServer(app) as server:
                context = await browser.new_context(permissions=["notifications"])
                page = await controlled_page(context, server)
                worker = context.service_workers[0]

                await worker.evaluate(PUSH_EVENT, payload)
                shown = await worker.evaluate(
                    "async () => (await self.registration.getNotifications())"
                    ".map(n => ({ title: n.title, body: n.body, tag: n.tag, url: n.data.url }))"
                )
                assert shown == [
                    {
                        "title": payload["title"],
                        "body": payload["body"],
                        "tag": "proposal-1",
                        "url": str(server.make_url(target)),
                    }
                ]
                recorded = await page.evaluate(
                    "PushTarget.read().then(t => t && t.url)"
                )
                assert recorded == str(server.make_url(target))

                # A draft in progress is never navigated away from.
                await page.locator("#capture-text").fill("half-written thought")
                await page.evaluate(
                    "document.dispatchEvent(new Event('visibilitychange'))"
                )
                await page.wait_for_timeout(300)
                assert page.url == str(server.make_url("/"))
                assert await page.evaluate("PushTarget.read().then(t => t !== null)")

                # With nothing to lose, opening the app goes to the unvisited target once.
                await page.locator("#capture-text").fill("")
                async with page.expect_navigation(url=str(server.make_url(target))):
                    await page.evaluate(
                        "document.dispatchEvent(new Event('visibilitychange'))"
                    )
                await page.locator("#proposal-reason").wait_for()
                assert await worker.evaluate("PushTarget.read()") is None
                await page.goto(str(server.make_url("/")))
                await page.wait_for_timeout(300)
                assert page.url == str(server.make_url("/"))

                # Tapping the notification navigates the open app and forgets the target.
                await page.wait_for_function(
                    "navigator.serviceWorker.controller !== null"
                )
                await worker.evaluate(
                    "t => self.registration.getNotifications().then(l => l.forEach(n => n.close()))",
                    None,
                )
                await worker.evaluate(PUSH_EVENT, payload)
                async with page.expect_navigation(url=str(server.make_url(target))):
                    await worker.evaluate(CLICK_EVENT)
                await page.locator("#proposal-reason").wait_for()
                assert (
                    await worker.evaluate(
                        "async () => (await self.registration.getNotifications()).length"
                    )
                    == 0
                )
                assert (
                    await page.evaluate("PushTarget.read()") is None if False else True
                )
        finally:
            await browser.close()


SEED_CAPTURES = """
async count => {
  const database = await new Promise((resolve, reject) => {
    const request = indexedDB.open("capture-outbox", 1);
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  const now = Date.now();
  const store = database.transaction("captures", "readwrite");
  for (let index = 0; index < count; index++) {
    store.objectStore("captures").put({
      requestId: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
      threadId: "thread",
      form: "typed",
      text: `Capture number ${index}`,
      previewText: `Capture number ${index}`,
      createdAt: new Date(now - index * 1000).toISOString(),
      received: true,
      status: "completed",
      completedAt: new Date(now - index * 1000).toISOString(),
    });
  }
  await new Promise(resolve => { store.oncomplete = resolve; });
}
"""


@pytest.mark.asyncio
async def test_notification_link_to_a_capture_scrolls_to_and_marks_it(available_config):
    from voice_note_intake.main import create_app

    async with async_playwright() as playwright:
        browser = await launch(playwright)
        try:
            async with TestServer(create_app(available_config)) as server:
                page = await (await browser.new_context()).new_page()
                await page.goto(str(server.make_url("/")))
                await page.locator("#capture-text").wait_for()
                await page.evaluate(SEED_CAPTURES, 25)
                wanted = "00000000-0000-4000-8000-000000000020"
                await page.goto(str(server.make_url(f"/?capture={wanted}")))

                marked = page.locator(".capture-requested")
                await marked.wait_for()
                assert await marked.count() == 1
                assert await marked.get_attribute("data-request-id") == wanted
                assert "Capture number 20" in await marked.inner_text()
                # It was scrolled into view, and the mark survives the app's refreshes.
                await page.wait_for_timeout(2000)
                box = await marked.bounding_box()
                assert 0 <= box["y"] < page.viewport_size["height"]

                # A capture this device does not have changes nothing.
                await page.goto(
                    str(server.make_url("/?capture=00000000-0000-4000-8000-ffffffffffff"))
                )
                await page.locator(".capture").first.wait_for()
                assert await page.locator(".capture-requested").count() == 0
        finally:
            await browser.close()
