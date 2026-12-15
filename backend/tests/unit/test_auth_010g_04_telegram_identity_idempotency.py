"""Focused tests for AUTH-010G.0.4: Telegram onboarding, event identity, content dedup, and post-pruning idempotency."""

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

from app.services.telegram_webhook_security import (
    TELEGRAM_SECRET_TOKEN_RE,
    hash_telegram_secret,
    is_valid_telegram_secret_token,
    verify_telegram_secret_hash,
)


def _req(headers: dict, body_obj: dict) -> MagicMock:
    raw = json.dumps(body_obj).encode("utf-8")
    r = MagicMock()
    r.headers = headers
    r.url = MagicMock()
    r.url.path = "/api/v1/webhooks/inbound"
    r.body = AsyncMock(return_value=raw)
    r.json = AsyncMock(return_value=body_obj)
    return r


@pytest.mark.asyncio
async def test_telegram_onboarding_stores_only_hash_and_rotates(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1.integrations import _setup_telegram_integration
    from app.core.config import settings
    from app.domains.integrations.models import IntegrationStatus

    monkeypatch.setattr(settings, "API_BASE_URL", "https://api.example.com", raising=False)
    sent_payloads = []

    class _FakeResp:
        def __init__(self, data):
            self._data = data
        def raise_for_status(self):
            return None
        def json(self):
            return self._data

    class _FakeClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url):
            return _FakeResp({"ok": True, "result": {"username": "TestBot"}})
        async def post(self, url, json=None):
            sent_payloads.append((url, json))
            return _FakeResp({"ok": True})

    integ = SimpleNamespace(id=uuid4(), project_id=uuid4(), config={"api_key": "bot_tok"}, extra_data={}, status=IntegrationStatus.PENDING)
    db = MagicMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    with patch("httpx.AsyncClient", return_value=_FakeClient()):
        await _setup_telegram_integration(integ, db)
        first_token = sent_payloads[0][1]["secret_token"]
        assert TELEGRAM_SECRET_TOKEN_RE.fullmatch(first_token)
        assert integ.config["webhook_secret_hash"] == hash_telegram_secret(first_token)
        assert first_token not in json.dumps(integ.config)
        assert first_token not in json.dumps(integ.extra_data)

        await _setup_telegram_integration(integ, db)
        second_token = sent_payloads[1][1]["secret_token"]
        assert second_token != first_token
        assert integ.config["webhook_secret_hash"] == hash_telegram_secret(second_token)


@pytest.mark.asyncio
async def test_telegram_onboarding_db_failure_triggers_delete_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1.integrations import _setup_telegram_integration
    from app.core.config import settings
    from app.domains.integrations.models import IntegrationStatus

    monkeypatch.setattr(settings, "API_BASE_URL", "https://api.example.com", raising=False)
    calls = []

    class _FakeResp:
        def __init__(self, data):
            self._data = data
        def raise_for_status(self):
            return None
        def json(self):
            return self._data

    class _FakeClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url):
            return _FakeResp({"ok": True, "result": {"username": "TestBot"}})
        async def post(self, url, json=None):
            calls.append(url)
            return _FakeResp({"ok": True})

    integ = SimpleNamespace(id=uuid4(), project_id=uuid4(), config={"api_key": "bot_tok"}, extra_data={}, status=IntegrationStatus.PENDING)
    db = MagicMock()
    db.commit = AsyncMock(side_effect=RuntimeError("db down"))
    db.rollback = AsyncMock()

    with patch("httpx.AsyncClient", return_value=_FakeClient()):
        with pytest.raises(RuntimeError, match="db down"):
            await _setup_telegram_integration(integ, db)
    db.rollback.assert_awaited_once()
    assert any(u.endswith("/deleteWebhook") for u in calls)


