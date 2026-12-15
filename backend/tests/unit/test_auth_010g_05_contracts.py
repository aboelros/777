"""Unit tests for AUTH-010G.0.5: Shopify delivery identity, Telegram secret isolation, and Meta timestamp hardening."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(autouse=True)
def _isolated_mock_test_env(monkeypatch: pytest.MonkeyPatch):
    if not os.environ.get("TEST_DATABASE_URL"):
        mock_url = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
        monkeypatch.setenv("TEST_DATABASE_URL", mock_url)
        monkeypatch.setenv("APPROVED_TEST_DATABASE_URL", mock_url)
    from app.core.config import get_settings
    get_settings.cache_clear()
    import app.db.models  # noqa: F401
    yield
    get_settings.cache_clear()


def _req(headers: dict, body_obj: dict) -> MagicMock:
    raw = json.dumps(body_obj).encode("utf-8")
    r = MagicMock()
    r.headers = headers
    r.url = MagicMock()
    r.url.path = "/api/v1/webhooks/inbound"
    r.body = AsyncMock(return_value=raw)
    r.json = AsyncMock(return_value=body_obj)
    return r


def _shopify_order_payload(order_id: int = 9001, order_number: int = 1001) -> dict:
    return {
        "id": order_id,
        "order_number": order_number,
        "total_price": "49.99",
        "currency": "USD",
        "financial_status": "paid",
        "created_at": "2026-11-26T12:00:00Z",
        "customer": {"id": 555, "first_name": "Sara", "last_name": "Ali"},
        "line_items": [],
    }


def _make_processor(pid):
    from app.services.webhook_processor import WebhookProcessor

    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))
    proc = WebhookProcessor(db, BackgroundTasks())
    proc._get_or_create_customer = AsyncMock(return_value=SimpleNamespace(id=uuid4(), name="Sara", extra_data={}))
    proc._trigger_ai_processing = MagicMock()
    return proc


@pytest.mark.asyncio
async def test_shopify_delivery_identity_and_dedup() -> None:
    from app.core.context import ServiceContext
    from app.services.webhook_adapters import ShopifyAdapter
    from app.services.webhook_domain import NormalizedMessage
    from app.services.webhook_processor import _fallback_cache

    _fallback_cache.clear()
    adapter = ShopifyAdapter()
    payload = _shopify_order_payload(order_id=9001, order_number=1001)

    ev1 = adapter.normalize(payload, webhook_id="wh-deliv-1")
    ev2 = adapter.normalize(payload, webhook_id="wh-deliv-2")
    assert ev1 is not None and ev2 is not None
    assert ev1.event_id == "wh-deliv-1" and ev2.event_id == "wh-deliv-2"
    assert ev1.payload["resource_id"] == "9001" and ev1.payload["order_id"] == "9001"
    assert ev2.payload["resource_id"] == "9001" and ev2.payload["order_id"] == "9001"

    pid = uuid4()
    proc = _make_processor(pid)
    ctx = ServiceContext(service_name="test", project_id=pid, operation="op")
    msg1 = NormalizedMessage(external_id=ev1.event_id, content="o1", sender_id="555", platform="store", provider="shopify")
    msg2 = NormalizedMessage(external_id=ev2.event_id, content="o2", sender_id="555", platform="store", provider="shopify")

    with patch("app.services.webhook_processor.ws_manager.broadcast_to_project", AsyncMock()), \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock(return_value=(True, None))), \
         patch("app.services.webhook_processor.dispatch_bridge.bridge_create_intent", AsyncMock()), \
         patch("app.services.webhook_processor.dispatch_bridge.extract_takeover_version", return_value=0):
        r1 = await proc.process_message(ctx, msg1)
        r2 = await proc.process_message(ctx, msg2)
        dup = await proc.process_message(ctx, msg1)
        assert r1["status"] == "processed" and r2["status"] == "processed"
        assert dup == {"status": "skipped", "reason": "duplicate_external_id"}

        # Cross-tenant same X-Shopify-Webhook-Id processes independently
        pid_b = uuid4()
        proc_b = _make_processor(pid_b)
        ctx_b = ServiceContext(service_name="test", project_id=pid_b, operation="op")
        rb = await proc_b.process_message(ctx_b, msg1)
        assert rb["status"] == "processed"


def test_shopify_missing_and_malformed_webhook_id_fail_closed() -> None:
    from app.services.webhook_adapters import ShopifyAdapter

    adapter = ShopifyAdapter()
    payload = _shopify_order_payload(order_id=9001)
    assert adapter.normalize(payload) is None
    assert adapter.normalize(payload, webhook_id=None) is None
    for bad in ("", "   ", "wh id", "wh\tid", "wh\nid", "wh\x00id", "wh\x7fid", "x" * 257):
        assert adapter.normalize(payload, webhook_id=bad) is None


@pytest.mark.asyncio
async def test_shopify_gateway_propagates_webhook_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.integration_policy_service.require_release_channel", lambda _channel: None)
    monkeypatch.setattr("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True))
    from app.services.webhook_gateway import WebhookGateway

    db = MagicMock()
    gw = WebhookGateway(db, BackgroundTasks())
    adapter = gw.adapters["shopify"]
    monkeypatch.setattr(adapter, "verify_signature", lambda req, body: True)

    pid = uuid4()
    gw.resolver.resolve_project = AsyncMock(return_value=str(pid))
    gw._dispatch = AsyncMock()

    orig_norm = adapter.normalize
    seen_ids = []

    def _spy_norm(payload, webhook_id=None):
        seen_ids.append(webhook_id)
        return orig_norm(payload, webhook_id=webhook_id)

    monkeypatch.setattr(adapter, "normalize", _spy_norm)
    req = _req({"X-Shopify-Hmac-Sha256": "sig", "X-Shopify-Webhook-Id": "wh-gw-42"}, _shopify_order_payload())
    res = await gw.handle_inbound(req)
    assert res["status"] == "processed"
    assert seen_ids == ["wh-gw-42"]
    assert gw._dispatch.call_args[0][0].event_id == "wh-gw-42"


@pytest.mark.asyncio
async def test_telegram_per_integration_secret_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.integration_policy_service.require_release_channel", lambda _channel: None)
    monkeypatch.setattr("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True))
    from app.core.config import settings
    from app.services.telegram_webhook_security import hash_telegram_secret, is_valid_telegram_secret_token
    from app.services.webhook_gateway import WebhookGateway

    # Whitespace rejected by syntax validator
    for bad in (" valid_tok", "valid_tok ", " valid_tok ", "", "bad token!"):
        assert is_valid_telegram_secret_token(bad) is False

    # Global secret alone CANNOT authenticate or bypass exact-one resolution
    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_SECRET", "global_secret_123", raising=False)
    monkeypatch.setattr(settings, "TELEGRAM_SECRET_TOKEN", "global_secret_123", raising=False)

    gw = WebhookGateway(MagicMock(), BackgroundTasks())
    gw.resolver.resolve_project = AsyncMock(return_value=None)
    gw._dispatch = AsyncMock()
    tg_body = {"update_id": 10, "message": {"message_id": 1, "text": "hi", "from": {"id": 1}, "chat": {"id": 1}}}

    # Missing / invalid header -> 403 and resolve_project NOT called
    for hdrs in ({}, {"X-Telegram-Bot-Api-Secret-Token": " global_secret_123"}):
        with pytest.raises(HTTPException) as exc:
            await gw.handle_inbound(_req(hdrs, tg_body))
        assert exc.value.status_code == 403
        gw.resolver.resolve_project.assert_not_called()

    # Unknown/duplicate (resolve_project=None) even with global secret -> 403, lookup was attempted
    with pytest.raises(HTTPException) as exc2:
        await gw.handle_inbound(_req({"X-Telegram-Bot-Api-Secret-Token": "global_secret_123"}, tg_body))
    assert exc2.value.status_code == 403
    gw.resolver.resolve_project.assert_awaited_once()

    # Exact-one per-integration secret -> hashes token, resolves project, dispatches
    pid = uuid4()
    gw.resolver.resolve_project = AsyncMock(return_value=str(pid))
    res = await gw.handle_inbound(_req({"X-Telegram-Bot-Api-Secret-Token": "per_integ_tok_99"}, tg_body))
    assert res == {"status": "processed", "project_id": str(pid)}
    ev = gw.resolver.resolve_project.call_args[0][0]
    assert ev.payload["telegram_secret_hash"] == hash_telegram_secret("per_integ_tok_99")


@pytest.mark.asyncio
async def test_telegram_secret_rotation_invalidates_old_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1.integrations import _setup_telegram_integration
    from app.core.config import settings
    from app.domains.integrations.models import IntegrationStatus
    from app.services.telegram_webhook_security import verify_telegram_secret_hash

    monkeypatch.setattr(settings, "API_BASE_URL", "https://api.example.com", raising=False)
    tokens = []

    class _Resp:
        def __init__(self, d): self._d = d
        def raise_for_status(self): return None
        def json(self): return self._d

    class _Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, u): return _Resp({"ok": True, "result": {"username": "Bot"}})
        async def post(self, u, json=None):
            tokens.append(json["secret_token"])
            return _Resp({"ok": True})

    integ = SimpleNamespace(id=uuid4(), project_id=uuid4(), config={"api_key": "bot"}, extra_data={}, status=IntegrationStatus.PENDING)
    db = MagicMock(commit=AsyncMock(), rollback=AsyncMock())
    with patch("httpx.AsyncClient", return_value=_Client()):
        await _setup_telegram_integration(integ, db)
        await _setup_telegram_integration(integ, db)
    assert len(tokens) == 2 and tokens[0] != tokens[1]
    assert verify_telegram_secret_hash(tokens[0], integ.config["webhook_secret_hash"]) is False
    assert verify_telegram_secret_hash(tokens[1], integ.config["webhook_secret_hash"]) is True


def test_meta_read_delivery_timestamp_hardening() -> None:
    from app.services.webhook_adapters import MetaAdapter
    from app.services.webhook_domain import EventType

    meta = MetaAdapter()
    # Valid numeric ms timestamps preserve deterministic IDs and event fields
    ig_ev = meta._normalize_instagram({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "recipient": {"id": "p1"}, "timestamp": "1700000000123", "read": {"watermark": 1}}]}]})
    fb_r = meta._normalize_facebook({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "timestamp": 1700000000123, "read": {"watermark": 1}}]}]})
    fb_d = meta._normalize_facebook({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "timestamp": "1700000000456", "delivery": {"mids": ["m1"]}}]}]})
    assert ig_ev and ig_ev.event_id == "read_u1_1700000000123" and ig_ev.event_type == EventType.MESSAGE_READ
    assert fb_r and fb_r.event_id == "read_u1_1700000000123" and fb_r.event_type == EventType.MESSAGE_READ
    assert fb_d and fb_d.event_id == "delivery_u1_1700000000456" and fb_d.event_type == EventType.MESSAGE_DELIVERED

    # Invalid/malformed/out-of-range timestamps return None without raising
    bad_ts = [None, "", "   ", "abc", "-1", True, False, -100, float("nan"), float("inf"), float("-inf"), 999999999999999999]
    for ts in bad_ts:
        assert meta._normalize_instagram({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "timestamp": ts, "read": {}}]}]}) is None
        assert meta._normalize_facebook({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "timestamp": ts, "read": {}}]}]}) is None
        assert meta._normalize_facebook({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "timestamp": ts, "delivery": {}}]}]}) is None
    assert meta._normalize_instagram({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "read": {}}]}]}) is None
    assert meta._normalize_facebook({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "read": {}}]}]}) is None
    assert meta._normalize_facebook({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "delivery": {}}]}]}) is None
