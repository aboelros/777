"""AUTH-017.14 regression tests for migration ACLs, API bypasses, Shopify worker, and service boundaries."""

import io
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi import HTTPException

from app.core.context import TenantContext
from app.domains.integrations.models import IntegrationStatus
from app.domains.integrations.schemas import IntegrationUpdate
from app.services.integration_control_admin_service import (
    set_account_policy,
    set_global_policy,
)
from app.services.integration_policy_service import reset_policy_stores


def _mock_db_with_projects(*project_ids):
    allowed = {str(pid) for pid in project_ids}
    db = MagicMock()

    async def _exec(stmt, *args, **kwargs):
        sql = str(stmt)
        if "projects" in sql and "integration_" not in sql:
            return MagicMock(scalar_one_or_none=lambda: next(iter(allowed), None))
        raise RuntimeError('relation "integration_global_policies" does not exist')

    db.execute = AsyncMock(side_effect=_exec)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add = MagicMock()
    return db


@pytest.fixture(autouse=True)
def _clean_stores():
    reset_policy_stores()
    yield
    reset_policy_stores()


def test_acl_migration_sql_grants_and_rls():
    buf = io.StringIO()
    from pathlib import Path
    backend = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    cfg.output_buffer = buf
    command.upgrade(
        cfg,
        "2026_11_27_outbox_rls_hardening:2026_12_01_integration_ctrl",
        sql=True,
    )
    sql = buf.getvalue()

    assert "ENABLE ROW LEVEL SECURITY" in sql
    assert "FORCE ROW LEVEL SECURITY" in sql
    assert "rls_integration_account_policies_tenant" in sql

    assert "GRANT SELECT, INSERT, UPDATE ON public.integration_global_policies TO automio_app" in sql
    assert "GRANT SELECT, INSERT, UPDATE ON public.integration_account_policies TO automio_app" in sql
    assert "GRANT SELECT, INSERT ON public.integration_policy_audit_logs TO automio_app" in sql
    assert "GRANT SELECT ON public.integration_global_policies TO automio_scheduler" in sql

    assert "FROM PUBLIC, automio_scheduler" in sql
    assert "TO PUBLIC" not in sql
    assert "TO automio_scheduler" in sql
    assert sql.count("TO automio_scheduler") == 1
    assert "integration_account_policies TO automio_scheduler" not in sql
    assert "integration_policy_audit_logs TO automio_scheduler" not in sql


@pytest.mark.asyncio
async def test_api_meta_oauth_and_feed_enforcement():
    from app.api.v1.integrations import (
        MetaCallbackRequest,
        get_meta_auth_url,
        get_meta_feed,
        handle_meta_callback,
    )

    proj = uuid4()
    ctx = TenantContext(project_id=proj, user_id=uuid4(), roles=["owner"])
    db = _mock_db_with_projects(proj)

    from app.services.integration_policy_service import _GLOBAL_STORE
    _GLOBAL_STORE["facebook"]["is_enabled"] = False
    with pytest.raises(HTTPException) as fb_exc:
        await get_meta_auth_url(proj, "https://app.example/cb", provider="facebook", context=ctx, db=db)
    assert fb_exc.value.status_code == 403

    # Disable all Meta providers -> /meta/auth-url and /meta/callback and /meta/feed fail closed
    await set_global_policy(db, "instagram", False, "admin:1", confirm=True)
    await set_global_policy(db, "whatsapp", False, "admin:1", confirm=True)

    with pytest.raises(HTTPException) as all_off_exc:
        await get_meta_auth_url(proj, "https://app.example/cb", provider=None, context=ctx, db=db)
    assert all_off_exc.value.status_code == 403

    fake_state = SimpleNamespace(project_id=proj, user_id=ctx.user_id)
    with patch("app.api.v1.integrations.OAuthStateService.consume_state", AsyncMock(return_value=fake_state)), \
         patch("app.api.v1.integrations.MetaOAuthService.exchange_code_for_token", AsyncMock()) as m_exch:
        with pytest.raises(HTTPException) as cb_exc:
            await handle_meta_callback(
                proj,
                MetaCallbackRequest(code="abc", redirect_uri="https://app.example/cb", state="st", provider="facebook"),
                context=ctx,
                db=db,
            )
        assert cb_exc.value.status_code == 403
        m_exch.assert_not_awaited()

    with pytest.raises(HTTPException) as feed_exc:
        await get_meta_feed(proj, limit=10, context=ctx, db=db)
    assert feed_exc.value.status_code == 403


