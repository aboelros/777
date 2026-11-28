"""Regression tests for AUTH-011G.2.9 Canonical Message Lifecycle Remediation."""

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


def _mock_db():
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock(rowcount=1, scalar_one_or_none=MagicMock(return_value=None)))
    return db


def test_dedup_key_unique_when_external_id_is_none_and_stable_on_replay():
    """external_id=None produces unique per-message dedup keys and is deterministic on replay."""
    from app.services.ai_outbox_service import build_ai_outbox_dedup_key

    pid, m1, m2 = uuid4(), uuid4(), uuid4()
    k1_none = build_ai_outbox_dedup_key(pid, "whatsapp", None, m1)
    k2_none = build_ai_outbox_dedup_key(pid, "whatsapp", None, m2)
    k1_literal = build_ai_outbox_dedup_key(pid, "whatsapp", "None", m1)

    assert k1_none != k2_none
    assert k1_none == f"{pid}:whatsapp:msg:{m1}"
    assert k1_none == k1_literal
    assert build_ai_outbox_dedup_key(pid, "whatsapp", "wamid.1", m1) == f"{pid}:whatsapp:wamid.1"


def test_process_incoming_message_rejects_outbound_and_draft_before_claim():
    """process_incoming_message rejects OUTBOUND and DRAFT messages before claim_outbox_job or AI."""
    from app.domains.messages.models import MessageDirection
    from app.workers.tasks.ai_tasks import process_incoming_message

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    for bad_msg in [
        SimpleNamespace(id=mid, project_id=pid, customer_id=cid, direction=MessageDirection.OUTBOUND, status="received", provider="whatsapp", external_id="e1"),
        SimpleNamespace(id=mid, project_id=pid, customer_id=cid, direction=MessageDirection.INBOUND, status="draft", provider="whatsapp", external_id="e2"),
        SimpleNamespace(id=mid, project_id=pid, customer_id=cid, direction=MessageDirection.INBOUND, status="sent", provider="whatsapp", external_id="e3"),
    ]:
        db = _mock_db()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=bad_msg)))
        with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(db)), \
             patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock()) as m_claim:
            assert process_incoming_message.run(str(mid), str(pid)) is None
        m_claim.assert_not_called()


def test_generate_ai_response_auto_send_false_preserves_draft_generation():
    """auto_send=False preserves draft generation without scheduling process_incoming_message."""
    from app.domains.messages.models import MessageDirection
    from app.workers.tasks.core import generate_ai_response

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    inbound = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, direction=MessageDirection.INBOUND,
        provider="whatsapp", platform="whatsapp", external_id="e1", content="hi",
        status="received", sender={"id": "c1"},
    )
    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=inbound)))
    added = []
    db.add = MagicMock(side_effect=added.append)

    with patch.object(generate_ai_response, "tenant_db", _tdb_cm(db)), \
         patch("app.domains.ai.providers.gemini.GeminiClient.generate_response", AsyncMock(return_value={"text": "draft reply"})), \
         patch("app.workers.tasks.ai_tasks.process_incoming_message.delay") as m_proc:
        res = generate_ai_response.run(str(pid), str(mid), auto_send=False)

    assert res["status"] == "generated" and res["auto_sent"] is False
    assert len(added) == 1 and added[0].status == "draft"
    m_proc.assert_not_called()


def test_broker_failure_after_commit_leaves_outbox_recoverable_by_poller():
    """Broker failure after db.commit() leaves durable Outbox/Intent intact for poller recovery."""
    from app.domains.messages.models import MessageDirection
    from app.workers.tasks.core import generate_ai_response

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    inbound = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, direction=MessageDirection.INBOUND,
        provider="whatsapp", platform="whatsapp", external_id=None, content="hi",
        status="received", sender={"id": "c1"},
    )
    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=inbound)))

    with patch.object(generate_ai_response, "tenant_db", _tdb_cm(db)), \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock()) as m_rec, \
         patch("app.services.dispatch_bridge.bridge_create_intent", AsyncMock()) as m_bri, \
         patch("app.workers.tasks.ai_tasks.process_incoming_message.delay", side_effect=ConnectionError("redis_down")):
        with pytest.raises(ConnectionError, match="redis_down"):
            generate_ai_response.run(str(pid), str(mid), auto_send=True)

    m_rec.assert_awaited_once_with(db, pid, mid, f"{pid}:whatsapp:msg:{mid}")
    m_bri.assert_awaited_once()
    db.commit.assert_awaited_once()
    db.rollback.assert_not_called()


def test_auto_respond_uses_dispatching_status_never_queued():
    """auto_respond_to_customer sets anchor Message status='dispatching' (never 'queued')."""
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.workers.tasks.ai_tasks import auto_respond_to_customer

    pid, cid = uuid4(), uuid4()
    cust = SimpleNamespace(id=cid, ai_enabled=True, extra_data={"takeover_version": 1})
    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(rowcount=1, scalar_one_or_none=MagicMock(return_value=cust)))
    added = []
    db.add = MagicMock(side_effect=added.append)

    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(db)), \
         patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=cust)), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "takeover_version": 1})), \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock()), \
         patch("app.services.dispatch_bridge.bridge_create_intent", AsyncMock()), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-tok"))), \
         patch("app.services.dispatch_recovery.finalize_runtime_dispatch", AsyncMock()), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb_cm(db)), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.validate_and_consume_token", AsyncMock(return_value=(True, "ok"))), \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=True)), \
         patch.object(AIOrchestrator, "_send_message", AsyncMock(return_value={"status": "success"})):
        res = auto_respond_to_customer(str(cid), str(pid), {"message": "hi", "channel": "whatsapp"})

    assert res == {"status": "success"}
    assert len(added) == 1 and added[0].status == "dispatching"
