"""Focused unit tests for identifier inventory, TikTok routing/secret isolation, preflight, and idempotency."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException


@pytest.fixture(autouse=True)
def _isolated_mock_test_env(monkeypatch: pytest.MonkeyPatch):
    if not os.environ.get("TEST_DATABASE_URL"):
        mock_url = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
        monkeypatch.setenv("TEST_DATABASE_URL", mock_url)
        monkeypatch.setenv("APPROVED_TEST_DATABASE_URL", mock_url)
    from app.core.config import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _req(headers: dict[str, str], payload: dict, path: str = "/api/v1/webhooks/inbound") -> MagicMock:
    req = MagicMock()
    req.headers = headers
    req.url = SimpleNamespace(path=path)
    raw = json.dumps(payload).encode("utf-8")
    req.body = AsyncMock(return_value=raw)
    req.json = AsyncMock(return_value=payload)
    return req


def test_canonical_identifiers_across_all_supported_platforms() -> None:
    from app.services.webhook_domain import EventType, WebhookEvent
    from app.services.webhook_resolver import _canonical_identifiers

    ts = datetime.now(timezone.utc)
    assert _canonical_identifiers(WebhookEvent(platform="meta", channel="whatsapp", event_type=EventType.MESSAGE_CREATED, event_id="1", timestamp=ts, sender_id="s", payload={"metadata": {"phone_number_id": " 12345 "}}, raw_data={})) == ["12345"]
    assert _canonical_identifiers(WebhookEvent(platform="meta", channel="instagram", event_type=EventType.MESSAGE_CREATED, event_id="2", timestamp=ts, sender_id="s", payload={"page_id": "p1"}, raw_data={"entry": [{"id": "ig1", "messaging": [{"recipient": {"id": "r1"}}]}]})) == ["ig1", "p1", "r1"]
    assert _canonical_identifiers(WebhookEvent(platform="wa_gateway", channel="whatsapp", event_type=EventType.MESSAGE_CREATED, event_id="3", timestamp=ts, sender_id="s", payload={"session_id": " sess_9 "}, raw_data={})) == ["sess_9"]
    tg_hash = "a" * 64
    assert _canonical_identifiers(WebhookEvent(platform="telegram", channel="telegram", event_type=EventType.MESSAGE_CREATED, event_id="4", timestamp=ts, sender_id="s", payload={"telegram_secret_hash": tg_hash, "bot_username": " My_Bot "}, raw_data={})) == [tg_hash]
    assert _canonical_identifiers(WebhookEvent(platform="shopify", channel="store", event_type=EventType.ORDER_CREATED, event_id="5", timestamp=ts, sender_id="s", payload={"shop_domain": " MyShop.myshopify.com "}, raw_data={})) == ["myshop.myshopify.com"]
    assert _canonical_identifiers(WebhookEvent(platform="tiktok", channel="tiktok", event_type=EventType.MESSAGE_CREATED, event_id="6", timestamp=ts, sender_id="s", payload={"shop_id": " shop_77 "}, raw_data={})) == ["shop_77"]


def test_tiktok_secret_isolation_and_bearer_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.services.webhook_adapters import TikTokAdapter
    from app.services.webhook_gateway import WebhookGateway

    adapter = TikTokAdapter()
    body = b'{"type":14,"shop_id":"shop_1","tts_notification_id":"tts_1"}'

    # TikTok Shop secret CANNOT validate TikTok-Signature (Dev)
    monkeypatch.setattr(settings, "TIKTOK_APP_SECRET", "shop_sec", raising=False)
    monkeypatch.setattr(settings, "TIKTOK_APP_KEY", "shop_key", raising=False)
    monkeypatch.setattr(settings, "TIKTOK_CLIENT_SECRET", None, raising=False)
    now = int(time.time())
    dev_sig_using_shop_sec = hmac.new(b"shop_sec", f"{now}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    assert adapter.verify_signature(_req({"TikTok-Signature": f"t={now},s={dev_sig_using_shop_sec}"}, {}), body) is False

    # TikTok Dev secret CANNOT validate TikTok Shop Authorization
    monkeypatch.setattr(settings, "TIKTOK_APP_SECRET", None, raising=False)
    monkeypatch.setattr(settings, "TIKTOK_CLIENT_SECRET", "dev_sec", raising=False)
    shop_sig_using_dev_sec = hmac.new(b"dev_sec", b"shop_key" + body, hashlib.sha256).hexdigest()
    assert adapter.verify_signature(_req({"Authorization": shop_sig_using_dev_sec}, {}), body) is False

    # Generic Authorization: Bearer ... never routes to TikTok on /inbound
    gw = WebhookGateway(MagicMock(), BackgroundTasks())
    payload = {"type": 14, "shop_id": "shop_1"}
    assert gw._detect_platform(_req({"Authorization": "Bearer jwt_tok"}, payload), payload) is None
    # On /tiktok route, Bearer is routed to TikTokAdapter and fails closed (False)
    assert gw._detect_platform(_req({"Authorization": "Bearer jwt_tok"}, payload, "/api/v1/webhooks/tiktok"), payload) == "tiktok"
    assert adapter.verify_signature(_req({"Authorization": "Bearer jwt_tok"}, payload), body) is False

    # Raw 64-hex Shop Authorization routes to tiktok on /inbound
    monkeypatch.setattr(settings, "TIKTOK_APP_SECRET", "shop_sec", raising=False)
    shop_sig = hmac.new(b"shop_sec", b"shop_key" + body, hashlib.sha256).hexdigest()
    assert gw._detect_platform(_req({"Authorization": shop_sig}, payload), payload) == "tiktok"


def test_tiktok_shop_normalization_uses_tts_notification_id() -> None:
    from app.services.webhook_adapters import TikTokAdapter

    adapter = TikTokAdapter()
    ev = adapter.normalize({
        "type": 14,
        "shop_id": "s_123",
        "tts_notification_id": "tts_999",
        "data": {"message_id": "m_1", "sender_id": "u_1", "create_time": 1700000000, "content": '{"text":"hi"}'},
    })
    assert ev is not None
    assert ev.event_id == "tts_999"
    assert ev.payload["shop_id"] == "s_123"
    assert adapter.normalize({"type": 14, "data": {}}) is None


@pytest.mark.asyncio
async def test_webhook_processor_retryable_on_failure_and_concurrent_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.context import ServiceContext
    from app.services.webhook_domain import NormalizedMessage
    from app.services.webhook_processor import WebhookProcessor, _fallback_cache

    _fallback_cache.clear()
    pid = uuid4()
    ctx = ServiceContext(service_name="webhook_gateway", project_id=pid, operation="process_event")
    msg = NormalizedMessage(external_id=f"tts_{uuid4().hex}", content="hi", sender_id="s1", sender_name="S1", platform="tiktok", provider="tiktok")

    proc = WebhookProcessor(MagicMock(), BackgroundTasks())
    monkeypatch.setattr(proc, "_get_or_create_customer", AsyncMock(return_value=SimpleNamespace(id=uuid4(), extra_data={})))
    monkeypatch.setattr(proc, "_trigger_ai_processing", lambda *a, **kw: None)

    # First attempt fails to save -> must remain retryable (not cached as duplicate!)
    monkeypatch.setattr(proc, "_save_message", AsyncMock(return_value=None))
    r_fail = await proc.process_message(ctx, msg)
    assert r_fail == {"status": "skipped", "reason": "duplicate_or_error"}

    # Retry succeeds -> now cached
    monkeypatch.setattr(proc, "_save_message", AsyncMock(return_value=SimpleNamespace(id=uuid4(), content="hi", direction="inbound", platform="tiktok", created_at=datetime.now(timezone.utc))))
    monkeypatch.setattr("app.core.websockets.manager.broadcast_to_project", AsyncMock())
    r_ok = await proc.process_message(ctx, msg)
    assert r_ok["status"] == "processed"

    # Duplicate delivery -> skipped
    r_dup1, r_dup2 = await asyncio.gather(proc.process_message(ctx, msg), proc.process_message(ctx, msg))
    assert r_dup1["status"] == "skipped" and r_dup2["status"] == "skipped"


def test_preflight_sql_covers_all_namespaces_and_safe_jsonb() -> None:
    sql_path = Path(__file__).resolve().parents[2] / "scripts" / "preflight_webhook_discovery.sql"
    src = sql_path.read_text(encoding="utf-8")
    for token in (
        "meta_whatsapp", "meta_social", "wa_gateway", "telegram", "shopify", "tiktok",
        "jsonb_typeof(i.config->'linked_account_ids') = 'array'",
        "jsonb_typeof(i.extra_data->'linked_account_ids') = 'array'",
        "HAVING count(DISTINCT integration_id) > 1",
    ):
        assert token in src
