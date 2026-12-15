"""AUTH-017.2.8 Unified Outbound Dispatch Protocol & Synchronous Bypass Remediation Tests.

Covers canonical dispatch authorization across MessageService, CanonicalAIRuntime,
AIOrchestrator, smart_tracker, Celery workers, DB-clock HMAC leases, generation-scoped
manual_review retries, configurable MAX_RECOVERY_ATTEMPTS, and Gateway continuity.
"""

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import re
import time

import pytest
from fastapi import HTTPException

from app.core.config import Settings, settings
from app.domains.ai.orchestrator import AIOrchestrator
from app.domains.ai.service_live_runtime import CanonicalAIRuntime
from app.domains.integrations.models import IntegrationProvider
from app.domains.messages.schemas import MessageSend
from app.domains.messages.service import MessageService
from app.services.message_dispatch_protocol import (
    atomic_claim_message_dispatch,
    authorize_manual_review_retry,
    build_dispatch_id,
)
from app.services.whatsapp_gateway_client import (
    GatewayDispatchStatus,
    WhatsAppGatewayClient,
    build_dispatch_auth_token,
)
from app.workers.tasks.core import process_message_queue, send_message_task


REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_uow(msg_id=None):
    db = MagicMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()
    db.refresh = AsyncMock(side_effect=lambda obj: setattr(obj, "id", msg_id or uuid4()))
    uow = MagicMock(
        session=db,
        commit=AsyncMock(),
        rollback=AsyncMock(),
        __aenter__=AsyncMock(),
        __aexit__=AsyncMock(return_value=False),
    )
    uow.__aenter__.return_value = uow
    return uow, db


# ------------------------------------------------------------------------------
# 1-4: MessageService.send_message Canonical Synchronous Dispatch (Approach B)
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_01_message_service_sync_uses_canonical_claim_and_dispatch_id():
    from app.core.context import TenantContext

    pid, uid, cid, msg_id = uuid4(), uuid4(), uuid4(), uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    uow, db = _make_uow(msg_id)
    payload = MessageSend(recipient={"profile_id": str(cid)}, content="hello", provider=IntegrationProvider.WHATSAPP)
    expected_dispatch_id = build_dispatch_id(pid, msg_id)

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.MessageRepository.add"), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": msg_id, "fencing_token": 1, "dispatch_id": expected_dispatch_id, "lease_expires_at_ms": 1700000060000}, None))) as m_claim, \
         patch("app.services.message_dispatch_protocol.fenced_complete_message_dispatch", AsyncMock(return_value=True)) as m_complete, \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime._send_message", AsyncMock(return_value={"status": "success", "id": "wamid-1"})) as m_send:
        msg = await MessageService(uow).send_message(ctx, payload)

    m_claim.assert_awaited_once()
    m_send.assert_awaited_once()
    kwargs = m_send.call_args.kwargs
    assert kwargs["existing_message_id"] == msg_id
    assert kwargs["dispatch_id"] == expected_dispatch_id
    assert kwargs["fencing_token"] == 1
    assert kwargs["dispatch_auth"]
    m_complete.assert_awaited_once_with(
        db=db,
        project_id=pid,
        message_id=msg_id,
        fencing_token=1,
        external_id="wamid-1",
    )
    assert msg.status == "sent"
    assert msg.external_id == "wamid-1"


@pytest.mark.asyncio
async def test_02_message_service_sync_rejects_concurrent_claim_conflict_with_409():
    from app.core.context import TenantContext

    pid, uid, cid, msg_id = uuid4(), uuid4(), uuid4(), uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    uow, _ = _make_uow(msg_id)
    payload = MessageSend(recipient={"profile_id": str(cid)}, content="hello", provider=IntegrationProvider.WHATSAPP)

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.MessageRepository.add"), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(False, None, "already_claimed"))), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime._send_message", AsyncMock()) as m_send:
        msg = await MessageService(uow).send_message(ctx, payload)

    assert msg.status == "queued"
    m_send.assert_not_called()


