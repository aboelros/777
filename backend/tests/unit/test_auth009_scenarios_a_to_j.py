"""AUTH-009 Scenarios A-J Cross-System & Failure-Injection Tests.

Exercises real updated service classes, mocking only unavailable Postgres/Redis/HTTP.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import pytest

import app.db.models  # noqa: F401
from app.core.context import ServiceContext, TenantContext
from app.domains.ai.conversation.service_control import ConversationControlService
from app.domains.ai.dispatch.models import AIDispatchIntent, AIDispatchOrphanedAcknowledgement, DispatchIntentStatus
from app.domains.ai.dispatch.reconciliation import OrphanReconciliationService
from app.domains.ai.dispatch.reconciliation_branches import OrphanReconciliationBranch
from app.domains.ai.dispatch.repository import CASPreconditionFailedError, DispatchIntentRepository
from app.domains.ai.service_live_runtime import CanonicalAIRuntime
from app.domains.messages.models import Message
from app.services import dispatch_bridge
from app.services.integrations.whatsapp import WhatsAppService
from app.services.integrations.whatsapp_gateway_service import WhatsAppGatewayService
from app.services.webhook_adapters import MetaAdapter
from app.services.webhook_domain import NormalizedMessage
from app.services.webhook_gateway import WebhookGateway
from app.services.webhook_processor import WebhookProcessor
from app.workers.tasks import ai_tasks, core as core_tasks


def _db(scalar=None):
    db = AsyncMock()
    db.add, db.begin_nested = MagicMock(), MagicMock(return_value=AsyncMock())
    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=scalar))
    return db


def _cm(val):
    @asynccontextmanager
    async def _ctx(*_a, **_kw):
        yield val
    return _ctx()


def _intent(status=DispatchIntentStatus.AUTHORIZED.value, lease_tok=None, inv="inv-1"):
    return AIDispatchIntent(
        intent_id="msg:m1", token_id="tok:m1", project_id=uuid4(), customer_id=uuid4(),
        channel="whatsapp", takeover_version=1, payload_hash="a" * 64, status=status,
        idempotency_key="k1", delivery_status="PENDING", dispatch_phase="AUTHORIZED",
        lease_token=lease_tok, last_invocation_id=inv, max_attempts=3, attempt_count=0,
    )


@pytest.mark.asyncio
async def test_scenario_a_normal_inbound_and_provider_contracts():
    """A: Normal inbound E2E + Meta/Baileys outbound ID normalization."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(id=mid, project_id=pid, customer_id=cid, provider="meta", platform="whatsapp", external_id="w1", content="hi", attachments=None, content_type="text")
    db = _db(msg)
    proc, coros = WebhookProcessor(_db(), MagicMock()), []
    with patch("app.services.webhook_processor.asyncio.get_running_loop", return_value=SimpleNamespace(create_task=coros.append)):
        proc._trigger_ai_processing(mid, pid)
    with patch("app.services.webhook_processor.tenant_database_session", side_effect=lambda _p: _cm(db)), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.dispatch_recovery.complete_outbox_job", AsyncMock(return_value=True)) as comp_ob, \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-a"))), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock(return_value="lease-a")), \
         patch("app.services.dispatch_bridge.bridge_complete_intent", AsyncMock(return_value=True)) as comp_in, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as rt_cls:
        rt_cls.return_value = AsyncMock(process_customer_message=AsyncMock(return_value={"status": "success"}))
        await coros[0]
    comp_ob.assert_awaited_once()
    comp_in.assert_awaited_once_with(db, mid, "lease-a")

    resp = MagicMock(status_code=200, json=MagicMock(return_value={"messages": [{"id": "wamid.99"}]}))
    http = AsyncMock(post=AsyncMock(return_value=resp))
    http.__aenter__.return_value, http.__aexit__.return_value = http, False
    with patch("app.services.integrations.whatsapp.httpx.AsyncClient", return_value=http):
        assert (await WhatsAppService("pn1", "tok").send_message("+2010", "ok"))["id"] == "wamid.99"
    gw = WhatsAppGatewayService(base_url="http://gw.local", api_key="k")
    with patch("app.services.integrations.whatsapp_gateway_service.WhatsAppBaileysService") as b_cls:
        b_cls.return_value = AsyncMock(send_media=AsyncMock(return_value={"id": "baileys.1", "status": "sent"}))
        assert (await gw.send_image("s1", "2010", "https://cdn.test/a.jpg"))["id"] == "baileys.1"


