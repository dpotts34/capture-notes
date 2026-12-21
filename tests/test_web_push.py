from __future__ import annotations

import base64
import json
import sqlite3
import stat
from dataclasses import replace
from pathlib import Path

import http_ece
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from voice_note_intake.clients import ExternalClients
from voice_note_intake.config import Config
from voice_note_intake.main import (
    CLIENTS_KEY,
    PROPOSAL_SCHEDULER_KEY,
    STORE_KEY,
    create_app,
)
from voice_note_intake.store import JobStore
from voice_note_intake.web_push import load_or_create_vapid, public_key_text

SUBJECT = "mailto:owner@example.invalid"
PROPOSAL_ID = "5a7c1c1e-5d36-4d5a-9a52-5b5f3a3f2f10"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Device:
    """A browser's push subscription: its keys, and the endpoint it points at."""

    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"0123456789abcdef"

    @property
    def subscription(self) -> dict:
        public = self.key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        return {
            "endpoint": self.endpoint,
            "expirationTime": None,
            "keys": {"p256dh": b64url(public), "auth": b64url(self.auth)},
        }

    def decrypt(self, body: bytes) -> dict:
        return json.loads(
            http_ece.decrypt(body, private_key=self.key, auth_secret=self.auth)
        )


class FakePushService:
    """Stands in for a browser vendor's push service."""

    def __init__(self):
        self.received: list[dict] = []
        self.statuses: dict[str, int] = {}
        app = web.Application()
        app.router.add_post("/push/{name}", self.handle)
        self.server = TestServer(app)

    async def handle(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.received.append(
            {
                "name": name,
                "headers": {k.lower(): v for k, v in request.headers.items()},
                "body": await request.read(),
            }
        )
        return web.Response(status=self.statuses.get(name, 201))

    async def __aenter__(self):
        await self.server.start_server()
        return self

    async def __aexit__(self, *_):
        await self.server.close()

    def subscribe(self, store: JobStore, name: str) -> Device:
        device = Device(str(self.server.make_url(f"/push/{name}")))
        keys = device.subscription["keys"]
        store.upsert_push_subscription(device.endpoint, keys["p256dh"], keys["auth"])
        return device


class FakeNtfy:
    def __init__(self):
        self.posts: list[dict] = []
        app = web.Application()
        app.router.add_get("/topic/json", self.history)
        app.router.add_post("/topic", self.publish)
        self.server = TestServer(app)

    async def history(self, _request):
        return web.Response(text="")

    async def publish(self, request: web.Request) -> web.Response:
        self.posts.append(
            {"headers": dict(request.headers), "body": await request.text()}
        )
        return web.json_response({"id": f"ntfy-{len(self.posts)}"})

    async def __aenter__(self):
        await self.server.start_server()
        return self

    async def __aexit__(self, *_):
        await self.server.close()

    @property
    def url(self) -> str:
        return str(self.server.make_url("/topic"))


@pytest.fixture
def config(tmp_path: Path) -> Config:
    archive, vault = tmp_path / "archive", tmp_path / "vault"
    archive.mkdir()
    vault.mkdir()
    return replace(
        Config.from_env(),
        state_dir=tmp_path / "state",
        archive_dir=archive,
        vault_dir=vault,
        bind_port=0,
        require_nfs_mount=False,
        web_push_enabled=True,
        web_push_subject=SUBJECT,
    )


@pytest.fixture
async def stack(config: Config):
    """The intake app with Web Push on, plus fake push and ntfy services."""
    async with FakePushService() as push, FakeNtfy() as ntfy:
        app = create_app(replace(config, ntfy_url=ntfy.url))
        async with TestClient(TestServer(app)):
            yield app[CLIENTS_KEY], app[STORE_KEY], push, ntfy, app


def proposal() -> dict:
    return {
        "proposal_id": PROPOSAL_ID,
        "kind": "research_note",
        "reason": "Explore the related idea.",
        "content": "Research the idea.",
    }


def run_event(status: str) -> dict:
    return {
        **proposal(),
        "run_id": "run-1",
        "status": status,
        "result_note_path": "Research/Idea.md" if status == "done" else None,
        "run_error": "The runner crashed." if status == "failed" else None,
    }


# --- configuration -------------------------------------------------------


def test_web_push_is_off_by_default():
    config = Config.from_env()
    assert config.web_push_enabled is False
    assert config.web_push_subject is None
    assert config.web_push_key_path == config.state_dir / "web-push-vapid.pem"


def test_enabled_web_push_requires_a_subject(monkeypatch):
    monkeypatch.setenv("VOICE_WEB_PUSH_ENABLED", "true")
    with pytest.raises(ValueError, match="VOICE_WEB_PUSH_SUBJECT"):
        Config.from_env()


@pytest.mark.parametrize(
    "subject",
    [
        "owner@example.invalid",
        "http://example.invalid",
        "mailto:",
        "mailto:owner",
        "mailto:@example.invalid",
        "https://",
        "https://example.invalid:8443",
        "https://example.invalid:8443/",
        "https://example.invalid/",
        "https://example.invalid/contact",
        "https://example.invalid?contact=1",
        "https://user@example.invalid",
    ],
)
def test_web_push_rejects_subjects_the_vapid_library_refuses(monkeypatch, subject):
    monkeypatch.setenv("VOICE_WEB_PUSH_ENABLED", "true")
    monkeypatch.setenv("VOICE_WEB_PUSH_SUBJECT", subject)
    with pytest.raises(ValueError, match="VOICE_WEB_PUSH_SUBJECT must be mailto:"):
        Config.from_env()


@pytest.mark.parametrize(
    "subject", [SUBJECT, "https://example.invalid", "https://push.example.invalid"]
)
def test_web_push_accepts_mailto_and_host_only_https_subjects(
    monkeypatch, tmp_path, subject
):
    monkeypatch.setenv("VOICE_WEB_PUSH_ENABLED", "true")
    monkeypatch.setenv("VOICE_WEB_PUSH_SUBJECT", subject)
    monkeypatch.setenv("VOICE_WEB_PUSH_KEY_FILE", str(tmp_path / "vapid.pem"))
    config = Config.from_env()
    assert config.web_push_subject == subject
    assert config.web_push_key_path == tmp_path / "vapid.pem"
    # What config accepts must be signable, or every push would fail.
    vapid = load_or_create_vapid(config.web_push_key_path)
    vapid.sign({"sub": subject, "aud": "https://push.example.invalid"})


# --- VAPID key -----------------------------------------------------------


def test_vapid_key_is_created_once_privately_and_reused(tmp_path: Path):
    path = tmp_path / "state" / "vapid.pem"
    first = load_or_create_vapid(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(path.parent.glob(".*.tmp"))
    second = load_or_create_vapid(path)
    assert public_key_text(first) == public_key_text(second)
    assert len(b64url_decode(public_key_text(first))) == 65


def test_vapid_key_file_open_to_others_is_refused(tmp_path: Path):
    path = tmp_path / "vapid.pem"
    load_or_create_vapid(path)
    path.chmod(0o644)
    with pytest.raises(OSError, match="group or others"):
        load_or_create_vapid(path)


# --- endpoints -----------------------------------------------------------


@pytest.mark.asyncio
async def test_public_key_is_served_and_survives_restart(config: Config):
    async with TestClient(TestServer(create_app(config))) as client:
        first = await (await client.get("/v1/web-push/public-key")).json()
        settings = await (await client.get("/capture-settings.json")).json()
    assert settings["web_push"] is True
    async with TestClient(TestServer(create_app(config))) as client:
        second = await (await client.get("/v1/web-push/public-key")).json()
    assert first == second
    assert len(b64url_decode(first["public_key"])) == 65


@pytest.mark.asyncio
async def test_subscribe_is_idempotent_and_unsubscribe_removes(config: Config):
    device = Device("https://push.example.invalid/send/abc")
    other = Device("https://push.example.invalid/send/def")
    app = create_app(config)
    async with TestClient(TestServer(app)) as client:
        store = app[STORE_KEY]
        for _ in range(2):
            response = await client.post(
                "/v1/web-push/subscriptions", json=device.subscription
            )
            assert response.status == 200
        assert len(store.list_push_subscriptions()) == 1
        # A re-subscription with fresh keys replaces the stored ones.
        renewed = Device(device.endpoint)
        await client.post("/v1/web-push/subscriptions", json=renewed.subscription)
        await client.post("/v1/web-push/subscriptions", json=other.subscription)
        stored = {item["endpoint"]: item for item in store.list_push_subscriptions()}
        assert set(stored) == {device.endpoint, other.endpoint}
        assert (
            stored[device.endpoint]["p256dh"] == renewed.subscription["keys"]["p256dh"]
        )

        for _ in range(2):  # removing what is already gone is fine
            response = await client.delete(
                "/v1/web-push/subscriptions", json={"endpoint": device.endpoint}
            )
            assert response.status == 200
        remaining = [item["endpoint"] for item in store.list_push_subscriptions()]
        assert remaining == [other.endpoint]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.update(endpoint="http://push.example.invalid/x"),
        lambda s: s.update(endpoint="https://user:pw@push.example.invalid/x"),
        lambda s: s.update(endpoint=None),
        lambda s: s.pop("keys"),
        lambda s: s["keys"].update(p256dh="AAAA"),
        lambda s: s["keys"].update(auth="not base64 !!"),
        lambda s: s["keys"].pop("auth"),
    ],
)
async def test_subscribe_rejects_malformed_subscriptions(config: Config, mutate):
    subscription = Device("https://push.example.invalid/send/abc").subscription
    mutate(subscription)
    app = create_app(config)
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/v1/web-push/subscriptions", json=subscription)
        assert response.status == 400
        assert app[STORE_KEY].list_push_subscriptions() == []


