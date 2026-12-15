"""Regression tests for AUTH-011G.2.6 Direct Dispatch Bypass & Reconciliation Remediation."""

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
    db.execute = AsyncMock(return_value=MagicMock(rowcount=1, scalar_one_or_none=MagicMock(return_value=None)))
    return db


def test_every_celery_beat_task_is_registered():
    """Every configured Celery Beat task must exist in the registered Celery task registry."""
    from app.workers.celery_app import celery_app
    import app.workers.tasks.core  # noqa: F401
    import app.workers.tasks.ai_tasks  # noqa: F401

    for schedule_name, entry in celery_app.conf.beat_schedule.items():
        task_name = entry["task"]
        assert task_name in celery_app.tasks, f"Beat '{schedule_name}' targets unregistered task '{task_name}'"


def test_cleanup_old_logs_invokes_sweep_and_surfaces_partial_failure():
    """cleanup_old_logs invokes sweep_stale_dispatch_intents and reports partial_failure when sweeps fail."""
    from app.workers.tasks.core import cleanup_old_logs

    db = _mock_db()
    with patch.object(cleanup_old_logs, "_db", db), \
         patch("app.services.discord_deduplication.prune_expired_discord_interactions", AsyncMock(return_value=0)), \
         patch("app.services.ai_outbox_service.recover_expired_outbox_leases", AsyncMock(return_value=0)), \
         patch("app.services.dispatch_bridge.sweep_stale_dispatch_intents", AsyncMock(return_value={"projects_scanned": 2, "projects_failed": 1, "intents_scanned": 1, "intents_reconciled": 0})) as m_sweep, \
         patch("app.services.ai_outbox_service.prune_outbox_records", AsyncMock(return_value=0)):
        res = cleanup_old_logs.run()

    m_sweep.assert_awaited_once_with(batch_limit=50)
    assert res["status"] == "partial_failure"
    assert res["dispatch_intents_swept"]["projects_failed"] == 1


@pytest.mark.asyncio
async def test_canonical_runtime_rejects_missing_lease_even_without_bind():
    """Automated AI outbound via CanonicalAIRuntime cannot bypass dispatch lease fencing."""
    from app.core.context import TenantContext
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime

    pid, cid = uuid4(), uuid4()
    rt = CanonicalAIRuntime(_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))

    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb_cm(_mock_db())), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.validate_and_consume_token", AsyncMock()) as m_val, \
         patch.object(AIOrchestrator, "_send_message", AsyncMock()) as m_super:
        res = await rt._send_message(cid, "bypass attempt", "whatsapp")

    assert res["status"] == "aborted"
    assert res["reason"] == "missing_dispatch_lease"
    m_val.assert_not_called()
    m_super.assert_not_called()


def test_auto_respond_rejects_missing_or_unauthorized_lease_and_never_retries():
    """auto_respond_to_customer fails closed when claim_outbox_job, authorize_ai_dispatch, or mark_invoking fails."""
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.workers.tasks.ai_tasks import auto_respond_to_customer

    pid, cid = uuid4(), uuid4()
    cust = SimpleNamespace(id=cid, ai_enabled=True, extra_data={"takeover_version": 2})

    # 1. authorize_ai_dispatch denied -> transport never called
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(_mock_db())), \
         patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=cust)), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "takeover_version": 2})), \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock()), \
         patch("app.services.dispatch_bridge.bridge_create_intent", AsyncMock()), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(False, None))), \
         patch.object(AIOrchestrator, "_send_message", AsyncMock()) as m_super:
        assert auto_respond_to_customer(str(cid), str(pid), {"message": "hi"}) is None
    m_super.assert_not_called()

    # 2. mark_invoking fails -> transport never called & no retry
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(_mock_db())), \
         patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=cust)), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "takeover_version": 2})), \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock()), \
         patch("app.services.dispatch_bridge.bridge_create_intent", AsyncMock()), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-tok"))), \
         patch("app.services.dispatch_recovery.finalize_runtime_dispatch", AsyncMock()) as m_fin, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb_cm(_mock_db())), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.validate_and_consume_token", AsyncMock(return_value=(True, "ok"))), \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=False)), \
         patch.object(AIOrchestrator, "_send_message", AsyncMock()) as m_super2:
        res = auto_respond_to_customer(str(cid), str(pid), {"message": "hi"})
    assert res["status"] == "aborted" and res["reason"] == "invoking_fence_failed"
    m_super2.assert_not_called()
    m_fin.assert_awaited_once()
    assert getattr(auto_respond_to_customer, "max_retries", None) in (None, 0)


def test_send_message_task_rejects_ai_bypass_and_allows_authorized_human():
    """send_message_task blocks automated AI/unprovenanced sends and permits explicit human outbound."""
    from app.domains.messages.models import MessageDirection
    from app.workers.tasks.core import send_message_task

    pid, mid = uuid4(), uuid4()

    # 1. AI sender rejected before integration lookup or provider send
    db_ai = _mock_db()
    db_ai.execute = AsyncMock(side_effect=[
        MagicMock(fetchone=MagicMock(return_value=None)),  # atomic UPDATE returns 0 rows
        MagicMock(fetchone=MagicMock(return_value=("queued", "outbound", {"type": "ai_assistant"}, {}))),  # diagnostic SELECT
        MagicMock(),  # terminalize UPDATE to failed
    ])
    with patch.object(send_message_task, "tenant_db", _tdb_cm(db_ai)), \
         patch("app.services.integrations.whatsapp_transport.send_queued_whatsapp", AsyncMock()) as m_wa:
        res_ai = send_message_task.run(str(pid), str(mid))
    assert res_ai == {"status": "rejected", "reason": "durable_dispatch_authorization_required"}
    m_wa.assert_not_called()

    # 2. Explicit human sender with user_id succeeds even without AI lease
    integ = SimpleNamespace(config={}, extra_data={})
    db_h = _mock_db()
    claimed_row = (mid, pid, "whatsapp", "whatsapp", "human reply", {"phone": "+201234567890"}, {"fencing_token": 1}, 1)
    db_h.execute = AsyncMock(side_effect=[
        MagicMock(fetchone=MagicMock(return_value=claimed_row)),  # atomic claim UPDATE RETURNING
        MagicMock(scalar_one_or_none=MagicMock(return_value=integ)),  # Integration lookup
        MagicMock(fetchone=MagicMock(return_value=(mid,))),  # fenced_complete_message_dispatch
    ])
    with patch.object(send_message_task, "tenant_db", _tdb_cm(db_h)), \
         patch("app.services.integration_policy_service.resolve_effective_policy", AsyncMock(return_value={"blocked_by": None, "effective_enabled": True})), \
         patch("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True)), \
         patch("app.services.subscription_service.SubscriptionService.dispatch_quota", AsyncMock()), \
         patch("app.services.integrations.whatsapp_transport.send_queued_whatsapp", AsyncMock(return_value="wamid-human-77")) as m_wa2:
        res_h = send_message_task.run(str(pid), str(mid))
    assert res_h == {"status": "sent", "message_id": str(mid)}
    m_wa2.assert_awaited_once()
