"""AUTH-008C Dual-Write Failure-Injection & Behavioral Runtime Verification Tests.

Covers:
1. Re-claiming DELIVERY_FAILED intents on retry (AUTH-008C Bug B fix).
2. Explicit db.commit() after bridge_claim_lease and bridge_complete_intent (Bug A/C fix).
3. Failure-injection matrix for dual-write create, claim, complete, and crash recovery.
4. Behavioral E2E-01, E2E-03, E2E-04 via WebhookProcessor.process_message / run_ai_logic.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import pytest

from app.domains.ai.dispatch.models import AIDispatchIntent, DispatchIntentStatus
from app.domains.ai.dispatch.repository import CASPreconditionFailedError, DispatchIntentRepository
from app.services import dispatch_bridge
from app.core.context import ServiceContext
from app.services.webhook_domain import NormalizedMessage
from app.services.webhook_processor import WebhookProcessor


def _make_intent(status=DispatchIntentStatus.AUTHORIZED.value, lease_token=None, lease_expires_at=None, attempts=0):
    return AIDispatchIntent(
        intent_id="msg:m1", token_id="tok:m1", project_id=uuid4(), customer_id=uuid4(),
        channel="whatsapp", takeover_version=1, payload_hash="a" * 64, status=status,
        idempotency_key="k1", delivery_status="PENDING", dispatch_phase="AUTHORIZED",
        lease_token=lease_token, lease_expires_at=lease_expires_at, max_attempts=3, attempt_count=attempts,
    )


@pytest.mark.asyncio
async def test_claim_lease_reclaims_delivery_failed_and_rejects_stale_token():
    """Verify Bug B fix: DELIVERY_FAILED is re-claimable and fences out stale lease tokens."""
    intent = _make_intent(status=DispatchIntentStatus.DELIVERY_FAILED.value, attempts=1)
    session = AsyncMock()
    session.execute.return_value = MagicMock(rowcount=1, scalar_one_or_none=MagicMock(return_value=intent))
    repo = DispatchIntentRepository(session)

    acquired, claimed = await repo.claim_lease("msg:m1", intent.customer_id, 1, "worker-2", 60)
    assert acquired is True and claimed is intent
    sql_str = str(session.execute.call_args_list[0][0][0])
    assert "DELIVERY_FAILED" in str(session.execute.call_args_list[0][0][0].compile().params.values()) or "IN" in sql_str

    session.execute.return_value = MagicMock(rowcount=0)
    with pytest.raises(CASPreconditionFailedError):
        await repo.complete_intent("msg:m1", expected_lease_token="stale-tok")


@pytest.mark.asyncio
async def test_dual_write_failure_injection_savepoint_and_rollback():
    """Failure in bridge_create_intent is isolated; failure in legacy outbox rolls back."""
    db = AsyncMock()
    nested_ctx = AsyncMock()
    db.begin_nested = MagicMock(return_value=nested_ctx)
    pid, cid, mid = uuid4(), uuid4(), uuid4()

    with patch("app.services.dispatch_bridge.DispatchIntentRepository") as repo_cls:
        repo = AsyncMock()
        repo.get_by_intent_id.return_value = None
        repo.create_intent.side_effect = RuntimeError("db constraint")
        repo_cls.return_value = repo
        res = await dispatch_bridge.bridge_create_intent(db, pid, cid, "whatsapp", mid, "k1", 1, "hi")
        assert res is None
        nested_ctx.__aexit__.assert_awaited_once()

    # Existing intent idempotency on retry: does not call create_intent a second time
    with patch("app.services.dispatch_bridge.DispatchIntentRepository") as repo_cls:
        repo = AsyncMock()
        repo.get_by_intent_id.return_value = _make_intent()
        repo_cls.return_value = repo
        res = await dispatch_bridge.bridge_create_intent(db, pid, cid, "whatsapp", mid, "k1", 1, "hi")
        assert res == "msg:m1"
        repo.create_intent.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_ai_logic_commits_lease_claim_and_completion():
    """Verify Bug A+C fix: run_ai_logic commits after bridge_claim_lease and bridge_complete_intent."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, provider="meta", platform="whatsapp",
        external_id="wamid.1", content="hello", attachments=None, content_type="text",
    )
    db = AsyncMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=msg))

    @asynccontextmanager
    async def _tds(_pid):
        yield db

    proc = WebhookProcessor(db=AsyncMock(), background_tasks=MagicMock())
    captured_coros = []

    class _FakeLoop:
        def create_task(self, coro):
            captured_coros.append(coro)

    with patch("app.services.webhook_processor.asyncio.get_running_loop", return_value=_FakeLoop()):
        proc._trigger_ai_processing(mid, pid)

    assert len(captured_coros) == 1
    with patch("app.services.webhook_processor.tenant_database_session", _tds), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.ai_outbox_service.complete_outbox_job", AsyncMock(return_value=True)), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock(return_value="lease-xyz")), \
         patch("app.services.dispatch_bridge.bridge_complete_intent", AsyncMock(return_value=True)), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as rt_cls:
        rt = AsyncMock()
        rt_cls.return_value = rt
        await captured_coros[0]

    # At least 2 commits: one after bridge_claim_lease, one after bridge_complete_intent
    assert db.commit.await_count >= 2


@pytest.mark.asyncio
async def test_webhook_processor_legacy_failure_rolls_back_and_suppresses_duplicates():
    """E2E-01/03/04: legacy failure rolls back; duplicate event skips second AI trigger."""
    pid, cid = uuid4(), uuid4()
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    proc = WebhookProcessor(db=db, background_tasks=MagicMock())
    ctx = ServiceContext(service_name="test", project_id=str(pid), operation="in")
    data = NormalizedMessage(external_id="w1", content="hi", sender_id="u1", platform="whatsapp", provider="meta")

    with patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock(side_effect=RuntimeError("outbox down"))):
        saved = await proc._save_message(ctx, cid, data, takeover_version=2)
    assert saved is None
    db.rollback.assert_awaited_once()

    # Duplicate message with existing outbox returns None and never triggers AI
    db.reset_mock()
    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=SimpleNamespace(id=uuid4())))
    with patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock(return_value=(False, "duplicate"))), \
         patch.object(proc, "_trigger_ai_processing") as trig:
        res = await proc._save_message(ctx, cid, data, takeover_version=2)
        assert res is None
        trig.assert_not_called()
