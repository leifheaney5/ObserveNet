"""Outbound alert notifications: a signed JSON webhook, or a Discord channel.

Delivery goes through the ``notifications`` table as an outbox. Firing or resolving an alert
adds a ``pending`` row in the same transaction as the alert itself, so a notification exists
exactly when the alert change was committed: never for a change that rolled back, and never
lost because Redis was briefly down. A periodic worker task sends pending rows and marks each
``delivered``, or ``failed`` once it has kept failing for ``GIVE_UP_AFTER``.

The URL decides the format. A Discord webhook URL gets a Discord message (Discord rejects
anything else); every other URL gets ObserveNet's own JSON, signed with HMAC-SHA256 when a
secret is configured.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from observenet.core.config import Config, get_config
from observenet.core.db import session_scope
from observenet.core.logging import get_logger
from observenet.models import Alert, Notification

log = get_logger("notify")

CHANNEL = "webhook"
#: How many notifications one delivery run sends. Discord allows about 30 messages a minute per
#: webhook; at one run every 15 s this stays under that, and a run cannot outlast its time limit.
BATCH = 5
TIMEOUT_S = 8.0
#: A notification still failing after this long is marked ``failed`` and no longer retried.
GIVE_UP_AFTER = timedelta(minutes=30)

DISCORD_HOSTS = {"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"}
# Embed colours: red, amber, blue for firing alerts by severity; green once resolved.
DISCORD_COLOURS = {"critical": 0xD93025, "warning": 0xF29900, "info": 0x1A73E8}
RESOLVED_COLOUR = 0x188038


def is_discord(url: str) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and (parts.hostname or "").lower() in DISCORD_HOSTS
        and parts.path.startswith("/api/webhooks/")
    )


def queue(session: AsyncSession, alert: Alert, event: str) -> None:
    """Record that ``event`` ("fired" or "resolved") should be sent for ``alert``.

    Part of the caller's transaction, so it commits or rolls back with the alert change.
    Does nothing when no webhook is configured.
    """
    if get_config().alert_webhook_url:
        session.add(Notification(alert_id=alert.id, channel=CHANNEL, event=event, status="pending"))


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def discord_message(alert: Alert, event: str, cfg: Config) -> dict[str, Any]:
    """A Discord webhook message for one alert change.

    Alert titles and summaries carry device names and other text that devices on the network
    report about themselves, so mentions are switched off: a device named "@everyone" must not
    be able to ping the channel.
    """
    resolved = event == "resolved"
    embed: dict[str, Any] = {
        "title": _clip(("Resolved: " if resolved else "") + alert.title, 256),
        "description": _clip(alert.summary or "", 4000),
        "color": RESOLVED_COLOUR
        if resolved
        else DISCORD_COLOURS.get(alert.severity, DISCORD_COLOURS["warning"]),
        "fields": [
            {"name": "Severity", "value": alert.severity, "inline": True},
            {"name": "Kind", "value": alert.kind, "inline": True},
            {"name": "State", "value": alert.state, "inline": True},
        ],
        "timestamp": (alert.resolved_at if resolved and alert.resolved_at else alert.started_at).isoformat(),
        "footer": {"text": f"ObserveNet alert #{alert.id}"},
    }
    if resolved and alert.resolved_reason:
        embed["fields"].append({"name": "Why it cleared", "value": _clip(alert.resolved_reason, 1000)})
    if cfg.public_origin.startswith(
        "https://"
    ):  # Discord only links http(s); a localhost default helps no one
        embed["url"] = f"{cfg.public_origin}/alerts"
    return {"username": "ObserveNet", "embeds": [embed], "allowed_mentions": {"parse": []}}


def generic_payload(alert: Alert, event: str) -> dict[str, Any]:
    return {
        "event": event, "id": alert.id, "kind": alert.kind, "severity": alert.severity, "title": alert.title,
        "summary": alert.summary, "state": alert.state, "started_at": alert.started_at.isoformat(),
    }  # fmt: skip


def build_request(alert: Alert, event: str, cfg: Config) -> tuple[bytes, dict[str, str]]:
    """The body and headers to POST to the configured URL."""
    payload = (
        discord_message(alert, event, cfg)
        if is_discord(cfg.alert_webhook_url)
        else generic_payload(alert, event)
    )
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "ObserveNet"}
    if cfg.alert_webhook_secret:
        headers["X-ObserveNet-Signature"] = hmac.new(
            cfg.alert_webhook_secret.encode(), body, hashlib.sha256
        ).hexdigest()
    return body, headers


async def _send(client: httpx.AsyncClient, url: str, body: bytes, headers: dict[str, str]) -> str | None:
    """POST once. Returns None on success, otherwise a short reason."""
    try:
        response = await client.post(url, content=body, headers=headers)
    except httpx.HTTPError as exc:
        return f"{type(exc).__name__}"
    if response.is_success:
        return None
    # Discord's error bodies are short JSON; anything else is cut to keep the row small.
    return f"HTTP {response.status_code}: {response.text[:200]}"


async def deliver_pending(*, now: datetime) -> dict[str, int]:
    """Send up to ``BATCH`` pending notifications, oldest first. Each row is updated in its own
    transaction, so a run stopped part way never sends one twice."""
    cfg = get_config()
    counts = {"delivered": 0, "retrying": 0, "failed": 0}
    if not cfg.alert_webhook_url:
        return counts
    async with session_scope() as session:
        ids = list(
            (
                await session.execute(
                    select(Notification.id)
                    .where(Notification.channel == CHANNEL, Notification.status == "pending")
                    .order_by(Notification.id)
                    .limit(BATCH)
                )
            ).scalars()
        )
    if not ids:
        return counts
    async with httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False) as client:
        for nid in ids:
            async with session_scope() as session:
                note = await session.get(Notification, nid)
                if note is None or note.status != "pending":
                    continue
                alert = await session.get(Alert, note.alert_id)
                if alert is None:  # deleted with its alert; nothing to say
                    note.status = "suppressed"
                    continue
                body, headers = build_request(alert, note.event, cfg)
                error = await _send(client, cfg.alert_webhook_url, body, headers)
                if error is None:
                    note.status, note.detail = "delivered", None
                    counts["delivered"] += 1
                elif now - note.created_at >= GIVE_UP_AFTER:
                    note.status, note.detail = "failed", error
                    counts["failed"] += 1
                    log.warning("webhook_gave_up", notification=nid, alert=alert.id, error=error)
                else:
                    note.detail = error
                    counts["retrying"] += 1
                    log.warning("webhook_retrying", notification=nid, alert=alert.id, error=error)
    return counts
