"""Outbound alert notifications: the outbox, the signed JSON webhook and the Discord format."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from observenet.core.db import session_scope
from observenet.core.time import utcnow
from observenet.models import Alert, Notification
from observenet.services import alerts as alert_service
from observenet.services import notify
from observenet.workers import tasks

GENERIC_URL = "https://hooks.example.com/observenet"
DISCORD_URL = "https://discord.com/api/webhooks/123456789/token-abc"


class Hook:
    """Stands in for the receiving end; records every request and answers with ``status``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, status: int = 204) -> None:
        self.status = status
        self.requests: list[httpx.Request] = []
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(self.status, text="" if self.status < 400 else '{"message": "nope"}')

        def factory(**kwargs: Any) -> httpx.AsyncClient:
            assert kwargs.get("follow_redirects") is False  # a redirect could carry the alert elsewhere
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(notify.httpx, "AsyncClient", factory)

    def payloads(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


async def fire(title: str = "New device: printer", key: str = "k1", severity: str = "warning") -> int:
    async with session_scope() as session:
        await alert_service.ensure_default_rules(session)
        rule = (await session.execute(select(alert_service.AlertRule).where(
            alert_service.AlertRule.kind == "new_device"))).scalar_one()  # fmt: skip
        rule.severity = severity
        cond = alert_service.Condition(dedup_key=key, breached=True, cleared=False, title=title,
                                       summary="Seen for the first time on 192.168.1.40.")  # fmt: skip
        alert = await alert_service.fire_alert(session, rule=rule, cond=cond, now=utcnow())
        assert alert is not None
        return alert.id


async def resolve(alert_id: int) -> None:
    async with session_scope() as session:
        alert = await session.get(Alert, alert_id)
        assert alert is not None
        await alert_service.resolve_alert(session, alert, now=utcnow(), reason="condition cleared")


async def webhook_rows() -> list[Notification]:
    async with session_scope() as session:
        return list((await session.execute(
            select(Notification).where(Notification.channel == "webhook").order_by(Notification.id))).scalars())  # fmt: skip


async def deliver() -> None:
    await tasks.deliver_webhooks.fn.__wrapped__()


# --------------------------------------------------------------------------- not configured


async def test_nothing_is_queued_or_sent_without_a_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_a: Any, **_k: Any) -> None:
        raise AssertionError("no outbound request may be made without a configured webhook URL")

    monkeypatch.setattr(notify.httpx, "AsyncClient", forbidden)
    await fire()
    await deliver()
    assert await webhook_rows() == []


# --------------------------------------------------------------------------- the outbox