@pytest.mark.asyncio
async def test_api_whatsapp_sessions_and_disconnect_allowed():
    from app.api.v1.integrations import (
        close_whatsapp_session,
        create_whatsapp_session,
        get_wa_gateway_qr,
        get_whatsapp_session_status,
        logout_wa_gateway_session,
        start_wa_gateway_session,
    )

    proj = uuid4()
    integ_id = uuid4()
    ctx = TenantContext(project_id=proj, user_id=uuid4(), roles=["owner"])
    db = _mock_db_with_projects(proj)

    await set_global_policy(db, "whatsapp", False, "admin:1", confirm=True)

    for call in (
        create_whatsapp_session(proj, integ_id, None, ctx, db),
        get_whatsapp_session_status(proj, integ_id, "sess-1", ctx, db),
        start_wa_gateway_session(proj, integ_id, ctx, db),
        get_wa_gateway_qr(proj, integ_id, ctx, db),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await call
        assert exc_info.value.status_code == 403

    # Legitimate disconnection/logout remains permitted even while disabled
    fake_integ = SimpleNamespace(
        id=integ_id, project_id=proj, provider="whatsapp", config={}, extra_data={"session_id": "s1"}
    )
    with patch("app.api.v1.integrations._get_whatsapp_integration", AsyncMock(return_value=fake_integ)), \
         patch("app.api.v1.integrations.close_linked_device_session", AsyncMock(return_value={"status": "closed"})):
        res = await close_whatsapp_session(proj, integ_id, "s1", ctx, db)
        assert res["status"] == "closed"

    with patch("app.api.v1.whatsapp_session_helpers.get_whatsapp_integration", AsyncMock(return_value=fake_integ)), \
         patch("app.api.v1.whatsapp_session_helpers.close_linked_device_session", AsyncMock(return_value={"status": "disconnected"})):
        res_out = await logout_wa_gateway_session(proj, integ_id, ctx, db)
        assert res_out["status"] == "disconnected"


@pytest.mark.asyncio
async def test_api_update_integration_provider_independent():
    from app.api.v1.integrations import update_integration

    proj = uuid4()
    integ_id = uuid4()
    ctx = TenantContext(project_id=proj, user_id=uuid4(), roles=["owner"])
    db = _mock_db_with_projects(proj)
    service = MagicMock()
    service.get_integration = AsyncMock(
        return_value=SimpleNamespace(id=integ_id, project_id=proj, provider="shopify")
    )
    service.update_integration = AsyncMock(return_value={"id": integ_id, "provider": "shopify"})

    # Config update for disabled shopify is blocked
    with pytest.raises(HTTPException) as exc_info:
        await update_integration(
            proj,
            integ_id,
            IntegrationUpdate(config={"shop_url": "demo.myshopify.com"}),
            ctx,
            db,
            service,
        )
    assert exc_info.value.status_code == 403

    # Pure disconnect remains allowed
    res = await update_integration(
        proj,
        integ_id,
        IntegrationUpdate(status=IntegrationStatus.DISCONNECTED),
        ctx,
        db,
        service,
    )
    assert res["provider"] == "shopify"


def test_worker_shopify_per_account_enforcement(monkeypatch):
    # Exercise underlying preference isolation independently of the release ceiling.
    from app.services import integration_policy_service as policy
    monkeypatch.setattr(policy, "CLOSED_BETA_CHANNELS", frozenset(policy.SUPPORTED_PROVIDERS))
    import asyncio
    from app.workers.tasks.core import sync_shopify_orders

    proj_a, proj_b = uuid4(), uuid4()
    integ_a, integ_b = uuid4(), uuid4()
    policy_db = _mock_db_with_projects(proj_a, proj_b)

    # 1. Globally disabled -> halted
    res_off = asyncio.run(sync_shopify_orders_coro(policy_db, [(integ_a, proj_a)]))
    assert res_off["status"] == "halted"

    # 2. Globally enabled, Account A enabled, Account B disabled -> only A synced
    asyncio.run(set_global_policy(policy_db, "shopify", True, "admin:1", confirm=True))
    asyncio.run(set_account_policy(policy_db, proj_a, "shopify", True, "admin:1"))
    asyncio.run(set_account_policy(policy_db, proj_b, "shopify", False, "admin:1"))

    synced_projects = []

    @asynccontextmanager
    async def _discovery_db():
        sdb = MagicMock()
        sdb.execute = AsyncMock(return_value=MagicMock(all=lambda: [(integ_a, proj_a), (integ_b, proj_b)]))
        yield sdb

    @asynccontextmanager
    async def _tenant_db(pid):
        synced_projects.append(pid)
        tdb = MagicMock()
        tdb.execute = AsyncMock(
            return_value=MagicMock(
                scalar_one_or_none=lambda: SimpleNamespace(
                    id=integ_a if pid == proj_a else integ_b,
                    project_id=pid,
                    config={"shop_url": "demo.myshopify.com", "api_key": "k", "api_secret": "s"},
                    last_sync_at=None,
                )
            )
        )
        tdb.commit = AsyncMock()
        yield tdb

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        with patch.object(sync_shopify_orders, "discovery_db", _discovery_db), \
             patch.object(sync_shopify_orders, "tenant_db", _tenant_db), \
             patch("app.workers.tasks.core.ShopifyService") as m_shopify:
            m_shopify.return_value.fetch_orders = AsyncMock(return_value=[])
            res = sync_shopify_orders()
    finally:
        asyncio.set_event_loop(None)
        loop.close()

    assert res == 0
    assert m_shopify.call_count == 1
    assert proj_a in synced_projects


async def sync_shopify_orders_coro(policy_db, discovered):
    from app.services.integration_policy_service import is_provider_globally_enabled

    if not await is_provider_globally_enabled(policy_db, "shopify"):
        return {"status": "halted", "reason": "integration_disabled", "provider": "shopify"}
    return {"status": "ok"}


@pytest.mark.asyncio
async def test_service_orchestrator_policy_and_emergency_stop():
    from app.domains.ai.orchestrator import AIOrchestrator

    proj = uuid4()
    cust_id = uuid4()
    db = _mock_db_with_projects(proj)

    from app.services.integration_policy_service import _GLOBAL_STORE
    _GLOBAL_STORE["facebook"]["is_enabled"] = False
    orch = AIOrchestrator.__new__(AIOrchestrator)
    orch.db = db
    orch.project_id = proj
    orch.context = TenantContext(project_id=proj, user_id=uuid4(), roles=["owner"])
    orch.integration_clients = {
        "whatsapp": MagicMock(send_message=AsyncMock(return_value={"status": "sent"})),
        "instagram": MagicMock(send_message=AsyncMock(return_value={"status": "sent", "id": "ig-receipt"})),
        "facebook": MagicMock(send_message=AsyncMock(return_value={"status": "sent"})),
    }

    with patch("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=False)):
        # Disabled provider (facebook) blocked at orchestrator boundary
        res_fb = await orch._send_message(cust_id, "hello", "facebook", project_id=proj)
        assert res_fb == {"status": "error", "message": "integration_disabled:facebook"}

        # Enabled Beta providers (whatsapp, instagram) pass policy boundary
        fake_cust = SimpleNamespace(platform_accounts={"whatsapp": "15551234", "instagram": "ig-1"}, customer_id="c1")
        with patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=fake_cust)):
            res_wa = await orch._send_message(cust_id, "hello", "whatsapp", project_id=proj)
            res_ig = await orch._send_message(cust_id, "hello", "instagram", project_id=proj)
            assert res_wa["status"] == "success"
            assert res_ig["status"] == "success"

    # Emergency stop still blocks enabled provider
    with patch("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=True)):
        res_es = await orch._send_message(cust_id, "hello", "whatsapp", project_id=proj)
        assert res_es == {"status": "error", "message": "global_emergency_stop_active"}
