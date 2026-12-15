"""AUTH-017.12 regression tests for Centralized Integration Control Center & Beta Scope Enforcement."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.context import TenantContext
from app.core.uow import UnitOfWork
from app.domains.integrations.models import IntegrationProvider
from app.domains.messages.schemas import MessageSend
from app.domains.messages.service import MessageService
from app.services.integration_control_admin_service import (
    bulk_set_account_policy,
    list_audit_logs,
    set_account_policy,
    set_global_policy,
)
from app.services.integration_policy_service import (
    is_integration_enabled,
    require_integration_enabled,
    reset_policy_stores,
    resolve_effective_policy,
)


def _mock_db_no_tables():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=RuntimeError('relation "integration_global_policies" does not exist'))
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add = MagicMock()
    return db


def _mock_db_with_project(proj_id):
    db = MagicMock()

    async def _exec(stmt, *args, **kwargs):
        sql = str(stmt)
        if "projects" in sql and "integration_" not in sql:
            return MagicMock(scalar_one_or_none=lambda: proj_id)
        raise RuntimeError('relation "integration_global_policies" does not exist')

    db.execute = AsyncMock(side_effect=_exec)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add = MagicMock()
    return db


@pytest.fixture(autouse=True)
def _clean_policy_stores():
    reset_policy_stores()
    yield
    reset_policy_stores()


@pytest.mark.asyncio
async def test_01_beta_defaults_and_fail_closed_invalid_inputs():
    proj_a = uuid4()
    db = _mock_db_no_tables()

    assert await is_integration_enabled(db, proj_a, "facebook") is True
    assert await is_integration_enabled(db, proj_a, "whatsapp") is True
    assert await is_integration_enabled(db, proj_a, "instagram") is True
    for prov in ("shopify", "tiktok", "telegram", "discord"):
        assert await is_integration_enabled(db, proj_a, prov) is False

    # Missing/invalid provider or project fails closed
    assert await is_integration_enabled(db, proj_a, None) is False
    assert await is_integration_enabled(db, proj_a, "unknown_provider") is False
    assert await is_integration_enabled(db, None, "whatsapp") is False
    assert await is_integration_enabled(db, "not-a-uuid", "whatsapp") is False


@pytest.mark.asyncio
async def test_02_global_override_and_confirmation_required():
    proj_a = uuid4()
    db = _mock_db_with_project(proj_a)

    # Global change without confirm=True is rejected
    with pytest.raises(HTTPException) as exc_info:
        await set_global_policy(db, "whatsapp", False, "admin:1", confirm=False)
    assert exc_info.value.status_code == 400

    # Enable account A for instagram, then disable instagram globally -> global wins
    await set_account_policy(db, proj_a, "instagram", True, "admin:1", reason="allow A")
    await set_global_policy(db, "instagram", False, "admin:1", reason="global off", confirm=True)
    eff = await resolve_effective_policy(db, proj_a, "instagram")
    assert eff["global_enabled"] is False
    assert eff["account_enabled"] is True
    assert eff["effective_enabled"] is False
    assert eff["blocked_by"] == "global"


@pytest.mark.asyncio
async def test_03_per_account_isolation_bulk_and_audit_trail(monkeypatch):
    # Exercise underlying preference isolation independently of the release ceiling.
    from app.services import integration_policy_service as policy
    monkeypatch.setattr(policy, "CLOSED_BETA_CHANNELS", frozenset(policy.SUPPORTED_PROVIDERS))
    proj_a, proj_b = uuid4(), uuid4()
    db = _mock_db_with_project(proj_a)

    # Enable TikTok globally, then enable for Account A only -> Account B stays disabled
    await set_global_policy(db, "tiktok", True, "admin:1", reason="pilot tiktok", confirm=True)
    await set_account_policy(db, proj_a, "tiktok", True, "admin:1", reason="enable A")
    assert await is_integration_enabled(db, proj_a, "tiktok") is True
    assert await is_integration_enabled(db, proj_b, "tiktok") is False

    # Bulk operation requires confirmation
    with pytest.raises(HTTPException):
        await bulk_set_account_policy(db, [proj_a, proj_b], "shopify", True, "admin:1", confirm=False)
    await set_global_policy(db, "shopify", True, "admin:1", reason="enable shopify", confirm=True)
    await bulk_set_account_policy(db, [proj_a, proj_b], "shopify", True, "admin:1", reason="bulk on", confirm=True)
    assert await is_integration_enabled(db, proj_a, "shopify") is True
    assert await is_integration_enabled(db, proj_b, "shopify") is True

    logs = await list_audit_logs(db, limit=10)
    assert len(logs) >= 4
    assert logs[0]["admin_actor"] == "admin:1"


@pytest.mark.asyncio
async def test_04_server_side_enforcement_across_api_dispatch_and_signup():
    from app.api.v1.auth import register
    from app.api.v1.integrations import get_shopify_auth_url, get_tiktok_auth_url

    proj_a = uuid4()
    uid = uuid4()
    ctx = TenantContext(project_id=proj_a, user_id=uid, roles=["owner"])
    db = MagicMock()

    async def _exec(stmt, *args, **kwargs):
        sql = str(stmt)
        if "set_config" in sql:
            return MagicMock()
        raise RuntimeError('relation "integration_global_policies" does not exist')

    db.execute = AsyncMock(side_effect=_exec)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add = MagicMock()

    # Public signup disabled by default
    from starlette.requests import Request
    fake_req = Request({"type": "http", "method": "POST", "path": "/api/v1/auth/register", "headers": [], "client": ("127.0.0.1", 12345)})
    with pytest.raises(HTTPException) as reg_exc:
        await register(fake_req, MagicMock(), MagicMock())
    assert reg_exc.value.status_code == 403

    # TikTok & Shopify OAuth endpoints blocked by default
    with pytest.raises(HTTPException) as tt_exc:
        await get_tiktok_auth_url(proj_a, "https://app.example/cb", ctx, db)
    assert tt_exc.value.status_code == 403
    with pytest.raises(HTTPException) as sh_exc:
        await get_shopify_auth_url(proj_a, "demo-shop", "https://app.example/cb", ctx, db)
    assert sh_exc.value.status_code == 403

    from app.services.integration_policy_service import _GLOBAL_STORE
    _GLOBAL_STORE["facebook"]["is_enabled"] = False
    uow = UnitOfWork(db)
    with pytest.raises(HTTPException) as msg_exc:
        await MessageService(uow).send_message(
            ctx, MessageSend(recipient={"id": "fb-1"}, content="hi", provider=IntegrationProvider.FACEBOOK)
        )
    assert msg_exc.value.status_code == 403


@pytest.mark.asyncio
async def test_05_outbox_poller_checks_emergency_stop_before_discovery():
    from app.services.dispatch_recovery import poll_and_dispatch_outbox_batch

    with patch("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=True)), \
         patch("app.services.dispatch_recovery.scheduler_discovery_session") as m_sched:
        res = await poll_and_dispatch_outbox_batch()

    assert res["halted"] == 1
    assert res["discovered"] == 0
    m_sched.assert_not_called()