@pytest.mark.asyncio
async def test_03_message_service_sync_marks_uncertain_on_ambiguous_transport():
    from app.core.context import TenantContext

    pid, uid, cid, msg_id = uuid4(), uuid4(), uuid4(), uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    uow, db = _make_uow(msg_id)
    payload = MessageSend(recipient={"profile_id": str(cid)}, content="hello", provider=IntegrationProvider.WHATSAPP)

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.MessageRepository.add"), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": msg_id, "fencing_token": 1, "dispatch_id": f"disp:{pid}:{msg_id}", "lease_expires_at_ms": 1700000060000}, None))), \
         patch("app.services.message_dispatch_protocol.fenced_fail_message_dispatch", AsyncMock(return_value=True)) as m_fail, \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime._send_message", AsyncMock(return_value={"status": "uncertain", "reason": "gateway_timeout"})):
        msg = await MessageService(uow).send_message(ctx, payload)

    m_fail.assert_awaited_once()
    assert m_fail.call_args.kwargs.get("is_uncertain") is True
    assert msg.status == "uncertain"


@pytest.mark.asyncio
async def test_04_message_service_sync_stale_completion_fenced_out():
    from app.core.context import TenantContext

    pid, uid, cid, msg_id = uuid4(), uuid4(), uuid4(), uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    uow, db = _make_uow(msg_id)
    payload = MessageSend(recipient={"profile_id": str(cid)}, content="hello", provider=IntegrationProvider.WHATSAPP)

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.MessageRepository.add"), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": msg_id, "fencing_token": 1, "dispatch_id": f"disp:{pid}:{msg_id}", "lease_expires_at_ms": 1700000060000}, None))), \
         patch("app.services.message_dispatch_protocol.fenced_complete_message_dispatch", AsyncMock(return_value=False)), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime._send_message", AsyncMock(return_value={"status": "success", "id": "wamid-late"})):
        msg = await MessageService(uow).send_message(ctx, payload)

    # Fenced completion failed -> status was NOT overwritten to "sent"
    assert db.refresh.await_count >= 1
    assert msg.status == "sending"


# ------------------------------------------------------------------------------
# 5-8: CanonicalAIRuntime, AIOrchestrator, smart_tracker Enforcement
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_05_canonical_runtime_forwards_dispatch_auth_and_fencing_token():
    from app.core.context import TenantContext

    pid, cid = uuid4(), uuid4()
    rt = CanonicalAIRuntime(MagicMock(), context=TenantContext(project_id=pid, roles=["system"]))

    with patch.object(AIOrchestrator, "_send_message", AsyncMock(return_value={"status": "success", "id": "ok"})) as m_super:
        res = await rt._send_message(
            customer_id=cid,
            message="hi",
            channel="whatsapp",
            project_id=pid,
            existing_message_id=uuid4(),
            dispatch_id="disp:p:m",
            dispatch_auth="hdr.sig",
            fencing_token=3,
        )

    assert res == {"status": "success", "id": "ok"}
    assert m_super.call_args.kwargs["dispatch_id"] == "disp:p:m"
    assert m_super.call_args.kwargs["dispatch_auth"] == "hdr.sig"
    assert m_super.call_args.kwargs["fencing_token"] == 3