@pytest.mark.asyncio
async def test_web_push_endpoints_are_absent_when_disabled(config: Config):
    app = create_app(replace(config, web_push_enabled=False))
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/v1/web-push/public-key")).status == 404
        assert (await client.post("/v1/web-push/subscriptions", json={})).status == 404
        settings = await (await client.get("/capture-settings.json")).json()
        assert settings["web_push"] is False
    assert not config.web_push_key_path.exists()


def test_subscriptions_table_is_added_to_an_existing_database(tmp_path: Path):
    path = tmp_path / "jobs.sqlite3"
    JobStore(path)
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE push_subscriptions")
    store = JobStore(path)
    store.upsert_push_subscription("https://push.example.invalid/a", "k", "a")
    assert len(store.list_push_subscriptions()) == 1


# --- sending -------------------------------------------------------------


def verify_vapid(headers: dict, subject: str, public_key: str, audience: str) -> None:
    scheme, _, rest = headers["authorization"].partition(" ")
    assert scheme == "vapid"
    fields = dict(part.split("=", 1) for part in rest.split(","))
    assert fields["k"] == public_key
    token = fields["t"]
    header, claims, signature = token.split(".")
    assert json.loads(b64url_decode(header))["alg"] == "ES256"
    claims = json.loads(b64url_decode(claims))
    assert claims["aud"] == audience
    assert claims["sub"] == subject
    raw = b64url_decode(signature)
    key = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), b64url_decode(public_key)
    )
    # Raises InvalidSignature unless the VAPID key made this token.
    key.verify(
        encode_dss_signature(
            int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
        ),
        token.rsplit(".", 1)[0].encode(),
        ec.ECDSA(hashes.SHA256()),
    )