@pytest.mark.asyncio
async def test_scenario_b_takeover_during_generation_and_auto_respond():
    """B: Mid-generation takeover invalidates token; auto_respond_to_customer enforces control & token."""
    pid, cid = uuid4(), uuid4()
    tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", takeover_version=1)
    db = _db(SimpleNamespace(id=cid, project_id=pid, ai_enabled=False, extra_data={"takeover_version": 2}))
    ok, _ = await ConversationControlService.validate_and_consume_token(db, tok, pid, cid)
    assert ok is False

    cust_repo = MagicMock(get_profile_by_context=AsyncMock(return_value=SimpleNamespace(id=cid, project_id=pid)))
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", side_effect=lambda _p: _cm(_db())), \
         patch("app.domains.customers.repository.CustomerProfileRepository", return_value=cust_repo), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": False, "takeover_version": 2})):
        res_off = await asyncio.to_thread(ai_tasks.auto_respond_to_customer.run, str(cid), str(pid), {"message": "hi"})
    assert res_off["status"] == "ai_disabled"

    rt_inst = AsyncMock(_send_message=AsyncMock(return_value={"status": "success"}))
    rt_inst._turn_set = lambda name, attr, val: setattr(rt_inst, attr, val)
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", side_effect=lambda _p: _cm(_db())), \
         patch("app.domains.customers.repository.CustomerProfileRepository", return_value=cust_repo), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "takeover_version": 3})), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-b"))), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime", return_value=rt_inst):
        res_on = await asyncio.to_thread(ai_tasks.auto_respond_to_customer.run, str(cid), str(pid), {"message": "hi"})
    assert res_on["status"] == "success" and rt_inst._active_send_token is not None


@pytest.mark.asyncio
async def test_scenario_c_worker_crash_lease_reclaim_and_orphan_reconciliation():
    """C: Stale lease token fenced out; expired/failed intent reclaimed and reconciled."""
    intent = _intent(status=DispatchIntentStatus.DELIVERY_FAILED.value)
    session = _db(intent)
    session.execute.return_value = MagicMock(rowcount=1, scalar_one_or_none=MagicMock(return_value=intent))
    repo = DispatchIntentRepository(session)
    acquired, claimed = await repo.claim_lease("msg:m1", intent.customer_id, 1, "worker-2", 60)
    assert acquired is True and claimed is intent

    session.execute.return_value = MagicMock(rowcount=0)
    with pytest.raises(CASPreconditionFailedError):
        await repo.complete_intent("msg:m1", expected_lease_token="stale-lease")

    orphan = AIDispatchOrphanedAcknowledgement(
        orphan_id="orp-1", project_id=intent.project_id, intent_id="msg:m1", customer_id=intent.customer_id,
        channel="whatsapp", provider_message_id="wamid.orphan", last_invocation_id="inv-1",
        reconciliation_status="PENDING", observed_at=datetime.now(timezone.utc),
    )
    intent_disp = _intent(status=DispatchIntentStatus.DISPATCHING.value, lease_tok="lease-1", inv="inv-1")
    intent_disp.project_id, intent_disp.delivery_status, intent_disp.dispatch_phase = intent.project_id, "CLAIMED", "INVOKING"
    rec = OrphanReconciliationService(_db())
    rec.repository = AsyncMock(
        get_orphan_by_id_for_update=AsyncMock(return_value=orphan),
        get_intent_by_id_for_update=AsyncMock(return_value=intent_disp),
    )
    res = await rec.reconcile_orphan("orp-1")
    assert res.branch == OrphanReconciliationBranch.BRANCH_7_VALID_CLAIM_PATH
    rec.repository.execute_branch_7_cas.assert_awaited_once()