@pytest.mark.asyncio
async def test_06_orchestrator_fails_closed_when_existing_message_id_lacks_dispatch_auth():
    from app.core.context import TenantContext

    pid, cid = uuid4(), uuid4()
    db = MagicMock()
    db.commit = AsyncMock()
    orch = AIOrchestrator(db, context=TenantContext(project_id=pid, roles=["system"]))
    fake_client = MagicMock()
    fake_client.send_message = AsyncMock()
    orch.integration_clients["whatsapp"] = fake_client

    res = await orch._send_message(
        customer_id=cid,
        message="hi",
        channel="whatsapp",
        project_id=pid,
        existing_message_id=uuid4(),
        dispatch_id=None,
        fencing_token=None,
    )

    assert res["status"] == "error"
    assert res["message"] == "canonical_dispatch_authorization_required"
    fake_client.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_07_orchestrator_forwards_dispatch_headers_and_does_not_commit_orm(monkeypatch):
    from app.services.integrations import whatsapp_transport
    pin = AsyncMock(return_value=True)
    monkeypatch.setattr(whatsapp_transport, "pin_transport", pin)
    from app.core.context import TenantContext

    pid, cid = uuid4(), uuid4()
    db = MagicMock()
    db.commit = AsyncMock()
    orch = AIOrchestrator(db, context=TenantContext(project_id=pid, roles=["system"]))
    fake_client = MagicMock()
    fake_client.send_message = AsyncMock(return_value={"status": "success", "id": "wamid-77"})
    orch.integration_clients["whatsapp"] = fake_client

    msg_id = uuid4()
    cust = SimpleNamespace(id=cid, project_id=pid, customer_id="+201000000000", platform_accounts={"whatsapp": "+201000000000"})
    with patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=cust)):
        res = await orch._send_message(
            customer_id=cid,
            message="hi",
            channel="whatsapp",
            project_id=pid,
            existing_message_id=msg_id,
            dispatch_id="disp:p:m",
            dispatch_auth="b64.sig",
            fencing_token=2,
        )

    assert res["status"] == "success"
    assert res["id"] == "wamid-77"
    pin.assert_awaited_once()
    fake_client.send_message.assert_awaited_once()
    kw = fake_client.send_message.call_args.kwargs
    assert kw["dispatch_id"] == "disp:p:m"
    assert kw["dispatch_auth"] == "b64.sig"
    assert kw["fencing_token"] == 2
    # Must NOT perform unfenced ORM commit when existing_message_id is managed by canonical protocol
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_08_smart_tracker_binds_canonical_dispatch_and_clears_context():
    from uuid import NAMESPACE_DNS, uuid5
    from app.services.smart_tracker import SmartTrackerService

    pid, cid, oid = uuid4(), uuid4(), uuid4()
    db = MagicMock()
    tdb = MagicMock()
    tdb.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))
    tdb.add = MagicMock()
    tdb.commit = AsyncMock()
    project = SimpleNamespace(id=pid, owner_id=uuid4(), name="Store", extra_data={})
    order = SimpleNamespace(
        id=oid,
        project_id=pid,
        customer_id=cid,
        customer={"name": "Ali"},
        order_number="ORD-99",
        customer_name="Ali",
        provider="whatsapp",
        status="confirmed",
        total_amount=150,
        currency="EGP",
        items=[],
        extra_data={},
    )
    rule = {"trigger_status": "confirmed", "message_template": "Hi {customer_name}", "delay_hours": 1}
    expected_msg_id = uuid5(NAMESPACE_DNS, f"smart:{pid}:{oid}:confirmed_1")
    expected_disp_id = build_dispatch_id(pid, expected_msg_id)
    runtime = MagicMock()
    runtime.gemini.generate_response = AsyncMock(return_value={"text": "Hello Ali!"})
    runtime._send_message = AsyncMock(side_effect=RuntimeError("boom"))
    runtime.clear_turn_context = MagicMock()

    orig_key = settings.WA_GATEWAY_API_KEY
    settings.WA_GATEWAY_API_KEY = "test-smart-tracker-secret-1234567890"
    try:
        with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 2})), \
             patch("app.services.subscription_service.SubscriptionService.meter", return_value=SimpleNamespace(generate=AsyncMock(return_value=(runtime.gemini, {"text": "Hello Ali!"})))), \
             patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": expected_msg_id, "fencing_token": 1, "dispatch_id": expected_disp_id, "lease_expires_at_ms": 1700000060000}, None))) as m_claim, \
             patch("app.services.message_dispatch_protocol.fenced_fail_message_dispatch", AsyncMock(return_value=True)) as m_fail:
            tracker = SmartTrackerService(db)
            await tracker._process_order_followup(project, order, rule, runtime, tdb)
    finally:
        settings.WA_GATEWAY_API_KEY = orig_key

    m_claim.assert_awaited_once()
    m_fail.assert_awaited_once()
    assert runtime._send_message.call_args.kwargs["existing_message_id"] == expected_msg_id
    assert runtime._send_message.call_args.kwargs["dispatch_id"] == expected_disp_id
    assert runtime._send_message.call_args.kwargs["fencing_token"] == 1
    assert runtime._send_message.call_args.kwargs["dispatch_auth"]
    runtime.clear_turn_context.assert_called_once()


# ------------------------------------------------------------------------------
# 9-13: Generation-Scoped Retry IDs & DB-Clock Lease Expiry
# ------------------------------------------------------------------------------