@pytest.mark.asyncio
async def test_telegram_gateway_per_integration_hash_auth_and_untrusted_body_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise historical gateway authentication independent of the Closed Beta channel gate.
    monkeypatch.setattr("app.services.integration_policy_service.require_release_channel", lambda _channel: None)
    from app.core.config import settings
    from app.services.webhook_gateway import WebhookGateway
    from app.services.webhook_resolver import _canonical_identifiers

    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_SECRET", None, raising=False)
    monkeypatch.setattr(settings, "TELEGRAM_SECRET_TOKEN", None, raising=False)

    db = MagicMock()
    db.execute = AsyncMock()
    gw = WebhookGateway(db, BackgroundTasks())
    gw.resolver.resolve_project = AsyncMock(return_value=None)

    # Missing/invalid header fails closed with 403 and zero DB calls
    bad_req = _req({"X-Telegram-Bot-Api-Secret-Token": "bad token with spaces!"}, {"message": {"message_id": 1, "text": "hi", "from": {"id": 1}, "chat": {"id": 1}}})
    with pytest.raises(HTTPException) as exc:
        await gw.handle_inbound(bad_req)
    assert exc.value.status_code == 403
    db.execute.assert_not_called()

    # Valid-format header that does not resolve to an active integration also fails closed with 403
    unmatched_req = _req({"X-Telegram-Bot-Api-Secret-Token": "valid_token_abc123"}, {"message": {"message_id": 2, "text": "hi", "from": {"id": 1}, "chat": {"id": 1}}, "bot_username": "victim"})
    with pytest.raises(HTTPException) as exc2:
        await gw.handle_inbound(unmatched_req)
    assert exc2.value.status_code == 403
    called_event = gw.resolver.resolve_project.call_args[0][0]
    assert _canonical_identifiers(called_event) == [hash_telegram_secret("valid_token_abc123")]
    assert verify_telegram_secret_hash("valid_token_abc123", _canonical_identifiers(called_event)[0])
    assert is_valid_telegram_secret_token("valid_token_abc123")


def test_event_identity_rejects_missing_ids_and_unstable_timestamps() -> None:
    from app.services.webhook_adapters import MetaAdapter, TikTokAdapter, WAGatewayAdapter

    wa = WAGatewayAdapter()
    assert wa.normalize({"event": "connection.update", "status": "connected"}) is None
    assert wa.normalize({"event": "connection.update", "session_id": "s1"}) is None
    ev1 = wa.normalize({"event": "connection.update", "session_id": "s1", "status": "connected"})
    ev2 = wa.normalize({"event": "connection.update", "session_id": "s1", "status": "connected"})
    assert ev1 is not None and ev1.event_id == "wa_conn_s1_connected" and ev1.event_id == ev2.event_id

    meta = MetaAdapter()
    assert meta._normalize_instagram({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "read": {}}]}]}) is None
    assert meta._normalize_facebook({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "read": {}}]}]}) is None
    assert meta._normalize_facebook({"entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "delivery": {}}]}]}) is None
    assert TikTokAdapter().normalize({"event": "message.receive", "content": {"message_id": "m1"}}) is None


@pytest.mark.asyncio
async def test_distinct_identical_short_messages_not_dropped_and_post_prune_duplicate_ignored() -> None:
    from app.core.context import ServiceContext
    from app.services.webhook_domain import NormalizedMessage
    from app.services.webhook_processor import WebhookProcessor, _fallback_cache

    _fallback_cache.clear()
    pid = uuid4()
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()

    cust = SimpleNamespace(id=uuid4(), name="Ali", extra_data={})
    proc = WebhookProcessor(db, BackgroundTasks())
    proc._get_or_create_customer = AsyncMock(return_value=cust)
    proc._trigger_ai_processing = MagicMock()

    # Two distinct messages with identical text "ok" but different external_ids
    msg_rows = iter([None, None])
    db.execute = AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(scalar_one_or_none=lambda: next(msg_rows, None)))

    with patch("app.services.webhook_processor.ws_manager.broadcast_to_project", AsyncMock()), \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock(return_value=(True, None))), \
         patch("app.services.webhook_processor.dispatch_bridge.bridge_create_intent", AsyncMock()), \
         patch("app.services.webhook_processor.dispatch_bridge.extract_takeover_version", return_value=0):
        ctx = ServiceContext(service_name="test", project_id=pid, operation="op")
        r1 = await proc.process_message(ctx, NormalizedMessage(external_id="m1", content="ok", sender_id="u1", platform="telegram", provider="telegram"))
        r2 = await proc.process_message(ctx, NormalizedMessage(external_id="m2", content="ok", sender_id="u1", platform="telegram", provider="telegram"))
        assert r1["status"] == "processed"
        assert r2["status"] == "processed"

        # Delayed duplicate after outbox pruning: _fallback_cache cleared, existing_msg present in messages table
        _fallback_cache.clear()
        existing = SimpleNamespace(id=uuid4(), content="ok", direction="inbound", platform="telegram", created_at=None)
        db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: existing))
        r3 = await proc.process_message(ctx, NormalizedMessage(external_id="m1", content="ok", sender_id="u1", platform="telegram", provider="telegram"))
        assert r3 == {"status": "skipped", "reason": "duplicate_or_error"}
        assert proc._trigger_ai_processing.call_count == 2