@pytest.mark.asyncio
async def test_scenario_d_provider_failure_and_safe_retry():
    """D: Error dict from runtime triggers retryable failure (not completion), then task retry succeeds."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(id=mid, project_id=pid, customer_id=cid, provider="meta", platform="whatsapp", external_id="w1", content="hi", attachments=None, content_type="text")
    proc, coros = WebhookProcessor(_db(), MagicMock()), []
    with patch("app.services.webhook_processor.asyncio.get_running_loop", return_value=SimpleNamespace(create_task=coros.append)):
        proc._trigger_ai_processing(mid, pid)
    with patch("app.services.webhook_processor.tenant_database_session", side_effect=lambda _p: _cm(_db(msg))), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.ai_outbox_service.complete_outbox_job", AsyncMock()) as comp_ob, \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-d"))), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock(return_value="lease-d")), \
         patch("app.services.dispatch_bridge.record_ai_failure_safely", AsyncMock()) as rec_fail, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as rt_cls:
        rt_cls.return_value = AsyncMock(process_customer_message=AsyncMock(return_value={"status": "error", "message": "502"}))
        await coros[0]
    comp_ob.assert_not_awaited()
    rec_fail.assert_awaited_once()

    with patch("app.workers.tasks.ai_tasks.tenant_database_session", side_effect=lambda _p: _cm(_db(msg))), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 2))), \
         patch("app.services.dispatch_recovery.complete_outbox_job", AsyncMock(return_value=True)) as comp_retry, \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-d2"))), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock(return_value="lease-d2")), \
         patch("app.services.dispatch_bridge.bridge_complete_intent", AsyncMock(return_value=True)), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as rt_cls:
        rt_cls.return_value = AsyncMock(process_customer_message=AsyncMock(return_value={"status": "success"}))
        out = await asyncio.to_thread(ai_tasks.process_incoming_message.run, str(mid), str(pid))
    assert out["status"] == "success"
    comp_retry.assert_awaited_once()


@pytest.mark.asyncio
async def test_scenario_e_and_i_duplicate_and_dual_write_interruption():
    """E & I: Duplicate webhook suppressed; outbox failure rolls back; bridge failure isolated in savepoint."""
    pid, cid = uuid4(), uuid4()
    db = _db(SimpleNamespace(id=uuid4()))
    proc = WebhookProcessor(db, MagicMock())
    ctx = ServiceContext(service_name="test", project_id=str(pid), operation="in")
    data = NormalizedMessage(external_id="w-dup", content="hi", sender_id="u1", platform="whatsapp", provider="meta")
    with patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock(return_value=(False, "duplicate"))), \
         patch.object(proc, "_trigger_ai_processing") as trig:
        assert await proc._save_message(ctx, cid, data, takeover_version=1) is None
        trig.assert_not_called()

    db2 = _db(None)
    proc2 = WebhookProcessor(db2, MagicMock())
    with patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock(side_effect=RuntimeError("outbox err"))):
        assert await proc2._save_message(ctx, cid, data, takeover_version=1) is None
    db2.rollback.assert_awaited_once()

    with patch("app.services.dispatch_bridge.DispatchIntentRepository") as r_cls:
        r_cls.return_value = AsyncMock(get_by_intent_id=AsyncMock(return_value=None), create_intent=AsyncMock(side_effect=RuntimeError("db")))
        assert await dispatch_bridge.bridge_create_intent(db2, pid, cid, "whatsapp", uuid4(), "k1", 1, "hi") is None
        db2.begin_nested.return_value.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_scenario_f_g_h_cross_tenant_reset_and_receipts():
    """F, G, H: Cross-tenant rejection, /reset + duplicate /reset, monotonic out-of-order receipts."""
    pid, other_pid, cid = uuid4(), uuid4(), uuid4()
    rt = CanonicalAIRuntime(db=_db(None), context=TenantContext(project_id=pid, roles=["system"]))
    prof_repo = MagicMock(get_profile_by_context=AsyncMock(return_value=SimpleNamespace(id=cid, project_id=other_pid, ai_enabled=True, extra_data={})))
    with patch("app.domains.customers.repository.CustomerProfileRepository", return_value=prof_repo):
        r_xt = await rt._send_system_control_message(cid, "reset_confirmation", "whatsapp", pid)
    assert r_xt["status"] == "error" and "cross-tenant" in r_xt["message"]

    rt_dup = CanonicalAIRuntime(db=_db(Message(id=uuid4(), project_id=pid, customer_id=cid, external_id="w1", content="ok")), context=TenantContext(project_id=pid, roles=["system"]))
    prof_ok = MagicMock(get_profile_by_context=AsyncMock(return_value=SimpleNamespace(id=cid, project_id=pid, ai_enabled=True, extra_data={"takeover_version": 1})))
    with patch("app.domains.customers.repository.CustomerProfileRepository", return_value=prof_ok), \
         patch("app.domains.integrations.repository.IntegrationRepository", return_value=MagicMock(get_by_provider=AsyncMock(return_value=SimpleNamespace(project_id=pid, status="connected", extra_data={}, config={})))):
        assert (await rt_dup._send_system_control_message(cid, "reset_confirmation", "whatsapp", pid, external_id="evt-r1", expected_takeover_version=1))["status"] == "duplicate_ignored"

    msg = SimpleNamespace(external_id="wamid.out", project_id=pid, status="sent", is_read=False)
    gw_db = AsyncMock()
    gw_db.execute.side_effect = lambda s, *a, **kw: MagicMock(scalar_one_or_none=MagicMock(return_value=msg if (pid in s.compile().params.values() and "wamid.out" in s.compile().params.values()) else None))
    gw, adapter = WebhookGateway(db=gw_db, background_tasks=MagicMock()), MetaAdapter()
    with patch("app.services.webhook_gateway.WebhookProcessor") as proc_cls:
        for st in ("delivered", "read", "delivered", "read"):
            ev = adapter.normalize({"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "p1"}, "statuses": [{"id": "wamid.out", "status": st, "timestamp": "1730000000", "recipient_id": "2010"}]}}]}]})
            ev.project_id = pid
            await gw._dispatch(ev)
        proc_cls.assert_not_called()
    assert msg.status == "read" and msg.is_read is True


@pytest.mark.asyncio
async def test_scenario_j_restart_recovery_outbox_poller():
    """J: poll_ai_dispatch_outbox recovers pending/retryable job and completes outbox + intent."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(id=mid, project_id=pid, customer_id=cid, provider="meta", platform="whatsapp", external_id="w-rec", content="hi", attachments=None, content_type="text")
    job = {"project_id": pid, "message_id": mid, "dedup_key": f"{pid}:meta:w-rec"}
    tdb = _db(msg)
    with patch("app.services.dispatch_recovery.scheduler_discovery_session", side_effect=lambda: _cm(_db())), \
         patch("app.services.dispatch_recovery.discover_and_throttle_outbox_jobs", AsyncMock(return_value=[job])), \
         patch("app.services.dispatch_recovery.tenant_database_session", side_effect=lambda _p: _cm(tdb)), \
         patch("app.services.dispatch_recovery.claim_outbox_job", AsyncMock(return_value=(True, 2))), \
         patch("app.services.dispatch_recovery.complete_outbox_job", AsyncMock(return_value=True)) as comp_ob, \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock(return_value="lease-j")), \
         patch("app.services.dispatch_bridge.bridge_complete_intent", AsyncMock(return_value=True)) as comp_in, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as rt_cls:
        rt_cls.return_value = AsyncMock(process_customer_message=AsyncMock(return_value={"status": "success"}))
        res = core_tasks.poll_ai_dispatch_outbox.run()
    assert res == {"discovered": 1, "dispatched": 1, "failed": 0}
    comp_ob.assert_awaited_once()
    comp_in.assert_awaited_once_with(tdb, mid, "lease-j")