def test_09_build_dispatch_id_generation_0_vs_retry_generation():
    pid, mid = uuid4(), uuid4()
    base = build_dispatch_id(pid, mid)
    assert base == f"disp:{pid}:{mid}"
    assert build_dispatch_id(pid, mid, retry_generation=0) == base
    assert build_dispatch_id(pid, mid, retry_generation=1) == f"{base}:r1"
    assert build_dispatch_id(pid, mid, retry_generation=2) == f"{base}:r2"


@pytest.mark.asyncio
async def test_10_atomic_claim_message_dispatch_returns_db_lease_expires_at_ms():
    pid, mid = uuid4(), uuid4()
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(fetchone=MagicMock(return_value=(
        mid, pid, "whatsapp", "whatsapp", "hi", {}, {}, 1, f"disp:{pid}:{mid}:r1", 1700000099000
    ))))
    db.commit = AsyncMock()

    with patch("app.services.subscription_service.SubscriptionService.dispatch_quota", AsyncMock()) as quota:
        ok, claimed, reason = await atomic_claim_message_dispatch(db, pid, mid, "worker-1")
        quota.assert_awaited_once_with(pid, mid)
    assert ok is True
    assert reason is None
    assert claimed["fencing_token"] == 1
    assert claimed["dispatch_id"] == f"disp:{pid}:{mid}:r1"
    assert claimed["lease_expires_at_ms"] == 1700000099000
    db.commit.assert_awaited_once()


def test_11_hmac_dispatch_auth_uses_db_lease_expires_at_ms_under_app_clock_skew():
    import base64
    import json

    orig_secret = settings.WA_GATEWAY_API_KEY
    settings.WA_GATEWAY_API_KEY = "test-secret-for-clock-skew-check-123456"
    try:
        db_lease_ms = int(time.time() * 1000) + 60_000
        # Even if app wall clock were skewed, passing lease_expires_at_ms forces exact DB timestamp
        with patch("app.services.whatsapp_gateway_client.time.time", return_value=1000.0):
            token = build_dispatch_auth_token(
                project_id="p1",
                message_id="m1",
                dispatch_id="disp:p1:m1",
                fencing_token=1,
                lease_expires_at_ms=db_lease_ms,
            )
        b64_payload = token.split(".")[0]
        padded = b64_payload + "=" * (-len(b64_payload) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        assert payload["lease_expires_at"] == db_lease_ms
    finally:
        settings.WA_GATEWAY_API_KEY = orig_secret


@pytest.mark.asyncio
async def test_12_authorize_manual_review_retry_increments_generation_and_preserves_prior_ids():
    pid, mid = uuid4(), uuid4()
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(fetchone=MagicMock(return_value=(2, 1))))
    db.commit = AsyncMock()

    res = await authorize_manual_review_retry(db, pid, mid, operator_user_id="op-1", reason="confirmed_not_sent")
    assert res == {
        "fencing_token": 2,
        "retry_generation": 1,
        "next_dispatch_id": build_dispatch_id(pid, mid, retry_generation=1),
    }
    sql_str = str(db.execute.call_args.args[0])
    assert "prior_dispatch_ids" in sql_str
    assert "retry_generation" in sql_str


def test_13_process_message_queue_queries_stored_retry_generation_dispatch_id():
    pid, mid = uuid4(), uuid4()
    retry_disp_id = build_dispatch_id(pid, mid, retry_generation=1)

    mock_sdb = MagicMock()
    mock_sdb.execute = AsyncMock(side_effect=[
        MagicMock(all=MagicMock(return_value=[])),  # queued_rows
        MagicMock(fetchall=MagicMock(return_value=[(mid, pid, "whatsapp", "whatsapp", "uncertain", retry_disp_id)])),
    ])
    mock_tdb = MagicMock()
    from app.services.integrations.whatsapp_transport import transport_identity
    integration = SimpleNamespace(id=uuid4(), config={}, extra_data={"session_id":"sess-1"})
    mock_tdb.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: integration))
    evidence = {"dispatch_id": retry_disp_id,
                "identity": transport_identity(integration)}

    @asynccontextmanager
    async def _disc_cm():
        yield mock_sdb

    @asynccontextmanager
    async def _tdb_cm(_pid):
        yield mock_tdb

    gw_lookup = AsyncMock(return_value=SimpleNamespace(status=GatewayDispatchStatus.FOUND_SENT, provider_message_id="wamid-r1"))

    with patch.object(process_message_queue, "discovery_db", _disc_cm), \
         patch.object(process_message_queue, "tenant_db", _tdb_cm), \
         patch("app.services.message_dispatch_protocol.atomic_claim_recovery_lease", AsyncMock(return_value=("uncertain", 2, 1, evidence))), \
         patch("app.services.message_dispatch_protocol.fenced_complete_message_dispatch", AsyncMock(return_value=True)), \
         patch("app.services.whatsapp_gateway_client.WhatsAppGatewayClient.get_dispatch_status", gw_lookup):
        res = process_message_queue.run()

    assert res["reconciled"] == 1
    gw_lookup.assert_awaited_once_with("sess-1", retry_disp_id)


