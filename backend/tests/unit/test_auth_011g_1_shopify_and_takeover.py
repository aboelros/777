"""Unit tests for AUTH-011G.1: Shopify catalog tenant/secret guard & human takeover suppression."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies.tenant import TenantContext, get_tenant_context
from app.api.v1 import catalog
from app.core.context import ServiceContext
from app.core.database import get_db
from app.core.tenant_session import TenantSession
from app.domains.integrations.models import IntegrationStatus
from app.services.dispatch_bridge import is_takeover_active
from app.services.webhook_domain import NormalizedMessage
from app.services.webhook_processor import WebhookProcessor


@pytest.fixture(autouse=True)
def _isolated_mock_test_env(monkeypatch: pytest.MonkeyPatch):
    if not os.environ.get("TEST_DATABASE_URL"):
        mock_url = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
        monkeypatch.setenv("TEST_DATABASE_URL", mock_url)
        monkeypatch.setenv("APPROVED_TEST_DATABASE_URL", mock_url)
    import app.db.models  # noqa: F401
    from app.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _shopify_sig(secret: str, body: bytes) -> str:
    return base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")


def _make_mock_db(execute_side_effect=None, scalar_result=None):
    db = MagicMock()
    db.in_transaction = MagicMock(return_value=True)
    db.add, db.flush, db.commit, db.refresh, db.rollback = MagicMock(), AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    if execute_side_effect is not None:
        db.execute = AsyncMock(side_effect=execute_side_effect)
    else:
        res = MagicMock()
        res.scalars.return_value.first.return_value = scalar_result
        res.scalar_one_or_none.return_value = scalar_result
        db.execute = AsyncMock(return_value=res)
    return db


def _call_sync_shopify(project_id, tenant: TenantContext, db, body: bytes = b'{"id": 1}', headers: dict | None = None):
    app = FastAPI()
    app.include_router(catalog.router, prefix="/catalog")
    app.dependency_overrides[get_tenant_context] = lambda: tenant
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app).post(f"/catalog/{project_id}/sync/shopify", content=body, headers=headers or {})


def test_sync_shopify_connected_uses_tenant_session_and_returns_200():
    pid, secret, body = uuid4(), "shopify_store_secret_123", b'{"id": 42, "title": "Widget"}'
    integ = SimpleNamespace(
        project_id=pid, provider="shopify", status=IntegrationStatus.CONNECTED,
        config={"webhook_secret": secret, "shop_url": "store.myshopify.com"},
    )
    db = _make_mock_db(scalar_result=integ)
    tenant = TenantContext(user_id=uuid4(), project_id=pid, role="owner")
    created_sessions: list[TenantSession] = []

    def _wrap_tenant_session(session, proj_id):
        ts = TenantSession(session, proj_id)
        ts.commit = AsyncMock(wraps=ts.commit)
        created_sessions.append(ts)
        return ts

    with patch("app.api.v1.catalog.TenantSession", side_effect=_wrap_tenant_session) as mock_ts_cls, \
         patch("app.api.v1.catalog.CatalogRepository") as mock_repo_cls, \
         patch("app.api.v1.catalog.CatalogSyncService") as mock_sync_cls:
        mock_repo_cls.return_value.record_delivery_id = AsyncMock(return_value=True)
        mock_sync_cls.return_value.ingest_shopify_product = AsyncMock(return_value={"status": "synced"})
        headers = {
            "X-Shopify-Hmac-Sha256": _shopify_sig(secret, body),
            "X-Shopify-Shop-Domain": "store.myshopify.com", "X-Shopify-Webhook-Id": "deliv-001",
        }
        resp = _call_sync_shopify(pid, tenant, db, body=body, headers=headers)

    assert resp.status_code == 200 and resp.json()["delivery_id"] == "deliv-001"
    mock_ts_cls.assert_called_once_with(db, pid)
    ts = created_sessions[0]
    mock_repo_cls.assert_called_once_with(ts)
    mock_sync_cls.assert_called_once_with(ts)
    ts.commit.assert_awaited_once()
    db.commit.assert_awaited_once()


def test_sync_shopify_no_integration_returns_404():
    pid = uuid4()
    db = _make_mock_db(scalar_result=None)
    tenant = TenantContext(user_id=uuid4(), project_id=pid, role="admin")
    with patch("app.api.v1.catalog.CatalogSyncService") as mock_sync_cls:
        resp = _call_sync_shopify(pid, tenant, db, headers={"X-Shopify-Hmac-Sha256": "sig"})
    assert resp.status_code == 404
    mock_sync_cls.return_value.ingest_shopify_product.assert_not_called()


def test_sync_shopify_missing_store_secret_returns_401():
    pid = uuid4()
    integ = SimpleNamespace(
        project_id=pid, provider="shopify", status=IntegrationStatus.DISCONNECTED, config={"shop_url": "store.myshopify.com"}
    )
    db = _make_mock_db(scalar_result=integ)
    tenant = TenantContext(user_id=uuid4(), project_id=pid, role="owner")
    with patch("app.api.v1.catalog.CatalogSyncService") as mock_sync_cls:
        resp = _call_sync_shopify(pid, tenant, db, headers={"X-Shopify-Hmac-Sha256": "sig"})
    assert resp.status_code == 401
    mock_sync_cls.return_value.ingest_shopify_product.assert_not_called()


def test_sync_shopify_cross_tenant_mismatch_returns_403_before_db():
    db = _make_mock_db()
    tenant = TenantContext(user_id=uuid4(), project_id=uuid4(), role="owner")
    resp = _call_sync_shopify(uuid4(), tenant, db, headers={"X-Shopify-Hmac-Sha256": "sig"})
    assert resp.status_code == 403
    db.execute.assert_not_called()


def test_sync_shopify_viewer_role_returns_403_before_db():
    pid = uuid4()
    db = _make_mock_db()
    tenant = TenantContext(user_id=uuid4(), project_id=pid, role="viewer")
    resp = _call_sync_shopify(pid, tenant, db, headers={"X-Shopify-Hmac-Sha256": "sig"})
    assert resp.status_code == 403
    db.execute.assert_not_called()


def _make_customer(cid, ai_enabled: bool, extra_data: dict):
    return SimpleNamespace(id=cid, name="Alice", ai_enabled=ai_enabled, extra_data=extra_data)


def _make_webhook_db(initial_customer, locked_customer, captured_stmts: list):
    async def _exec(stmt, *args, **kwargs):
        sql_str = str(stmt)
        captured_stmts.append((sql_str, stmt))
        res = MagicMock()
        if "set_config" in sql_str:
            return res
        if "FROM messages" in sql_str:
            res.scalar_one_or_none.return_value = None
        elif "FOR UPDATE" in sql_str or getattr(stmt, "_for_update_arg", None) is not None:
            res.scalar_one_or_none.return_value = locked_customer
        elif "FROM customer_profiles" in sql_str:
            res.scalar_one_or_none.return_value = initial_customer
        else:
            res.scalar_one_or_none.return_value = None
        return res

    return _make_mock_db(execute_side_effect=_exec)


async def _run_process_message(initial_customer, locked_customer, captured_stmts: list):
    pid = uuid4()
    db = _make_webhook_db(initial_customer, locked_customer, captured_stmts)
    proc = WebhookProcessor(db, MagicMock())
    proc._trigger_ai_processing = MagicMock()
    ctx = ServiceContext(service_name="webhook_processor", operation="process_message", project_id=pid)
    msg_data = NormalizedMessage(
        provider="meta", platform="whatsapp", external_id=f"wamid.{uuid4()}", sender_id="cust-1", sender_name="Alice", content="hello"
    )

    def _assign_id(obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc)

    db.add.side_effect = _assign_id
    with patch("app.services.webhook_processor._is_duplicate", new_callable=AsyncMock, return_value=False), \
         patch("app.services.webhook_processor.ws_manager.broadcast_to_project", new_callable=AsyncMock) as mock_ws, \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", new_callable=AsyncMock) as mock_outbox, \
         patch("app.services.dispatch_bridge.bridge_create_intent", new_callable=AsyncMock) as mock_bridge:
        result = await proc.process_message(ctx, msg_data)
    return result, db, proc, mock_ws, mock_outbox, mock_bridge


@pytest.mark.asyncio
async def test_webhook_normal_customer_dispatches_and_triggers_ai():
    cust = _make_customer(uuid4(), ai_enabled=True, extra_data={})
    assert is_takeover_active(cust.ai_enabled, cust.extra_data) is False
    result, db, proc, mock_ws, mock_outbox, mock_bridge = await _run_process_message(cust, cust, [])
    assert result["status"] == "processed" and "ai_suppressed" not in result
    db.add.assert_called_once()
    db.commit.assert_awaited_once()
    mock_ws.assert_awaited_once()
    mock_outbox.assert_awaited_once()
    mock_bridge.assert_awaited_once()
    proc._trigger_ai_processing.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("ai_enabled,extra_data", [(False, {}), (True, {"human_takeover": True})])
async def test_webhook_human_takeover_suppresses_ai_but_persists_and_broadcasts(ai_enabled, extra_data):
    cust = _make_customer(uuid4(), ai_enabled=ai_enabled, extra_data=extra_data)
    assert is_takeover_active(ai_enabled, extra_data) is True
    result, db, proc, mock_ws, mock_outbox, mock_bridge = await _run_process_message(cust, cust, [])
    assert result["ai_suppressed"] is True and result["reason"] == "human_takeover"
    db.add.assert_called_once()
    db.commit.assert_awaited_once()
    mock_ws.assert_awaited_once()
    mock_outbox.assert_not_awaited()
    mock_bridge.assert_not_awaited()
    proc._trigger_ai_processing.assert_not_called()


@pytest.mark.asyncio
async def test_webhook_takeover_release_resumes_ai_dispatch():
    cust = _make_customer(uuid4(), ai_enabled=True, extra_data={"human_takeover": False})
    assert is_takeover_active(cust.ai_enabled, cust.extra_data) is False
    result, db, proc, mock_ws, mock_outbox, mock_bridge = await _run_process_message(cust, cust, [])
    assert result["status"] == "processed" and "ai_suppressed" not in result
    mock_outbox.assert_awaited_once()
    mock_bridge.assert_awaited_once()
    proc._trigger_ai_processing.assert_called_once()


@pytest.mark.asyncio
async def test_webhook_for_update_lock_scopes_project_and_suppresses_ai():
    cid = uuid4()
    initial, locked, captured = _make_customer(cid, ai_enabled=True, extra_data={}), _make_customer(cid, ai_enabled=False, extra_data={}), []
    result, db, proc, mock_ws, mock_outbox, mock_bridge = await _run_process_message(initial, locked, captured)
    for_update_stmts = [sql for sql, s in captured if getattr(s, "_for_update_arg", None) is not None]
    assert len(for_update_stmts) == 1 and "customer_profiles.project_id =" in for_update_stmts[0]
    assert result["ai_suppressed"] is True and result["reason"] == "human_takeover"
    mock_ws.assert_awaited_once()
    mock_outbox.assert_not_awaited()
    mock_bridge.assert_not_awaited()
    proc._trigger_ai_processing.assert_not_called()
