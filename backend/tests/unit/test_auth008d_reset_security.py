"""AUTH-008D Protected Reset Send Security, Concurrency, Takeover & Dual-Write Tests."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import pytest

from app.core.context import TenantContext
from app.domains.ai.conversation.service_control import ConversationControlService
from app.domains.ai.service_live_runtime import CanonicalAIRuntime
from app.domains.messages.models import Message
from app.services.webhook_processor import WebhookProcessor


def _make_db(scalar_val=None):
    db = AsyncMock()
    db.add = MagicMock()
    nested = AsyncMock()
    db.begin_nested = MagicMock(return_value=nested)
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar_val
    db.execute.return_value = res
    return db


def _tdb_cm(db):
    @asynccontextmanager
    async def _cm(_pid):
        yield db
    return _cm


@pytest.mark.asyncio
async def test_ai_message_cannot_bypass_send_token_and_concurrent_takeover_blocks():
    """Normal AI messages must pass token gate; invalid/consumed/stale takeover tokens are blocked."""
    pid, cid = uuid4(), uuid4()
    db = _make_db()
    rt = CanonicalAIRuntime(db=db, context=TenantContext(project_id=pid, roles=["system"]))

    # Missing token aborted
    rt.bind_dispatch_lease(uuid4(), "lease-tok")
    rt._active_send_token = None
    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb_cm(db)):
        res_missing = await rt._send_message(customer_id=cid, message="hi", channel="whatsapp", project_id=pid)
    assert res_missing["status"] == "aborted" and res_missing["reason"] == "missing_send_token"

    # Invalid / tampered token rejected
    ok_bad, reason_bad = await ConversationControlService.validate_and_consume_token(db, "bad.token", pid, cid)
    assert ok_bad is False

    # Concurrent takeover race: operator bumps takeover_version 1 -> 2 while AI holds v1 token
    state = {"ai_enabled": True, "takeover_version": 1}
    tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", takeover_version=1)

    async def _db_exec(_stmt):
        await asyncio.sleep(0.01)
        r = MagicMock()
        r.scalar_one_or_none.return_value = SimpleNamespace(
            id=cid, project_id=pid, ai_enabled=state["ai_enabled"], extra_data={"takeover_version": state["takeover_version"]}
        )
        return r

    db.execute = AsyncMock(side_effect=_db_exec)

    async def _operator_takeover():
        state["ai_enabled"] = False
        state["takeover_version"] = 2

    ok_race, _ = await asyncio.gather(
        ConversationControlService.validate_and_consume_token(db, tok, pid, cid),
        _operator_takeover(),
    )
    assert ok_race[0] is False


@pytest.mark.asyncio
async def test_system_control_rejects_arbitrary_type_cross_tenant_and_takeover():
    """/reset path rejects non-allowlisted types, cross-tenant customers, and superseded takeover_version."""
    pid, other_pid, cid = uuid4(), uuid4(), uuid4()
    db = _make_db()
    rt = CanonicalAIRuntime(db=db, context=TenantContext(project_id=pid, roles=["system"]))

    # Non-allowlisted control_type (cannot send arbitrary AI content)
    r_bad = await rt._send_system_control_message(cid, "arbitrary_ai_reply", "whatsapp", pid)
    assert r_bad["status"] == "error" and "Forbidden" in r_bad["message"]

    # Cross-tenant customer rejected
    prof_repo = MagicMock()
    prof_repo.get_profile_by_context = AsyncMock(return_value=SimpleNamespace(id=cid, project_id=other_pid, ai_enabled=True, extra_data={}))
    with patch("app.domains.customers.repository.CustomerProfileRepository", return_value=prof_repo):
        r_xt = await rt._send_system_control_message(cid, "reset_confirmation", "whatsapp", pid)
    assert r_xt["status"] == "error" and "cross-tenant" in r_xt["message"]

    # Superseded takeover_version rejected
    prof_repo.get_profile_by_context = AsyncMock(return_value=SimpleNamespace(id=cid, project_id=pid, ai_enabled=True, extra_data={"takeover_version": 3}))
    with patch("app.domains.customers.repository.CustomerProfileRepository", return_value=prof_repo):
        r_ver = await rt._send_system_control_message(cid, "reset_confirmation", "whatsapp", pid, expected_takeover_version=1)
    assert r_ver["status"] == "aborted" and "superseded" in r_ver["message"]


@pytest.mark.asyncio
async def test_system_control_idempotency_and_provider_failure_no_commit():
    """Repeated /reset is idempotent; provider failure returns error without committing Message."""
    pid, cid = uuid4(), uuid4()
    existing = Message(id=uuid4(), project_id=pid, customer_id=cid, external_id="wamid.prev", content="ok")
    db = _make_db(scalar_val=existing)
    rt = CanonicalAIRuntime(db=db, context=TenantContext(project_id=pid, roles=["system"]))

    prof = SimpleNamespace(id=cid, project_id=pid, ai_enabled=True, phone="+201000000000", platform_accounts={}, customer_id="u1", extra_data={"takeover_version": 1})
    prof_repo = MagicMock(get_profile_by_context=AsyncMock(return_value=prof))
    int_repo = MagicMock(get_by_provider=AsyncMock(return_value=SimpleNamespace(project_id=pid, status="connected", extra_data={"session_id": "s1"}, config={})))

    with patch("app.domains.customers.repository.CustomerProfileRepository", return_value=prof_repo), \
         patch("app.domains.integrations.repository.IntegrationRepository", return_value=int_repo):
        dup = await rt._send_system_control_message(cid, "reset_confirmation", "whatsapp", pid, external_id="evt-1", expected_takeover_version=1)
    assert dup["status"] == "duplicate_ignored"

    # Provider failure -> returns error and does NOT add/commit Message
    db2 = _make_db(scalar_val=None)
    rt2 = CanonicalAIRuntime(db=db2, context=TenantContext(project_id=pid, roles=["system"]))
    rt2.integration_clients["whatsapp"] = AsyncMock(send_message=AsyncMock(return_value={"status": "error", "message": "gateway down"}))
    with patch("app.domains.customers.repository.CustomerProfileRepository", return_value=prof_repo), \
         patch("app.domains.integrations.repository.IntegrationRepository", return_value=int_repo):
        err = await rt2._send_system_control_message(cid, "reset_confirmation", "whatsapp", pid, external_id="evt-2", expected_takeover_version=1)
    assert err["status"] == "error" and "gateway down" in err["message"]
    db2.add.assert_not_called()
    db2.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_dual_write_crash_between_commits_records_failure_safely():
    """Section 7: crash after claim_outbox_job + bridge_claim_lease commit invokes record_ai_failure_safely."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(id=mid, project_id=pid, customer_id=cid, provider="meta", platform="whatsapp", external_id="w1", content="hi", attachments=None, content_type="text")
    db = _make_db(scalar_val=msg)

    @asynccontextmanager
    async def _tds(_pid):
        yield db

    proc = WebhookProcessor(db=AsyncMock(), background_tasks=MagicMock())
    coros = []
    with patch("app.services.webhook_processor.asyncio.get_running_loop", return_value=SimpleNamespace(create_task=coros.append)):
        proc._trigger_ai_processing(mid, pid)

    with patch("app.services.webhook_processor.tenant_database_session", _tds), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock(return_value="lease-1")), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime", side_effect=RuntimeError("crash mid-turn")), \
         patch("app.services.dispatch_bridge.record_ai_failure_safely", AsyncMock()) as mock_fail:
        await coros[0]

    assert db.commit.await_count == 1  # claim lease committed before crash
    mock_fail.assert_awaited_once()
    assert mock_fail.call_args.args[4] == "lease-1"