# ------------------------------------------------------------------------------
# 14-15: Configurable MAX_RECOVERY_ATTEMPTS Validation
# ------------------------------------------------------------------------------


def test_14_settings_max_recovery_attempts_valid_bounds():
    assert Settings(MAX_RECOVERY_ATTEMPTS=1).MAX_RECOVERY_ATTEMPTS == 1
    assert Settings(MAX_RECOVERY_ATTEMPTS=100).MAX_RECOVERY_ATTEMPTS == 100
    for bad in (0, -3, 101, "invalid"):
        with pytest.raises(ValueError):
            Settings(MAX_RECOVERY_ATTEMPTS=bad)


def test_15_process_message_queue_uses_configured_max_recovery_attempts():
    pid, mid = uuid4(), uuid4()
    mock_sdb = MagicMock()
    mock_sdb.execute = AsyncMock(side_effect=[
        MagicMock(all=MagicMock(return_value=[])),
        MagicMock(fetchall=MagicMock(return_value=[(mid, pid, "whatsapp", "whatsapp_baileys", "uncertain", f"disp:{pid}:{mid}")])),
    ])
    mock_tdb = MagicMock()
    from app.services.integrations.whatsapp_transport import transport_identity
    integration = SimpleNamespace(id=uuid4(), config={}, extra_data={"session_id":"sess-1"})
    mock_tdb.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: integration))
    evidence = {"dispatch_id": build_dispatch_id(pid, mid),
                "identity": transport_identity(integration)}

    @asynccontextmanager
    async def _disc_cm():
        yield mock_sdb

    @asynccontextmanager
    async def _tdb_cm(_pid):
        yield mock_tdb

    orig = settings.MAX_RECOVERY_ATTEMPTS
    settings.MAX_RECOVERY_ATTEMPTS = 2
    try:
        with patch.object(process_message_queue, "discovery_db", _disc_cm), \
             patch.object(process_message_queue, "tenant_db", _tdb_cm), \
             patch("app.services.message_dispatch_protocol.atomic_claim_recovery_lease", AsyncMock(return_value=("uncertain", 2, 2, evidence))), \
             patch("app.services.message_dispatch_protocol.fenced_escalate_to_manual_review", AsyncMock(return_value=True)) as m_esc, \
             patch("app.services.whatsapp_gateway_client.WhatsAppGatewayClient.get_dispatch_status", AsyncMock(return_value=SimpleNamespace(status=GatewayDispatchStatus.FOUND_UNCERTAIN, provider_message_id=None))):
            res = process_message_queue.run()
        assert res["escalated"] == 1
        m_esc.assert_awaited_once()
    finally:
        settings.MAX_RECOVERY_ATTEMPTS = orig


# ------------------------------------------------------------------------------
# 16-22: Gateway Prod Auth, Continuity, Non-WhatsApp Escalation, Caller Audit
# ------------------------------------------------------------------------------


def test_16_gateway_server_enforces_dispatch_auth_in_production_without_flag():
    server_js = (REPO_ROOT / "whatsapp-gateway" / "src" / "server.js").read_text(encoding="utf-8")
    assert "process.env.NODE_ENV === 'production'" in server_js
    assert "requireDispatchAuth" in server_js