@pytest.mark.asyncio
async def test_new_proposal_sends_one_encrypted_vapid_push_per_subscription(stack):
    clients, store, push, ntfy, _app = stack
    devices = {name: push.subscribe(store, name) for name in ("one", "two")}

    event_id = await clients.notify_proposal(
        proposal(), "http://127.0.0.1:8791/proposals/x"
    )

    assert event_id.startswith("web-push:")
    assert ntfy.posts == []
    assert sorted(item["name"] for item in push.received) == ["one", "two"]
    audience = f"{push.server.scheme}://{push.server.host}:{push.server.port}"
    for item in push.received:
        assert item["headers"]["content-encoding"] == "aes128gcm"
        assert int(item["headers"]["ttl"]) > 0
        verify_vapid(item["headers"], SUBJECT, clients.web_push.public_key, audience)
        payload = devices[item["name"]].decrypt(item["body"])
        assert payload["title"] == "Proposal: Research Note"
        assert "Explore the related idea." in payload["body"]
        assert payload["url"] == f"/proposals/{PROPOSAL_ID}"
        assert payload["tag"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "title", "needle"),
    [
        ("done", "Research note ready", "Research/Idea.md"),
        ("failed", "Research note failed", "The runner crashed."),
    ],
)
async def test_run_results_are_pushed_with_the_proposal_page_as_target(
    stack, status, title, needle
):
    clients, store, push, ntfy, _app = stack
    device = push.subscribe(store, "phone")

    event_id = await clients.notify_proposal_run(
        run_event(status), "obsidian://open?file=Research/Idea.md"
    )

    assert event_id.startswith("web-push:")
    assert ntfy.posts == []
    (item,) = push.received
    payload = device.decrypt(item["body"])
    assert payload["title"] == title
    assert needle in payload["body"]
    assert payload["url"] == f"/proposals/{PROPOSAL_ID}"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [404, 410])
