from __future__ import annotations

import base64
import binascii
from typing import Any
from urllib.parse import urlsplit

from aiohttp import web

from .store import JobStore
from .web_push import WebPushSender

MAX_ENDPOINT_CHARACTERS = 2048
P256DH_BYTES = 65
AUTH_BYTES = 16


def _json_object(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="expected a JSON object")
    return body


def _endpoint(body: dict[str, Any]) -> str:
    endpoint = body.get("endpoint")
    if not isinstance(endpoint, str) or len(endpoint) > MAX_ENDPOINT_CHARACTERS:
        raise web.HTTPBadRequest(text="invalid subscription endpoint")
    parts = urlsplit(endpoint)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
    ):
        raise web.HTTPBadRequest(text="subscription endpoint must be an https URL")
    return endpoint


def _key(keys: dict[str, Any], name: str, length: int) -> str:
    value = keys.get(name)
    if not isinstance(value, str):
        raise web.HTTPBadRequest(text=f"missing subscription key {name}")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        raise web.HTTPBadRequest(text=f"invalid subscription key {name}") from None
    if len(raw) != length:
        raise web.HTTPBadRequest(text=f"invalid subscription key {name}")
    return value.rstrip("=")


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        return _json_object(await request.json())
    except ValueError:
        raise web.HTTPBadRequest(text="expected JSON") from None


def add_push_routes(
    app: web.Application, store: JobStore, sender: WebPushSender
) -> None:
    async def public_key(_request: web.Request) -> web.Response:
        return web.json_response(
            {"public_key": sender.public_key}, headers={"Cache-Control": "no-store"}
        )

    async def subscribe(request: web.Request) -> web.Response:
        body = await _body(request)
        endpoint = _endpoint(body)
        keys = body.get("keys")
        if not isinstance(keys, dict):
            raise web.HTTPBadRequest(text="missing subscription keys")
        store.upsert_push_subscription(
            endpoint,
            _key(keys, "p256dh", P256DH_BYTES),
            _key(keys, "auth", AUTH_BYTES),
        )
        return web.json_response({"subscribed": True})

    async def unsubscribe(request: web.Request) -> web.Response:
        endpoint = _endpoint(await _body(request))
        store.delete_push_subscription(endpoint)
        return web.json_response({"subscribed": False})

    app.router.add_get("/v1/web-push/public-key", public_key)
    app.router.add_post("/v1/web-push/subscriptions", subscribe)
    app.router.add_delete("/v1/web-push/subscriptions", unsubscribe)