def test_17_docker_compose_prod_sets_node_env_and_require_dispatch_auth():
    compose = (REPO_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "NODE_ENV=production" in compose
    assert "REQUIRE_DISPATCH_AUTH=true" in compose


def test_18_gateway_server_404_uses_journal_continuity_verified():
    server_js = (REPO_ROOT / "whatsapp-gateway" / "src" / "server.js").read_text(encoding="utf-8")
    assert "authoritative: Boolean(dedupStore.journalContinuityVerified)" in server_js


@pytest.mark.asyncio
async def test_19_gateway_client_rejects_non_authoritative_404_from_fresh_journal():
    resp = MagicMock(status_code=404)
    resp.json.return_value = {"status": "not_found", "authoritative": False, "dispatch_id": "d1"}
    gw = WhatsAppGatewayClient(base_url="http://gateway:3000", api_key="test-key")
    gw._client = MagicMock(get=AsyncMock(return_value=resp))
    gw.aclose = AsyncMock()

    res = await gw.get_dispatch_status("sess-1", "d1")
    assert res.status == GatewayDispatchStatus.INVALID_RESPONSE
    assert res.error_code == "non_authoritative_404"


def test_20_non_whatsapp_expired_lease_escalates_via_canonical_protocol():
    pid, mid = uuid4(), uuid4()
    mock_sdb = MagicMock()
    mock_sdb.execute = AsyncMock(side_effect=[
        MagicMock(all=MagicMock(return_value=[])),
        MagicMock(fetchall=MagicMock(return_value=[(mid, pid, "telegram", "telegram", "sending", f"disp:{pid}:{mid}")])),
    ])

    @asynccontextmanager
    async def _disc_cm():
        yield mock_sdb

    @asynccontextmanager
    async def _tdb_cm(_pid):
        yield MagicMock()

    with patch.object(process_message_queue, "discovery_db", _disc_cm), \
         patch.object(process_message_queue, "tenant_db", _tdb_cm), \
         patch("app.services.message_dispatch_protocol.atomic_claim_recovery_lease", AsyncMock(return_value=("uncertain", 2, 1, {}))), \
         patch("app.services.message_dispatch_protocol.fenced_escalate_to_manual_review", AsyncMock(return_value=True)) as m_esc:
        res = process_message_queue.run()

    assert res["escalated"] == 1
    m_esc.assert_awaited_once()


@pytest.mark.asyncio
async def test_21_sync_vs_celery_race_only_one_claims():
    pid, mid = uuid4(), uuid4()
    claimed_once = {"done": False}

    async def _race_exec(stmt, params=None):
        sql = str(stmt)
        if "RETURNING id" in sql:
            if not claimed_once["done"]:
                claimed_once["done"] = True
                return MagicMock(fetchone=MagicMock(return_value=(
                    mid, pid, "whatsapp", "whatsapp", "hi", {}, {}, 1, f"disp:{pid}:{mid}", 1700000060000
                )))
            return MagicMock(fetchone=MagicMock(return_value=None))
        return MagicMock(fetchone=MagicMock(return_value=("sending", "outbound", {"type": "human", "user_id": "u1"}, {})))

    db1 = MagicMock(execute=_race_exec, commit=AsyncMock())
    db2 = MagicMock(execute=_race_exec, commit=AsyncMock())

    with patch(
        "app.services.integration_policy_service.resolve_effective_policy",
        AsyncMock(return_value={"blocked_by": None, "effective_enabled": True}),
    ), patch(
        "app.services.subscription_service.SubscriptionService.dispatch_quota",
        AsyncMock(),
    ):
        ok1, c1, _ = await atomic_claim_message_dispatch(db1, pid, mid, "sync-api")
        ok2, c2, reason2 = await atomic_claim_message_dispatch(db2, pid, mid, "celery-worker")
    assert ok1 is True and c1["fencing_token"] == 1
    assert ok2 is False and c2 is None and reason2 == "concurrent_lease_active"


def test_22_no_unfenced_outbound_send_message_callers_remain():
    app_dir = REPO_ROOT / "backend" / "app"
    callers = []
    for py_file in app_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        if re.search(r"\._send_message\(", text):
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            callers.append(rel)

    assert sorted(callers) == sorted([
        "backend/app/domains/ai/orchestrator.py",
        "backend/app/domains/ai/service_live_runtime.py",
        "backend/app/domains/messages/service.py",
        "backend/app/services/smart_tracker.py",
        "backend/app/workers/tasks/ai_tasks.py",
    ])
