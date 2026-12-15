"""Unit tests for AUTH-011G.1.1: worker-time takeover guard & Shopify exact domain matching."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
from contextlib import asynccontextmanager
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
from app.domains.ai.conversation.service_control import ConversationControlService
from app.domains.ai.dispatch.models import DispatchIntentStatus
from app.domains.integrations.models import IntegrationStatus
from app.services import dispatch_recovery, takeover_guard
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

def _call_sync_shopify(project_id, tenant: TenantContext, db, body: bytes, headers: dict):
    app = FastAPI()
    app.include_router(catalog.router, prefix="/catalog")
    app.dependency_overrides[get_tenant_context] = lambda: tenant
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app).post(f"/catalog/{project_id}/sync/shopify", content=body, headers=headers)

@pytest.mark.asyncio
@pytest.mark.parametrize("ai_enabled,extra_data", [(False, {}), (True, {"human_takeover": True})])
async def test_abort_if_takeover_active_fails_outbox_and_cancels_intent(ai_enabled, extra_data):
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    dedup_key = f"{pid}:meta:wamid.1"
    cust = SimpleNamespace(id=cid, ai_enabled=ai_enabled, extra_data=extra_data)
    captured_sql: list[str] = []
    async def _exec(stmt, *args, **kwargs):
        captured_sql.append(str(stmt))
        res = MagicMock()
        res.scalar_one_or_none.return_value = cust
        return res
    db = _make_mock_db(execute_side_effect=_exec)
    intent = SimpleNamespace(intent_id=f"msg:{mid}", status=DispatchIntentStatus.PENDING.value)
    with patch("app.services.takeover_guard.fail_outbox_job", new_callable=AsyncMock) as mock_fail, \
         patch("app.services.takeover_guard.DispatchIntentRepository") as mock_repo_cls:
        repo = mock_repo_cls.return_value
        repo.get_by_intent_id = AsyncMock(return_value=intent)
        repo.transition_status = AsyncMock()
        aborted = await takeover_guard.abort_if_takeover_active(db, pid, cid, mid, dedup_key)
    assert aborted is True
    assert any("FOR UPDATE" in sql and "customer_profiles.project_id =" in sql for sql in captured_sql)
    mock_fail.assert_awaited_once_with(db, dedup_key, "human_takeover_active", retryable=False, auto_commit=False)
    repo.transition_status.assert_awaited_once_with(
        f"msg:{mid}", DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED, reason="human_takeover_active"
    )
    db.commit.assert_awaited_once()

@pytest.mark.asyncio
async def test_abort_if_takeover_active_returns_false_when_ai_enabled():
    cust = SimpleNamespace(id=uuid4(), ai_enabled=True, extra_data={"human_takeover": False})
    db = _make_mock_db(scalar_result=cust)
    with patch("app.services.takeover_guard.fail_outbox_job", new_callable=AsyncMock) as mock_fail:
        aborted = await takeover_guard.abort_if_takeover_active(db, uuid4(), cust.id, uuid4(), "k")
    assert aborted is False
    mock_fail.assert_not_awaited()
    db.commit.assert_not_awaited()

@pytest.mark.asyncio
async def test_trigger_ai_processing_skips_runtime_and_completion_when_takeover_aborts():
    pid, mid, cid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(id=mid, project_id=pid, customer_id=cid, provider="meta", external_id="wamid.2", content="hi", platform="whatsapp", attachments=None, content_type="text")
    db = _make_mock_db(scalar_result=msg)
    @asynccontextmanager
    async def _tenant_db(_proj_id):
        yield db
    proc = WebhookProcessor(db, MagicMock())
    with patch("app.services.webhook_processor.tenant_database_session", _tenant_db), \
         patch("app.services.ai_outbox_service.claim_outbox_job", new_callable=AsyncMock, return_value=(True, 1)), \
         patch("app.services.takeover_guard.abort_if_takeover_active", new_callable=AsyncMock, return_value=True) as mock_abort, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as mock_runtime_cls, \
         patch("app.services.webhook_processor.dispatch_bridge.bridge_complete_intent", new_callable=AsyncMock) as mock_complete:
        proc._trigger_ai_processing(mid, pid)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    mock_abort.assert_awaited_once()
    mock_runtime_cls.return_value.process_customer_message.assert_not_called()
    mock_complete.assert_not_awaited()

@pytest.mark.asyncio
async def test_poll_and_dispatch_outbox_batch_skips_runtime_when_takeover_aborts():
    pid, mid, cid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(id=mid, project_id=pid, customer_id=cid, provider="meta", external_id="wamid.3", content="hi", platform="whatsapp", attachments=None, content_type="text")
    sdb, tdb = _make_mock_db(), _make_mock_db(scalar_result=msg)
    @asynccontextmanager
    async def _sched_db():
        yield sdb
    @asynccontextmanager
    async def _tenant_db(_proj_id):
        yield tdb
    job = {"project_id": pid, "message_id": mid, "dedup_key": f"{pid}:meta:wamid.3"}
    with patch("app.services.dispatch_recovery.scheduler_discovery_session", _sched_db), \
         patch("app.services.dispatch_recovery.discover_and_throttle_outbox_jobs", new_callable=AsyncMock, return_value=[job]), \
         patch("app.services.dispatch_recovery.tenant_database_session", _tenant_db), \
         patch("app.services.dispatch_recovery.claim_outbox_job", new_callable=AsyncMock, return_value=(True, 1)), \
         patch("app.services.dispatch_recovery.authorize_ai_dispatch", new_callable=AsyncMock, return_value=(False, None)) as mock_abort, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as mock_runtime_cls, \
         patch("app.services.dispatch_bridge.bridge_complete_intent", new_callable=AsyncMock) as mock_complete:
        result = await dispatch_recovery.poll_and_dispatch_outbox_batch()
    assert result == {"discovered": 1, "dispatched": 0, "failed": 0}
    mock_abort.assert_awaited_once()
    mock_runtime_cls.return_value.process_customer_message.assert_not_called()
    mock_complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_conversation_control_service_treats_human_takeover_flag_as_takeover():
    pid, cid = uuid4(), uuid4()
    db_on = _make_mock_db(scalar_result=SimpleNamespace(id=cid, ai_enabled=True, extra_data={"human_takeover": True, "takeover_version": 4}))
    state_on = await ConversationControlService.get_control_state(db_on, pid, cid)
    assert state_on["is_takeover"] is True and state_on["ai_enabled"] is False and state_on["takeover_version"] == 4

    db_off = _make_mock_db(scalar_result=SimpleNamespace(id=cid, ai_enabled=True, extra_data={"human_takeover": False, "takeover_version": 5}))
    state_off = await ConversationControlService.get_control_state(db_off, pid, cid)
    assert state_off["is_takeover"] is False and state_off["ai_enabled"] is True and state_off["takeover_version"] == 5


@pytest.mark.asyncio
async def test_concurrent_takeover_suppresses_both_and_release_resumes_ai():
    pid, cid = uuid4(), uuid4()

    def _make_proc(cust):
        async def _exec(stmt, *args, **kwargs):
            res = MagicMock()
            res.scalar_one_or_none.return_value = cust if ("customer_profiles" in str(stmt) or getattr(stmt, "_for_update_arg", None) is not None) else None
            return res

        db = _make_mock_db(execute_side_effect=_exec)
        db.add.side_effect = lambda obj: setattr(obj, "id", getattr(obj, "id", None) or uuid4()) or setattr(obj, "created_at", getattr(obj, "created_at", None) or datetime.now(timezone.utc))
        proc = WebhookProcessor(db, MagicMock())
        proc._trigger_ai_processing = MagicMock()
        return proc

    cust_active = SimpleNamespace(id=cid, name="Alice", ai_enabled=True, extra_data={"human_takeover": True})
    p1, p2 = _make_proc(cust_active), _make_proc(cust_active)
    ctx = ServiceContext(service_name="webhook_processor", operation="process_message", project_id=pid)
    m1 = NormalizedMessage(provider="meta", platform="whatsapp", external_id="wamid.c1", sender_id="cust-1", sender_name="Alice", content="one")
    m2 = NormalizedMessage(provider="meta", platform="whatsapp", external_id="wamid.c2", sender_id="cust-1", sender_name="Alice", content="two")

    with patch("app.services.webhook_processor._is_duplicate", new_callable=AsyncMock, return_value=False), \
         patch("app.services.webhook_processor.ws_manager.broadcast_to_project", new_callable=AsyncMock), \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", new_callable=AsyncMock) as mock_outbox, \
         patch("app.services.dispatch_bridge.bridge_create_intent", new_callable=AsyncMock) as mock_bridge:
        r1, r2 = await asyncio.gather(p1.process_message(ctx, m1), p2.process_message(ctx, m2))
        assert r1["ai_suppressed"] is True and r2["ai_suppressed"] is True
        mock_outbox.assert_not_awaited()
        mock_bridge.assert_not_awaited()
        p1._trigger_ai_processing.assert_not_called()
        p2._trigger_ai_processing.assert_not_called()

        p3 = _make_proc(SimpleNamespace(id=cid, name="Alice", ai_enabled=True, extra_data={"human_takeover": False}))
        m3 = NormalizedMessage(provider="meta", platform="whatsapp", external_id="wamid.c3", sender_id="cust-1", sender_name="Alice", content="three")
        r3 = await p3.process_message(ctx, m3)
        assert r3["status"] == "processed" and "ai_suppressed" not in r3
        mock_outbox.assert_awaited_once()
        mock_bridge.assert_awaited_once()
        p3._trigger_ai_processing.assert_called_once()


@pytest.mark.parametrize("raw,expected", [
    ("myshop.myshopify.com", "myshop.myshopify.com"),
    ("HTTPS://MYSHOP.MYSHOPIFY.COM/.", "myshop.myshopify.com"),
    ("bad domain.com", None),
    ("myshop.myshopify.com/admin", None),
    ("notadomain", None),
])
def test_canonical_shopify_domain_validation(raw, expected):
    assert catalog._canonical_shopify_domain(raw) == expected


@pytest.mark.parametrize("shop_header,expected_status", [
    ("myshop.myshopify.com", 200),
    ("MYSHOP.MYSHOPIFY.COM", 200),
    ("https://MYSHOP.MYSHOPIFY.COM/.", 200),
    ("myshop", 401),
    ("myshop.myshopify.com.evil.com", 401),
    ("bad domain.com", 401),
    ("myshop.myshopify.com/admin", 401),
    ("notadomain", 401),
    ("other.myshopify.com", 401),
])
def test_sync_shopify_exact_domain_matching(shop_header, expected_status):
    pid, secret, body = uuid4(), "shopify_secret_xyz", b'{"id": 99}'
    integ = SimpleNamespace(
        project_id=pid, provider="shopify", status=IntegrationStatus.CONNECTED,
        config={"webhook_secret": secret, "shop_url": "myshop.myshopify.com"},
    )
    db = _make_mock_db(scalar_result=integ)
    tenant = TenantContext(user_id=uuid4(), project_id=pid, role="owner")
    with patch("app.api.v1.catalog.CatalogRepository") as mock_repo_cls, \
         patch("app.api.v1.catalog.CatalogSyncService") as mock_sync_cls:
        mock_repo_cls.return_value.record_delivery_id = AsyncMock(return_value=True)
        mock_sync_cls.return_value.ingest_shopify_product = AsyncMock(return_value={"status": "synced"})
        headers = {"X-Shopify-Hmac-Sha256": _shopify_sig(secret, body), "X-Shopify-Shop-Domain": shop_header}
        resp = _call_sync_shopify(pid, tenant, db, body=body, headers=headers)
    assert resp.status_code == expected_status
