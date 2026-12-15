"""Fault-injection and traceability regression tests for AUTH-011G.2.11."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest


def _tdb_cm(db):
    @asynccontextmanager
    async def _cm(_pid):
        yield db

    return _cm


def _mock_db(execute_side_effect=None):
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.begin_nested = MagicMock(return_value=_tdb_cm(db)(None))
    if execute_side_effect is not None:
        db.execute = AsyncMock(side_effect=execute_side_effect)
    else:
        db.execute = AsyncMock(return_value=MagicMock(rowcount=1, fetchone=MagicMock(return_value=None), scalar_one_or_none=MagicMock(return_value=None)))
    return db


@pytest.mark.asyncio
async def test_repository_update_status_blocks_delivery_failed_from_invoking():
    """Direct repository update_status cannot transition an INVOKING intent to DELIVERY_FAILED."""
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.domains.ai.dispatch.repository import CASPreconditionFailedError, DispatchIntentRepository

    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(rowcount=0))
    repo = DispatchIntentRepository(db)

    with pytest.raises(CASPreconditionFailedError):
        await repo.update_status("msg:1", "lease-tok", DispatchIntentStatus.DELIVERY_FAILED, error_details="timeout")

    compiled = str(db.execute.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    assert "INVOKING" in compiled


@pytest.mark.asyncio
async def test_bridge_fail_intent_overrides_retryable_to_uncertain_when_invoking():
    """bridge_fail_intent(retryable=True) after INVOKING forces UNCERTAIN instead of DELIVERY_FAILED."""
    from app.domains.ai.dispatch.models import DispatchIntentStatus, DispatchPhase
    from app.services.dispatch_bridge import bridge_fail_intent

    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(fetchone=MagicMock(return_value=(DispatchIntentStatus.DISPATCHING.value, DispatchPhase.INVOKING.value))))
    with patch("app.services.dispatch_bridge.DispatchIntentRepository.update_status", AsyncMock()) as m_upd:
        ok = await bridge_fail_intent(db, uuid4(), "lease-tok", "timeout", retryable=True)

    assert ok is True
    assert m_upd.await_args.kwargs["new_status"] == DispatchIntentStatus.UNCERTAIN


@pytest.mark.asyncio
async def test_record_ai_failure_safely_overrides_retryable_on_invoking_and_on_db_error():
    """record_ai_failure_safely(retryable=True) forces non-retryable UNCERTAIN on INVOKING or DB lookup failure."""
    from app.domains.ai.dispatch.models import DispatchIntentStatus, DispatchPhase
    from app.services.dispatch_bridge import record_ai_failure_safely

    pid, mid = str(uuid4()), uuid4()

    # 1. Persisted INVOKING overrides caller retryable=True
    db_inv = _mock_db()
    db_inv.execute = AsyncMock(return_value=MagicMock(fetchone=MagicMock(return_value=(DispatchIntentStatus.DISPATCHING.value, DispatchPhase.INVOKING.value))))
    with patch("app.services.dispatch_bridge.tenant_database_session", _tdb_cm(db_inv)), \
         patch("app.services.dispatch_bridge.fail_outbox_job", AsyncMock()) as m_fail_ob, \
         patch("app.services.dispatch_bridge.bridge_fail_intent", AsyncMock(return_value=True)) as m_fail_in:
        fenced = await record_ai_failure_safely(pid, "dkey-1", 2, mid, "lease-1", TimeoutError("provider timeout"), retryable=True)
    assert fenced is True
    m_fail_ob.assert_awaited_once_with(db_inv, "dkey-1", "provider timeout", retryable=False, fencing_token=2)
    m_fail_in.assert_awaited_once_with(db_inv, mid, "lease-1", "provider timeout", retryable=False)

    # 2. DB phase lookup error fails closed (never retryable=True)
    db_err = _mock_db(execute_side_effect=RuntimeError("db_read_failed"))
    with patch("app.services.dispatch_bridge.tenant_database_session", _tdb_cm(db_err)), \
         patch("app.services.dispatch_bridge.fail_outbox_job", AsyncMock()) as m_fail_ob2, \
         patch("app.services.dispatch_bridge.bridge_fail_intent", AsyncMock(return_value=True)):
        fenced2 = await record_ai_failure_safely(pid, "dkey-2", 2, mid, "lease-2", ConnectionResetError("reset"), retryable=True)
    assert fenced2 is True
    m_fail_ob2.assert_awaited_once_with(db_err, "dkey-2", "reset", retryable=False, fencing_token=2)

    # 3. Pre-INVOKING (CLAIMING) preserves retryable=True
    db_pre = _mock_db()
    db_pre.execute = AsyncMock(return_value=MagicMock(fetchone=MagicMock(return_value=(DispatchIntentStatus.DISPATCHING.value, DispatchPhase.CLAIMING.value))))
    with patch("app.services.dispatch_bridge.tenant_database_session", _tdb_cm(db_pre)), \
         patch("app.services.dispatch_bridge.fail_outbox_job", AsyncMock()) as m_fail_ob3, \
         patch("app.services.dispatch_bridge.bridge_fail_intent", AsyncMock(return_value=True)) as m_fail_in3:
        fenced3 = await record_ai_failure_safely(pid, "dkey-3", 2, mid, "lease-3", RuntimeError("pre_http"), retryable=True)
    assert fenced3 is False
    m_fail_ob3.assert_awaited_once_with(db_pre, "dkey-3", "pre_http", retryable=True, fencing_token=2)
    m_fail_in3.assert_awaited_once_with(db_pre, mid, "lease-3", "pre_http", retryable=True)


@pytest.mark.asyncio
async def test_concurrent_failure_handlers_after_invoking_never_produce_retryable():
    """Concurrent record_ai_failure_safely calls after INVOKING never pass retryable=True."""
    from app.domains.ai.dispatch.models import DispatchIntentStatus, DispatchPhase
    from app.services.dispatch_bridge import record_ai_failure_safely

    pid, mid = str(uuid4()), uuid4()
    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(fetchone=MagicMock(return_value=(DispatchIntentStatus.DISPATCHING.value, DispatchPhase.INVOKING.value))))
    seen_retryable = []

    async def _cap_fail(_db, _dk, _err, *, retryable, **_kw):
        seen_retryable.append(retryable)

    with patch("app.services.dispatch_bridge.tenant_database_session", _tdb_cm(db)), \
         patch("app.services.dispatch_bridge.fail_outbox_job", side_effect=_cap_fail), \
         patch("app.services.dispatch_bridge.bridge_fail_intent", AsyncMock(return_value=True)):
        res = await asyncio.gather(
            record_ai_failure_safely(pid, "dk", 2, mid, "lt", TimeoutError("t1"), retryable=True),
            record_ai_failure_safely(pid, "dk", 2, mid, "lt", ConnectionResetError("t2"), retryable=True),
        )
    assert res == [True, True] and seen_retryable == [False, False]


def test_process_incoming_message_does_not_retry_when_fenced_uncertain():
    """Post-INVOKING commit/finalization failure fences to UNCERTAIN and does not call self.retry."""
    from app.domains.messages.models import MessageDirection
    from app.workers.tasks.ai_tasks import process_incoming_message

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, direction=MessageDirection.INBOUND,
        status="received", provider="whatsapp", platform="whatsapp", external_id="w1",
        content="hi", attachments=None, content_type="text",
    )
    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=msg)))
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(db)), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-1"))), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime.process_customer_message", AsyncMock(side_effect=RuntimeError("commit_boom"))), \
         patch("app.services.dispatch_bridge.record_ai_failure_safely", AsyncMock(return_value=True)), \
         patch.object(process_incoming_message, "retry") as m_retry:
        res = process_incoming_message.run(str(mid), str(pid))
    assert res == {"status": "uncertain", "reason": "commit_boom"}
    m_retry.assert_not_called()


@pytest.mark.asyncio
async def test_provider_id_normalization_and_beta_outbound_traceability():
    """Normalize provider IDs and retain trace metadata on supported WhatsApp outbound."""
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.core.context import TenantContext
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.domains.ai.dispatch.repository import DispatchIntentRepository
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime
    from app.services.dispatch_recovery import finalize_runtime_dispatch
    from app.services.beta_quota import receipt_id

    pid, cid, src_mid = uuid4(), uuid4(), uuid4()
    db = _mock_db()
    added = []
    db.add = MagicMock(side_effect=added.append)
    assert AIOrchestrator._extract_provider_message_id({"ok": True, "result": {"message_id": 88421}}) == "88421"
    cust = SimpleNamespace(id=cid, project_id=pid, name="Cust", avatar_url=None, customer_id="wa_1", platform_accounts={"whatsapp": "201000000001"})
    wa_client = SimpleNamespace(send_message=AsyncMock(return_value={"status": "success", "id": "88421"}))

    rt = CanonicalAIRuntime(db, context=TenantContext(project_id=pid, roles=["system"]))
    rt.integration_clients["whatsapp"] = wa_client
    rt.bind_dispatch_lease(src_mid, "lease-wa", require_lease=True)
    rt._turn_set("send_token", "_active_send_token", "tok-wa")
    meter = SimpleNamespace(token="quota-token", reserve=AsyncMock(), settle=AsyncMock())

    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb_cm(db)), \
         patch("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True)), \
         patch("app.services.subscription_service.SubscriptionService.meter", return_value=meter), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch("app.domains.ai.service_live_runtime.ConversationControlService.validate_and_consume_token", AsyncMock(return_value=(True, "ok"))), \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=True)), \
         patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=cust)):
        res = await rt._send_message(cid, "hello wa", "whatsapp", project_id=pid)

    assert res["status"] == "success"
    assert res["id"] == "88421" and res["provider_message_id"] == "88421"
    assert len(added) == 1
    assert added[0].external_id == "88421"
    assert added[0].status == "sent"
    assert added[0].extra_data == {
        "quota_receipt": receipt_id("quota-token"),
        "dispatch_intent_id": f"msg:{src_mid}",
        "source_message_id": str(src_mid),
        "provider_message_id": "88421",
    }
    meter.reserve.assert_awaited_once()
    meter.settle.assert_awaited_once_with("confirmed")

    # finalize_runtime_dispatch forwards provider_message_id, and complete_intent sets PROVIDER_ACCEPTED
    m_bridge = AsyncMock(return_value=True)
    with patch("app.services.dispatch_recovery.complete_outbox_job", AsyncMock()):
        await finalize_runtime_dispatch(db, src_mid, "dk", 1, "lease-wa", res, m_bridge)
    m_bridge.assert_awaited_once_with(db, src_mid, "lease-wa", provider_message_id="88421")

    repo_db = _mock_db()
    repo = DispatchIntentRepository(repo_db)
    repo.get_by_intent_id = AsyncMock(return_value=SimpleNamespace(status=DispatchIntentStatus.PROVIDER_ACCEPTED.value))
    await repo.complete_intent(f"msg:{src_mid}", "lease-wa", provider_message_id="88421")
    vals = repo_db.execute.await_args.args[0].compile().params
    assert vals["status"] == DispatchIntentStatus.PROVIDER_ACCEPTED.value
    assert vals["provider_message_id"] == "88421"
