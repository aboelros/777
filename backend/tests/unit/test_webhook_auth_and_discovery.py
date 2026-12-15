"""Unit tests for AUTH-010G / AUTH-010G.0.1 webhook provider contracts, discovery, and migration checks."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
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


def _make_request(headers: dict[str, str], payload: dict | bytes) -> MagicMock:
    req = MagicMock()
    req.headers = headers
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    req.body = AsyncMock(return_value=raw)
    if not isinstance(payload, bytes):
        req.json = AsyncMock(return_value=payload)
    return req


def test_telegram_adapter_contract_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.services.telegram_webhook_security import hash_telegram_secret
    from app.services.webhook_adapters import TelegramAdapter

    adapter = TelegramAdapter()
    for secret in (None, "", "   ", "tg_secret_123"):
        monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_SECRET", secret, raising=False)
        monkeypatch.setattr(settings, "TELEGRAM_SECRET_TOKEN", secret, raising=False)
        assert adapter.verify_signature(_make_request({}, b"{}"), b"{}") is False
        assert adapter.verify_signature(_make_request({"X-Telegram-Bot-Api-Secret-Token": "tg_secret_123"}, b"{}"), b"{}") is False

    expected_hash = hash_telegram_secret("tg_secret_123")
    assert adapter.verify_signature(_make_request({}, b"{}"), b"{}", expected_secret_hash=expected_hash) is False
    assert adapter.verify_signature(_make_request({"X-Telegram-Bot-Api-Secret-Token": "   "}, b"{}"), b"{}", expected_secret_hash=expected_hash) is False
    assert adapter.verify_signature(_make_request({"X-Telegram-Bot-Api-Secret-Token": "wrong"}, b"{}"), b"{}", expected_secret_hash=expected_hash) is False
    assert adapter.verify_signature(_make_request({"X-Telegram-Bot-Api-Secret-Token": "tg_secret_123"}, b"{}"), b"{}", expected_secret_hash=expected_hash) is True


def test_tiktok_shop_and_developers_contracts_and_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.services.webhook_adapters import TikTokAdapter

    adapter = TikTokAdapter()
    body = b'{"type": 14, "shop_id": "s1"}'

    # Missing secret fails closed
    monkeypatch.setattr(settings, "TIKTOK_APP_SECRET", None, raising=False)
    monkeypatch.setattr(settings, "TIKTOK_APP_KEY", None, raising=False)
    assert adapter.verify_signature(_make_request({}, body), body) is False

    # TikTok Shop: Authorization = HMAC-SHA256(secret, app_key + raw_body)
    monkeypatch.setattr(settings, "TIKTOK_APP_SECRET", "tt_secret", raising=False)
    monkeypatch.setattr(settings, "TIKTOK_APP_KEY", "appk_", raising=False)
    shop_sig = hmac.new(b"tt_secret", b"appk_" + body, hashlib.sha256).hexdigest()
    assert adapter.verify_signature(_make_request({"Authorization": shop_sig}, body), body) is True
    assert adapter.verify_signature(_make_request({"Authorization": f"Bearer {shop_sig}"}, body), body) is False
    assert adapter.verify_signature(_make_request({"Authorization": shop_sig}, body), body + b" ") is False

    monkeypatch.setattr(settings, "TIKTOK_APP_KEY", "", raising=False)
    assert adapter.verify_signature(_make_request({"Authorization": shop_sig}, body), body) is False

    # TikTok for Developers: TikTok-Signature: t=<ts>,s=<hex> with 300s replay window (uses TIKTOK_CLIENT_SECRET)
    monkeypatch.setattr(settings, "TIKTOK_CLIENT_SECRET", "tt_client_sec", raising=False)
    now = int(time.time())
    dev_sig = hmac.new(b"tt_client_sec", f"{now}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    assert adapter.verify_signature(_make_request({"TikTok-Signature": f"t={now},s={dev_sig}"}, body), body) is True
    assert adapter.verify_signature(_make_request({"TikTok-Signature": f"t={now - 301},s={dev_sig}"}, body), body) is False
    assert adapter.verify_signature(_make_request({"TikTok-Signature": f"t={now},t={now},s={dev_sig}"}, body), body) is False
    assert adapter.verify_signature(_make_request({"TikTok-Signature": f"t={now},s={dev_sig}", "Authorization": shop_sig}, body), body) is False


def test_wa_gateway_rejects_unsigned_even_in_testing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.services.webhook_adapters import WAGatewayAdapter

    monkeypatch.setenv("ENVIRONMENT", "testing")
    monkeypatch.setattr(settings, "ENVIRONMENT", "testing", raising=False)
    for attr in ("WHATSAPP_GATEWAY_CALLBACK_SECRET", "WA_GATEWAY_API_KEY", "WHATSAPP_BAILEYS_API_KEY"):
        monkeypatch.setattr(settings, attr, None, raising=False)
    monkeypatch.delenv("WHATSAPP_GATEWAY_CALLBACK_SECRET", raising=False)
    monkeypatch.delenv("INTERNAL_GATEWAY_SECRET", raising=False)

    assert WAGatewayAdapter().verify_signature(_make_request({}, b"{}"), b"{}") is False


@pytest.mark.asyncio
async def test_gateway_blocks_db_discovery_before_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.services.webhook_gateway import WebhookGateway

    # Isolate historical Telegram authentication from the Closed Beta channel gate.
    monkeypatch.setattr("app.services.integration_policy_service.require_release_channel", lambda _channel: None)
    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_SECRET", "tg_secret_123", raising=False)
    db = MagicMock()
    db.execute = AsyncMock()
    gw = WebhookGateway(db, BackgroundTasks())
    gw.resolver.resolve_project = AsyncMock(return_value=None)
    body = {"message": {"message_id": 1, "text": "hi", "from": {"id": 1}, "chat": {"id": 1}}, "bot_username": "victim"}
    # 1. Missing/malformed header fails closed before resolve_project or db.execute
    for hdrs in ({}, {"X-Telegram-Bot-Api-Secret-Token": "forged invalid!"}):
        with pytest.raises(HTTPException) as exc:
            await gw.handle_inbound(_make_request(hdrs, body))
        assert exc.value.status_code == 403
        gw.resolver.resolve_project.assert_not_called()
        db.execute.assert_not_called()
    # 2. Syntactically valid token still requires exact-one resolve_project and fails with 403 when unmatched
    with pytest.raises(HTTPException) as exc2:
        await gw.handle_inbound(_make_request({"X-Telegram-Bot-Api-Secret-Token": "forged"}, body))
    assert exc2.value.status_code == 403
    gw.resolver.resolve_project.assert_awaited_once()


@pytest.mark.asyncio
async def test_explicit_binding_validates_identifier_and_uniqueness() -> None:
    from app.services.webhook_domain import EventType, WebhookEvent
    from app.services.webhook_resolver import WebhookProjectResolver

    pid_a, pid_b = uuid4(), uuid4()
    tg_hash = hashlib.sha256(b"bot_a_secret").hexdigest()
    it_a = SimpleNamespace(project_id=pid_a, config={"webhook_secret_hash": tg_hash}, extra_data={})
    it_a_dup = SimpleNamespace(project_id=pid_a, config={"webhook_secret_hash": tg_hash}, extra_data={})

    def _mk_db(fn_pid, explicit_rows):
        db = MagicMock()
        r_fn = MagicMock()
        r_fn.scalar_one_or_none.return_value = fn_pid
        r_exp = MagicMock()
        r_exp.scalars.return_value.all.return_value = explicit_rows
        db.execute = AsyncMock(side_effect=[r_fn, MagicMock(), r_exp])
        return db

    ev_ok = WebhookEvent(platform="telegram", channel="telegram", event_type=EventType.MESSAGE_CREATED, event_id="1", timestamp=datetime.now(timezone.utc), sender_id="u", sender_name="U", payload={"telegram_secret_hash": tg_hash}, raw_data={})
    ev_no_id = WebhookEvent(platform="telegram", channel="telegram", event_type=EventType.MESSAGE_CREATED, event_id="2", timestamp=datetime.now(timezone.utc), sender_id="u", sender_name="U", payload={}, raw_data={})

    # Unknown identifier with explicit project -> None (never accepts project just because it exists)
    assert await WebhookProjectResolver(_mk_db(None, [it_a])).resolve_project(ev_no_id, explicit_project_id=pid_a) is None
    # Valid identifier + matching explicit project -> pid_a
    assert await WebhookProjectResolver(_mk_db(None, [it_a])).resolve_project(ev_ok, explicit_project_id=pid_a) == str(pid_a)
    # Duplicate within one project -> None
    assert await WebhookProjectResolver(_mk_db(None, [it_a, it_a_dup])).resolve_project(ev_ok, explicit_project_id=pid_a) is None
    # Forged explicit project when DB fn resolves owner -> None
    assert await WebhookProjectResolver(_mk_db(pid_a, [])).resolve_project(ev_ok, explicit_project_id=pid_b) is None


def test_migration_source_security_definer_invariants() -> None:
    mig = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "2026_11_26_webhook_discovery_fn.py"
    src = re.sub(r'"\s*\n\s*"', "", mig.read_text(encoding="utf-8"))
    for token in (
        "automio_webhook_resolver NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS",
        "SECURITY DEFINER",
        "SET search_path TO 'pg_catalog', 'public', 'pg_temp'",
        "RETURNS uuid",
        "v_row_count <> 1 OR v_proj_count <> 1",
        "REVOKE ALL ON FUNCTION public.resolve_webhook_project_id(text, text, text[]) FROM PUBLIC, anon, authenticated",
        "GRANT EXECUTE ON FUNCTION public.resolve_webhook_project_id(text, text, text[]) TO automio_app",
    ):
        assert token in src
    assert "p_platform = 'tiktok'" in src
    tt_block = src.split("ELSIF p_platform = 'tiktok' THEN", 1)[1].split("ELSE", 1)[0]
    assert "i.status = 'CONNECTED'::public.integrationstatus" in tt_block
    assert "PENDING" not in tt_block

    grant_create = "GRANT CREATE ON SCHEMA public TO automio_webhook_resolver;"
    grant_role = "GRANT automio_webhook_resolver TO %I WITH INHERIT FALSE, SET TRUE"
    alter_owner = "ALTER FUNCTION public.resolve_webhook_project_id(text, text, text[]) OWNER TO automio_webhook_resolver;"
    revoke_role = "REVOKE SET OPTION FOR automio_webhook_resolver FROM %I"
    revoke_create = "REVOKE CREATE ON SCHEMA public FROM automio_webhook_resolver;"
    for stmt in (grant_create, grant_role, alter_owner, revoke_role, revoke_create):
        assert stmt in src
    assert "current_user" in src
    alter_idx = src.index(alter_owner)
    assert src.index(grant_create) < alter_idx
    assert src.index(grant_role) < alter_idx
    assert src.index(revoke_role) > alter_idx
    assert src.index(revoke_create) > alter_idx
