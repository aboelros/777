"""Regression tests for AUTH-011G.2.7 Legacy Queue Compatibility & Dispatch Consistency."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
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


def test_generate_ai_response_auto_send_single_outbox_path_and_no_legacy_queue():
    """generate_ai_response(auto_send=True) never creates an unused draft or calls send_message_task."""
    from app.domains.messages.models import MessageDirection
    from app.workers.tasks.core import generate_ai_response, send_message_task

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    inbound = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, direction=MessageDirection.INBOUND,
        provider="whatsapp", platform="whatsapp", external_id="ext-123",
        content="hello", status="received", sender={"id": "c1"},
    )
    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=inbound)))
    added = []
    db.add = MagicMock(side_effect=added.append)

    with patch.object(generate_ai_response, "tenant_db", _tdb_cm(db)), \
         patch("app.domains.ai.providers.gemini.GeminiClient.generate_response", AsyncMock()) as m_gem, \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock()) as m_rec, \
         patch("app.services.dispatch_bridge.bridge_create_intent", AsyncMock()) as m_bri, \
         patch("app.workers.tasks.ai_tasks.process_incoming_message.delay") as m_proc, \
         patch.object(send_message_task, "delay") as m_legacy:
        res = generate_ai_response.run(str(pid), str(mid), auto_send=True)

    assert res == {"status": "queued", "message_id": str(mid), "auto_sent": True}
    assert added == []
    m_gem.assert_not_called()
    m_rec.assert_awaited_once_with(db, pid, mid, f"{pid}:whatsapp:ext-123")
    m_bri.assert_awaited_once()
    db.commit.assert_awaited_once()
    m_proc.assert_called_once_with(str(mid), str(pid))
    m_legacy.assert_not_called()


def test_generate_ai_response_rolls_back_on_outbox_failure_and_requires_customer():
    """Failed Outbox/Intent creation rolls back cleanly without committing or enqueuing."""
    from app.domains.messages.models import MessageDirection
    from app.workers.tasks.core import generate_ai_response

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    inbound = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, direction=MessageDirection.INBOUND,
        provider="whatsapp", platform="whatsapp", external_id="ext-456",
        content="hello", status="received", sender={"id": "c1"},
    )
    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=inbound)))

    with patch.object(generate_ai_response, "tenant_db", _tdb_cm(db)), \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock(side_effect=RuntimeError("outbox_boom"))), \
         patch("app.workers.tasks.ai_tasks.process_incoming_message.delay") as m_proc:
        with pytest.raises(RuntimeError, match="outbox_boom"):
            generate_ai_response.run(str(pid), str(mid), auto_send=True)

    db.rollback.assert_awaited_once()
    db.commit.assert_not_called()
    m_proc.assert_not_called()

    # Missing customer_id fails closed
    inbound_no_cust = SimpleNamespace(
        id=mid, project_id=pid, customer_id=None, direction=MessageDirection.INBOUND,
        provider="whatsapp", platform="whatsapp", external_id="ext-789",
        content="hello", status="received", sender={"id": "c1"},
    )
    db2 = _mock_db()
    db2.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=inbound_no_cust)))
    with patch.object(generate_ai_response, "tenant_db", _tdb_cm(db2)):
        res2 = generate_ai_response.run(str(pid), str(mid), auto_send=True)
    assert res2["status"] == "failed"
    db2.commit.assert_not_called()


def test_process_message_queue_excludes_ai_and_send_message_task_terminalizes_queued_ai():
    """process_message_queue filters to human sender; send_message_task terminalizes queued AI rows."""
    from app.domains.messages.models import MessageDirection
    from app.workers.tasks.core import process_message_queue, send_message_task

    stmts = []
    mock_sdb = AsyncMock()

    async def _exec(stmt):
        stmts.append(stmt)
        res = MagicMock()
        res.all.return_value = []
        return res

    mock_sdb.execute = _exec

    @asynccontextmanager
    async def _disc():
        yield mock_sdb

    with patch.object(process_message_queue, "discovery_db", _disc):
        res_q = process_message_queue.run()
    assert res_q == {"status": "completed", "processed": 0}
    assert "human" in str(stmts[0].compile(compile_kwargs={"literal_binds": True}))

    # Legacy queued AI message is rejected AND transitioned to 'failed' so it never loops
    pid, mid = uuid4(), uuid4()
    db = _mock_db()
    executed_sql = []

    async def _ai_exec(stmt, params=None):
        executed_sql.append(str(stmt))
        if len(executed_sql) == 1:
            return MagicMock(fetchone=MagicMock(return_value=None))
        if len(executed_sql) == 2:
            return MagicMock(fetchone=MagicMock(return_value=("queued", "outbound", {"type": "ai_assistant"}, {})))
        return MagicMock()

    db.execute = _ai_exec
    with patch.object(send_message_task, "tenant_db", _tdb_cm(db)):
        res_s = send_message_task.run(str(pid), str(mid))
    assert res_s == {"status": "rejected", "reason": "durable_dispatch_authorization_required"}
    assert any("durable_dispatch_authorization_required" in s and "failed" in s for s in executed_sql)
    db.commit.assert_awaited_once()


def test_duplicate_outbox_claim_is_idempotent_and_invoking_fenced():
    """Duplicate process_incoming_message is idempotent when claim_outbox_job returns (False, None)."""
    from app.workers.tasks.ai_tasks import process_incoming_message

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, provider="whatsapp", platform="whatsapp",
        external_id="ext-dup", content="hi", attachments=None, content_type="text",
    )
    db = _mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=msg)))
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(db)), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(False, None))), \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock()) as m_auth:
        assert process_incoming_message.run(str(mid), str(pid)) is None
    m_auth.assert_not_called()


@pytest.mark.asyncio
async def test_ambiguous_invoking_fenced_to_uncertain_never_retried():
    """Expired DISPATCHING/INVOKING intent transitions to UNCERTAIN and fails outbox non-retryably."""
    from app.domains.ai.dispatch.models import DispatchIntentStatus, DispatchPhase
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    stale_intent = SimpleNamespace(
        intent_id=f"msg:{mid}", status=DispatchIntentStatus.DISPATCHING.value,
        dispatch_phase=DispatchPhase.INVOKING.value, lease_token="lt-stale",
        lease_expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        is_lease_active=lambda: False,
    )
    db = _mock_db()
    with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=False)), \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.get_by_intent_id", AsyncMock(return_value=stale_intent)), \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.update_status", AsyncMock()) as m_upd, \
         patch("app.services.takeover_guard.fail_outbox_job", AsyncMock()) as m_fail:
        ok, tok = await authorize_ai_dispatch(db, pid, cid, mid, "dkey-inv")
    assert (ok, tok) == (False, None)
    m_upd.assert_awaited_once_with(
        f"msg:{mid}", "lt-stale", DispatchIntentStatus.UNCERTAIN, error_details="intent_fenced:stale_invoking"
    )
    m_fail.assert_awaited_once_with(db, "dkey-inv", "intent_fenced:stale_invoking", retryable=False, auto_commit=False)
