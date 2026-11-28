"""Unit tests for dispatch_bridge, complete_intent, and webhook_processor retry safety."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.core.context import ServiceContext
from app.domains.ai.dispatch.models import DispatchIntentStatus
from app.domains.ai.dispatch.repository import CASPreconditionFailedError, DispatchIntentRepository
from app.services.dispatch_bridge import (
    bridge_claim_lease,
    bridge_complete_intent,
    bridge_create_intent,
    extract_takeover_version,
    record_ai_failure_safely,
)
from app.services.webhook_domain import NormalizedMessage
from app.services.webhook_processor import WebhookProcessor


def _make_async_cm(val):
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=val)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


@pytest.mark.asyncio
async def test_repository_complete_intent_fencing():
    session = AsyncMock(execute=AsyncMock(return_value=MagicMock(rowcount=1)))
    repo = DispatchIntentRepository(session)
    expected = MagicMock(status="PROVIDER_ACCEPTED")
    repo.get_by_intent_id = AsyncMock(return_value=expected)

    res = await repo.complete_intent("msg:1", "tok_1")
    assert res is expected
    stmt = session.execute.call_args[0][0]
    vals = {c.name: getattr(v, "value", v) for c, v in stmt._values.items()}
    assert vals["status"] == DispatchIntentStatus.PROVIDER_ACCEPTED.value
    assert vals["delivery_status"] == "DISPATCHED"
    assert vals["lease_token"] is None

    with pytest.raises(ValueError, match="expected_lease_token"):
        await repo.complete_intent("msg:1", "")

    session.execute.return_value = MagicMock(rowcount=0)
    with pytest.raises(CASPreconditionFailedError):
        await repo.complete_intent("msg:1", "tok_stale", provider_message_id="pmid_1", observed_at=datetime.now(timezone.utc))


def test_extract_takeover_version_handles_malformed():
    assert extract_takeover_version(None) == 1
    assert extract_takeover_version({}) == 1
    assert extract_takeover_version({"takeover_version": 4}) == 4
    assert extract_takeover_version({"takeover_version": -3}) == 0
    assert extract_takeover_version({"takeover_version": "bad"}) == 1


@pytest.mark.asyncio
async def test_bridge_create_claim_and_complete():
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    db = MagicMock()
    db.begin_nested = MagicMock(return_value=_make_async_cm(None))
    db.execute = AsyncMock()

    with patch("app.services.dispatch_bridge.DispatchIntentRepository") as mock_repo_cls:
        repo = mock_repo_cls.return_value
        repo.get_by_intent_id = AsyncMock(return_value=None)
        repo.create_intent = AsyncMock()

        intent_id = await bridge_create_intent(
            db, pid, cid, "whatsapp", mid, f"{pid}:meta:ext1", takeover_version=3, content="hello"
        )
        assert intent_id == f"msg:{mid}"
        repo.create_intent.assert_awaited_once()
        created_schema = repo.create_intent.call_args[0][0]
        assert created_schema.takeover_version == 3
        assert created_schema.channel == "whatsapp"

        # Claim lease
        repo.get_by_intent_id = AsyncMock(return_value=MagicMock(takeover_version=3))
        repo.claim_lease = AsyncMock(return_value=(True, MagicMock(lease_token="lease_abc")))
        lease = await bridge_claim_lease(db, mid, cid)
        assert lease == "lease_abc"

        # Complete intent
        repo.complete_intent = AsyncMock()
        ok = await bridge_complete_intent(db, mid, lease)
        assert ok is True
        repo.complete_intent.assert_awaited_once_with(
            intent_id=f"msg:{mid}", expected_lease_token="lease_abc", provider_message_id=None
        )


@pytest.mark.asyncio
async def test_record_ai_failure_safely_guards_none_and_uses_fresh_session():
    with patch("app.services.dispatch_bridge.tenant_database_session") as mock_tds, \
         patch("app.services.dispatch_bridge.fail_outbox_job", new_callable=AsyncMock) as mock_fail:
        # Task B2: dedup_key is None -> must not open session or call fail_outbox_job
        await record_ai_failure_safely(str(uuid4()), None, None, str(uuid4()), None, RuntimeError("early"))
        mock_tds.assert_not_called()
        mock_fail.assert_not_awaited()

        # Task B1: dedup_key is set -> opens fresh tenant_database_session
        fresh_db = AsyncMock()
        fresh_db.execute.return_value = MagicMock(fetchone=MagicMock(return_value=("DISPATCHING", "CLAIMING")))
        mock_tds.return_value = _make_async_cm(fresh_db)
        with patch("app.services.dispatch_bridge.bridge_fail_intent", new_callable=AsyncMock) as mock_bf:
            await record_ai_failure_safely(str(uuid4()), "k1", 2, str(uuid4()), "lt_1", RuntimeError("boom"))
            mock_tds.assert_called_once()
            mock_fail.assert_awaited_once_with(fresh_db, "k1", "boom", retryable=True, fencing_token=2)
            mock_bf.assert_awaited_once()
            fresh_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_webhook_processor_save_message_dual_writes():
    pid, cid = uuid4(), uuid4()
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    proc = WebhookProcessor(db, MagicMock())
    ctx = MagicMock(project_id=pid)
    msg_data = NormalizedMessage(
        provider="meta", platform="whatsapp", external_id="wamid.1",
        sender_id="12345", sender_name="User", content="hi",
    )

    with patch("app.services.ai_outbox_service.record_ai_outbox_intent", new_callable=AsyncMock) as mock_rec, \
         patch("app.services.dispatch_bridge.bridge_create_intent", new_callable=AsyncMock) as mock_bridge:
        saved = await proc._save_message(ctx, cid, msg_data, takeover_version=5)
        assert saved is not None
        mock_rec.assert_awaited_once()
        mock_bridge.assert_awaited_once()
        assert mock_bridge.call_args[0][6] == 5


@pytest.mark.asyncio
async def test_trigger_ai_processing_pre_claim_error_no_unbound_local():
    pid, mid = uuid4(), uuid4()
    proc = WebhookProcessor(MagicMock(), MagicMock())

    with patch("app.services.webhook_processor.tenant_database_session") as mock_tds, \
         patch("app.services.dispatch_bridge.record_ai_failure_safely", new_callable=AsyncMock) as mock_rec_fail, \
         patch("app.services.webhook_processor.asyncio.get_running_loop") as mock_loop:
        mock_tds.side_effect = RuntimeError("db connect failed")
        coros = []
        mock_loop.return_value.create_task = lambda c: coros.append(c)

        proc._trigger_ai_processing(mid, pid)
        assert len(coros) == 1
        await coros[0]

        mock_rec_fail.assert_awaited_once()
        assert mock_rec_fail.call_args[0][1] is None  # dedup_key is None
        assert mock_rec_fail.call_args[0][2] is None  # fencing_token is None
