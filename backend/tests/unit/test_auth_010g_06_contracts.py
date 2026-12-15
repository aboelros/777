"""Unit tests for AUTH-010G.0.6: Telegram fail-closed verification and Meta message timestamp hardening."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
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


def _make_request(headers: dict[str, str], payload: dict | bytes) -> MagicMock:
    req = MagicMock()
    req.headers = headers
    req.url = MagicMock()
    req.url.path = "/api/v1/webhooks/inbound"
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    req.body = AsyncMock(return_value=raw)
    if not isinstance(payload, bytes):
        req.json = AsyncMock(return_value=payload)
    return req


def test_telegram_direct_verify_signature_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.services.telegram_webhook_security import hash_telegram_secret
    from app.services.webhook_adapters import TelegramAdapter

    adapter = TelegramAdapter()
    for secret in (None, "", "   ", "tg_secret_123"):
        monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_SECRET", secret, raising=False)
        monkeypatch.setattr(settings, "TELEGRAM_SECRET_TOKEN", secret, raising=False)
        assert adapter.verify_signature(_make_request({}, b"{}"), b"{}") is False
        assert adapter.verify_signature(
            _make_request({"X-Telegram-Bot-Api-Secret-Token": "tg_secret_123"}, b"{}"),
            b"{}",
        ) is False

    expected_hash = hash_telegram_secret("tg_secret_123")
    for bad_hash in (None, "", "   "):
        assert adapter.verify_signature(
            _make_request({"X-Telegram-Bot-Api-Secret-Token": "tg_secret_123"}, b"{}"),
            b"{}",
            expected_secret_hash=bad_hash,
        ) is False

    for bad_hdrs in (
        {},
        {"X-Telegram-Bot-Api-Secret-Token": ""},
        {"X-Telegram-Bot-Api-Secret-Token": "   "},
        {"X-Telegram-Bot-Api-Secret-Token": " tg_secret_123"},
        {"X-Telegram-Bot-Api-Secret-Token": "tg_secret_123 "},
        {"X-Telegram-Bot-Api-Secret-Token": "wrong_token"},
    ):
        assert adapter.verify_signature(
            _make_request(bad_hdrs, b"{}"),
            b"{}",
            expected_secret_hash=expected_hash,
        ) is False

    assert adapter.verify_signature(
        _make_request({"X-Telegram-Bot-Api-Secret-Token": "tg_secret_123"}, b"{}"),
        b"{}",
        expected_secret_hash=expected_hash,
    ) is True


@pytest.mark.asyncio
async def test_gateway_telegram_per_integration_and_exact_one_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.integration_policy_service.require_release_channel", lambda _channel: None)
    monkeypatch.setattr("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True))
    from app.core.config import settings
    from app.services.telegram_webhook_security import hash_telegram_secret
    from app.services.webhook_gateway import WebhookGateway

    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_SECRET", "global_secret_123", raising=False)
    monkeypatch.setattr(settings, "TELEGRAM_SECRET_TOKEN", "global_secret_123", raising=False)

    gw = WebhookGateway(MagicMock(), BackgroundTasks())
    gw.resolver.resolve_project = AsyncMock(return_value=None)
    gw._dispatch = AsyncMock()
    tg_body = {"update_id": 11, "message": {"message_id": 2, "text": "hello", "from": {"id": 5}, "chat": {"id": 5}}}

    for hdrs in ({}, {"X-Telegram-Bot-Api-Secret-Token": "   "}, {"X-Telegram-Bot-Api-Secret-Token": "bad token!"}):
        with pytest.raises(HTTPException) as exc:
            await gw.handle_inbound(_make_request(hdrs, tg_body))
        assert exc.value.status_code == 403
        gw.resolver.resolve_project.assert_not_called()

    with pytest.raises(HTTPException) as exc2:
        await gw.handle_inbound(_make_request({"X-Telegram-Bot-Api-Secret-Token": "global_secret_123"}, tg_body))
    assert exc2.value.status_code == 403
    gw.resolver.resolve_project.assert_awaited_once()

    pid = uuid4()
    gw.resolver.resolve_project = AsyncMock(return_value=str(pid))
    res = await gw.handle_inbound(_make_request({"X-Telegram-Bot-Api-Secret-Token": "per_integ_secret_42"}, tg_body))
    assert res == {"status": "processed", "project_id": str(pid)}
    ev = gw.resolver.resolve_project.call_args[0][0]
    assert ev.payload["telegram_secret_hash"] == hash_telegram_secret("per_integ_secret_42")
    gw._dispatch.assert_awaited_once()


def test_meta_ig_fb_and_whatsapp_message_timestamp_hardening() -> None:
    from app.services.webhook_adapters import MetaAdapter
    from app.services.webhook_domain import EventType

    meta = MetaAdapter()

    def _ig_payload(ts=None, include_ts: bool = True) -> dict:
        msg = {"sender": {"id": "u1"}, "recipient": {"id": "p1"}, "message": {"mid": "ig_mid_1", "text": "hi"}}
        if include_ts:
            msg["timestamp"] = ts
        return {"object": "instagram", "entry": [{"id": "p1", "messaging": [msg]}]}

    def _fb_payload(ts=None, include_ts: bool = True) -> dict:
        msg = {"sender": {"id": "u1"}, "recipient": {"id": "p1"}, "message": {"mid": "fb_mid_1", "text": "hi"}}
        if include_ts:
            msg["timestamp"] = ts
        return {"object": "page", "entry": [{"id": "p1", "messaging": [msg]}]}

    def _wa_payload(ts) -> dict:
        return {
            "object": "whatsapp_business_account",
            "entry": [{"changes": [{"value": {
                "contacts": [{"profile": {"name": "Ali"}}],
                "messages": [{"id": "wa_mid_1", "from": "15551234", "type": "text", "text": {"body": "hi"}, "timestamp": ts}],
            }}]}],
        }

    for valid_ms in (1700000000123, "1700000000123"):
        ig_ev = meta._normalize_instagram(_ig_payload(valid_ms))
        fb_ev = meta._normalize_facebook(_fb_payload(valid_ms))
        assert ig_ev is not None and ig_ev.event_type == EventType.MESSAGE_CREATED and ig_ev.event_id == "ig_mid_1"
        assert fb_ev is not None and fb_ev.event_type == EventType.MESSAGE_CREATED and fb_ev.event_id == "fb_mid_1"
        assert isinstance(ig_ev.timestamp, datetime) and isinstance(fb_ev.timestamp, datetime)

    for valid_sec in (1700000000, "1700000000"):
        wa_evs = meta.normalize_events(_wa_payload(valid_sec))
        assert len(wa_evs) == 1
        assert wa_evs[0].event_type == EventType.MESSAGE_CREATED and wa_evs[0].event_id == "wa_mid_1"

    assert meta._normalize_instagram(_ig_payload(include_ts=False)) is None
    assert meta._normalize_facebook(_fb_payload(include_ts=False)) is None

    invalid_ts = [
        None,
        "",
        "   ",
        "not-a-number",
        True,
        False,
        -1,
        "-1",
        float("nan"),
        float("inf"),
        float("-inf"),
        999999999999999999,
    ]
    for bad_ts in invalid_ts:
        assert meta._normalize_instagram(_ig_payload(bad_ts)) is None
        assert meta._normalize_facebook(_fb_payload(bad_ts)) is None
        assert meta.normalize_events(_wa_payload(bad_ts)) == []