async def test_gone_subscription_is_removed_and_others_still_receive(stack, code):
    clients, store, push, ntfy, _app = stack
    push.statuses["gone"] = code
    push.subscribe(store, "gone")
    alive = push.subscribe(store, "alive")

    event_id = await clients.notify_proposal(proposal(), "http://127.0.0.1:8791/p")

    assert event_id.startswith("web-push:")
    assert ntfy.posts == []
    remaining = [item["endpoint"] for item in store.list_push_subscriptions()]
    assert remaining == [alive.endpoint]


@pytest.mark.asyncio
async def test_ntfy_is_used_when_there_are_no_subscriptions(stack):
    clients, _store, push, ntfy, _app = stack

    event_id = await clients.notify_proposal(proposal(), "http://127.0.0.1:8791/p")

    assert event_id == "ntfy-1"
    assert push.received == []
    assert ntfy.posts[0]["headers"]["Click"] == "http://127.0.0.1:8791/p"


@pytest.mark.asyncio
async def test_ntfy_is_used_when_every_push_fails(stack):
    clients, store, push, ntfy, _app = stack
    push.statuses.update(failing=500, gone=410)
    failing = push.subscribe(store, "failing")
    push.subscribe(store, "gone")

    event_id = await clients.notify_proposal_run(
        run_event("done"), "obsidian://open?file=Research/Idea.md"
    )

    assert event_id == "ntfy-1"
    assert ntfy.posts[0]["headers"]["Click"] == "obsidian://open?file=Research/Idea.md"
    # A server error is transient, so that subscription stays; the gone one does not.
    remaining = [item["endpoint"] for item in store.list_push_subscriptions()]
    assert remaining == [failing.endpoint]


@pytest.mark.asyncio
async def test_ntfy_is_used_when_the_push_service_is_unreachable(stack):
    clients, store, push, ntfy, _app = stack
    push.subscribe(store, "phone")
    await push.server.close()

    event_id = await clients.notify_proposal(proposal(), "http://127.0.0.1:8791/p")

    assert event_id == "ntfy-1"
    assert len(store.list_push_subscriptions()) == 1


REQUEST_ID = "17c1f5bb-5f12-4a4b-b760-0e451d324c52"
FALLBACK_URL = "http://127.0.0.1:8791/fallback"


async def send_capture_completed(clients):
    return await clients.notify(
        "completed",
        "Voice Inbox/Idea.md",
        REQUEST_ID,
        "thread-1",
        "nonce",
        "A short summary.",
    )


