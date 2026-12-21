from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid02
from pywebpush import WebPushException, webpush_async

from .config import Config
from .store import JobStore

log = logging.getLogger(__name__)

# A push the device cannot receive within a day is no longer worth showing.
PUSH_TTL_SECONDS = 24 * 60 * 60
GONE_STATUSES = frozenset({404, 410})


@dataclass(frozen=True, slots=True)
class PushMessage:
    title: str
    body: str
    # Path relative to the app origin that the notification opens.
    url: str
    # Notifications with the same tag replace each other on the device.
    tag: str


def _load_vapid(path: Path) -> Vapid02:
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & 0o077:
        raise OSError(
            f"VAPID key file {path} must not be accessible by group or others"
        )
    return Vapid02.from_pem(path.read_bytes())


def load_or_create_vapid(path: Path) -> Vapid02:
    """Return the persisted VAPID key pair, creating it with mode 0600 on first use."""
    try:
        return _load_vapid(path)
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    vapid = Vapid02()
    vapid.generate_keys()
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(vapid.private_pem())
            target.flush()
            os.fsync(target.fileno())
        try:
            # Publish atomically without replacing a key another process just made.
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)
    return _load_vapid(path)


def public_key_text(vapid: Vapid02) -> str:
    """The application server key in the unpadded base64url form browsers expect."""
    raw = vapid.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class WebPushSender:
    def __init__(self, config: Config, store: JobStore, vapid: Vapid02):
        if not config.web_push_subject:
            raise ValueError("VOICE_WEB_PUSH_SUBJECT is required for Web Push")
        self.config = config
        self.store = store
        self.vapid = vapid
        self.public_key = public_key_text(vapid)

    async def send(self, session: aiohttp.ClientSession, message: PushMessage) -> int:
        """Push to every stored subscription; return how many accepted it."""
        subscriptions = self.store.list_push_subscriptions()
        if not subscriptions:
            return 0
        payload = json.dumps(
            {
                "title": message.title,
                "body": message.body,
                "url": message.url,
                "tag": message.tag,
            },
            separators=(",", ":"),
        )
        results = await asyncio.gather(
            *(self._send_one(session, item, payload) for item in subscriptions)
        )
        return sum(results)

    async def _send_one(
        self, session: aiohttp.ClientSession, subscription: dict[str, str], payload: str
    ) -> bool:
        endpoint = subscription["endpoint"]
        try:
            await webpush_async(
                subscription_info={
                    "endpoint": endpoint,
                    "keys": {
                        "p256dh": subscription["p256dh"],
                        "auth": subscription["auth"],
                    },
                },
                data=payload,
                vapid_private_key=self.vapid,
                vapid_claims={"sub": self.config.web_push_subject},
                ttl=PUSH_TTL_SECONDS,
                timeout=aiohttp.ClientTimeout(total=self.config.http_timeout_seconds),
                aiohttp_session=session,
            )
            return True
        except WebPushException as error:
            if error.status_code in GONE_STATUSES:
                self.store.delete_push_subscription(endpoint)
                log.info(
                    "removed expired push subscription for %s",
                    urlsplit(endpoint).hostname,
                )
            else:
                log.warning(
                    "push to %s failed: %s",
                    urlsplit(endpoint).hostname,
                    error.status_code or error.message,
                )
        except Exception:
            # One unreachable or malformed subscription must not stop the others.
            log.warning("push to %s failed", urlsplit(endpoint).hostname, exc_info=True)
        return False