async def test_firing_and_resolving_each_queue_one_notification(
    set_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_config(alert_webhook_url=GENERIC_URL)
    hook = Hook(monkeypatch)
    alert_id = await fire()
    await resolve(alert_id)
    assert [(n.event, n.status) for n in await webhook_rows()] == [
        ("fired", "pending"),
        ("resolved", "pending"),
    ]
    await deliver()
    assert [(n.event, n.status) for n in await webhook_rows()] == [
        ("fired", "delivered"),
        ("resolved", "delivered"),
    ]
    assert [p["event"] for p in hook.payloads()] == ["fired", "resolved"]  # in the order they happened
    await deliver()
    assert len(hook.requests) == 2  # delivered rows are never sent again


async def test_an_alert_change_that_rolls_back_sends_nothing(set_config: Any) -> None:
    set_config(alert_webhook_url=GENERIC_URL)
    with pytest.raises(RuntimeError):
        async with session_scope() as session:
            await alert_service.ensure_default_rules(session)
            rule = (await session.execute(select(alert_service.AlertRule).where(
                alert_service.AlertRule.kind == "new_device"))).scalar_one()  # fmt: skip
            cond = alert_service.Condition(
                dedup_key="rb", breached=True, cleared=False, title="t", summary="s"
            )
            await alert_service.fire_alert(session, rule=rule, cond=cond, now=utcnow())
            raise RuntimeError("the evaluator crashed after firing")
    assert await webhook_rows() == []


async def test_a_failed_send_is_retried_then_given_up(
    set_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_config(alert_webhook_url=GENERIC_URL)
    hook = Hook(monkeypatch, status=500)
    await fire()
    await deliver()
    (row,) = await webhook_rows()
    assert row.status == "pending" and row.detail is not None and "500" in row.detail
    hook.status = 204
    await deliver()
    (row,) = await webhook_rows()
    assert row.status == "delivered" and row.detail is None

    hook.status = 503
    await fire(key="k2")
    async with session_scope() as session:  # pretend it has been failing for longer than we keep trying
        late = (
            await session.execute(select(Notification).where(Notification.status == "pending"))
        ).scalar_one()
        late.created_at = utcnow() - notify.GIVE_UP_AFTER - timedelta(seconds=1)
    await deliver()
    assert [n.status for n in await webhook_rows()] == ["delivered", "failed"]


async def test_one_run_sends_a_bounded_batch(set_config: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    set_config(alert_webhook_url=GENERIC_URL)
    hook = Hook(monkeypatch)
    for i in range(notify.BATCH + 2):
        await fire(key=f"many-{i}")
    await deliver()
    assert len(hook.requests) == notify.BATCH
    await deliver()
    assert len(hook.requests) == notify.BATCH + 2


# --------------------------------------------------------------------------- formats


async def test_generic_webhook_is_signed_and_carries_no_inventory(
    set_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_config(alert_webhook_url=GENERIC_URL, alert_webhook_secret="s3cret-s3cret")  # noqa: S106
    hook = Hook(monkeypatch)
    await fire()
    await deliver()
    (request,) = hook.requests
    assert str(request.url) == GENERIC_URL
    assert (
        request.headers["x-observenet-signature"]
        == hmac.new(b"s3cret-s3cret", request.content, hashlib.sha256).hexdigest()
    )
    payload = json.loads(request.content)
    assert set(payload) == {"event", "id", "kind", "severity", "title", "summary", "state", "started_at"}
    assert payload["event"] == "fired"


@pytest.mark.parametrize(
    ("url", "discord"),
    [
        (DISCORD_URL, True),
        ("https://discordapp.com/api/webhooks/1/t", True),
        ("https://ptb.discord.com/api/webhooks/1/t", True),
        ("https://discord.com/channels/1/2", False),  # a channel page, not a webhook
        ("http://discord.com/api/webhooks/1/t", False),  # Discord webhooks are https only
        ("https://discord.com.evil.example/api/webhooks/1", False),
        (GENERIC_URL, False),
    ],
)
def test_only_discord_webhook_urls_get_the_discord_format(url: str, discord: bool) -> None:
    assert notify.is_discord(url) is discord


async def test_discord_gets_a_readable_message_with_a_link(
    set_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_config(alert_webhook_url=DISCORD_URL, public_url="https://observenet.example.com")
    hook = Hook(monkeypatch)
    alert_id = await fire(severity="critical")
    await resolve(alert_id)
    await deliver()
    fired, resolved = hook.payloads()
    for msg in (fired, resolved):
        assert msg["username"] == "ObserveNet"
        assert msg["allowed_mentions"] == {"parse": []}
        (embed,) = msg["embeds"]
        assert embed["url"] == "https://observenet.example.com/alerts"
        assert embed["footer"]["text"] == f"ObserveNet alert #{alert_id}"
    assert fired["embeds"][0]["title"] == "New device: printer"
    assert fired["embeds"][0]["color"] == notify.DISCORD_COLOURS["critical"]
    assert fired["embeds"][0]["description"] == "Seen for the first time on 192.168.1.40."
    assert resolved["embeds"][0]["title"] == "Resolved: New device: printer"
    assert resolved["embeds"][0]["color"] == notify.RESOLVED_COLOUR
    assert {"name": "Why it cleared", "value": "condition cleared"} in resolved["embeds"][0]["fields"]


async def test_a_device_cannot_ping_the_discord_channel(
    set_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Device names come from the devices themselves; one named @everyone must stay text."""
    set_config(alert_webhook_url=DISCORD_URL)
    hook = Hook(monkeypatch)
    await fire(title="New device: @everyone <@&123> free nitro")
    await deliver()
    (msg,) = hook.payloads()
    assert msg["allowed_mentions"] == {"parse": []}
    assert "content" not in msg  # nothing outside the embed, where mentions never notify anyway


async def test_discord_limits_are_respected_and_local_links_left_out(
    set_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_config(alert_webhook_url=DISCORD_URL)  # public_url left at its http://localhost default
    hook = Hook(monkeypatch)
    await fire(title="x" * 199)
    async with session_scope() as session:
        alert = (await session.execute(select(Alert))).scalar_one()
        alert.summary = "y" * 10_000
    await deliver()
    (embed,) = hook.payloads()[0]["embeds"]
    assert len(embed["title"]) <= 256 and len(embed["description"]) <= 4096
    assert "url" not in embed