async def send_capture_failed(clients):
    return await clients.notify("failed", None, REQUEST_ID, "thread-1", "nonce")


async def send_proposer_failure(clients):
    return await clients.notify_proposer_failure(REQUEST_ID, FALLBACK_URL)


async def send_reminder(clients):
    return await clients.notify_reminder(proposal(), FALLBACK_URL)


# Each of these goes to Web Push first, opening the page named here.
PUSHED = [
    (send_capture_completed, "Voice note completed", "A short summary.", f"/?capture={REQUEST_ID}"),
    (send_capture_failed, "Voice note failed", "could not be processed", f"/?capture={REQUEST_ID}"),
    (send_proposer_failure, "Capture proposer failed", REQUEST_ID, f"/?capture={REQUEST_ID}"),
    (send_reminder, "Reminder", "Research the idea.", f"/proposals/{PROPOSAL_ID}"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("send", "title", "needle", "target"), PUSHED)
async def test_captures_proposer_failures_and_reminders_are_pushed(
    stack, send, title, needle, target
):
    clients, store, push, ntfy, _app = stack
    device = push.subscribe(store, "phone")

    event_id = await send(clients)

    assert event_id.startswith("web-push:")
    assert ntfy.posts == []
    (item,) = push.received
    payload = device.decrypt(item["body"])
    assert payload["title"] == title
    assert needle in payload["body"]
    assert payload["url"] == target


@pytest.mark.asyncio
@pytest.mark.parametrize(("send", "title", "needle", "target"), PUSHED)
async def test_those_notifications_fall_back_to_ntfy_without_subscriptions(
    stack, send, title, needle, target
):
    clients, _store, push, ntfy, _app = stack

    assert await send(clients) == "ntfy-1"

    assert push.received == []
    assert ntfy.posts[0]["headers"]["Title"] == title


@pytest.mark.asyncio
@pytest.mark.parametrize(("send", "title", "needle", "target"), PUSHED)
async def test_those_notifications_fall_back_to_ntfy_when_every_push_fails(
    stack, send, title, needle, target
):
    clients, store, push, ntfy, _app = stack
    push.statuses["broken"] = 500
    push.subscribe(store, "broken")

    assert await send(clients) == "ntfy-1"

    assert len(push.received) == 1
    assert ntfy.posts[0]["headers"]["Title"] == title


@pytest.mark.asyncio
async def test_capture_notification_still_refuses_unsafe_note_paths_before_pushing(
    stack,
):
    clients, store, push, _ntfy, _app = stack
    push.subscribe(store, "phone")

    with pytest.raises(ValueError, match="unsafe note path"):
        await clients.notify("completed", "../escape.md", REQUEST_ID, "t", "n")

    assert push.received == []


@pytest.mark.asyncio
async def test_without_web_push_configured_notifications_use_ntfy(config: Config):
    async with FakeNtfy() as ntfy:
        disabled = replace(config, ntfy_url=ntfy.url, web_push_enabled=False)
        async with ExternalClients(disabled) as clients:
            assert clients.web_push is None
            event_id = await clients.notify_proposal(
                proposal(), "http://127.0.0.1:8791/p"
            )
    assert event_id == "ntfy-1"


@pytest.mark.asyncio
async def test_scheduler_delivers_new_proposals_by_push_and_records_them(stack):
    _clients, store, push, ntfy, app = stack
    device = push.subscribe(store, "phone")
    record = store.create_proposals(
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

    # A second pass must not notify again: the push is recorded as the event.
    await app[PROPOSAL_SCHEDULER_KEY].run_once()
    await app[PROPOSAL_SCHEDULER_KEY].run_once()

    (item,) = push.received
    assert device.decrypt(item["body"])["url"] == f"/proposals/{record['proposal_id']}"
    assert ntfy.posts == []
    stored = store.get_proposal(record["proposal_id"])
    assert stored["notification_event_id"].startswith("web-push:")
