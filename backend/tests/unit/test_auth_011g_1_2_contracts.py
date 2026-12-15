"""Unit tests for AUTH-011G.1.2: fail-closed takeover guard, ordering, and schema contracts."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.domains.ai.conversation.service_control import ConversationControlService
from app.domains.ai.dispatch.models import DispatchIntentStatus
from app.services import dispatch_recovery, takeover_guard
from app.services.webhook_processor import WebhookProcessor


@pytest.fixture(autouse=True)
def _isolated_mock_test_env(monkeypatch: pytest.MonkeyPatch):
    """Ensure offline unit tests never require or open a real database connection."""
    if not os.environ.get("TEST_DATABASE_URL"):
        mock_url = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
        monkeypatch.setenv("TEST_DATABASE_URL", mock_url)
        monkeypatch.setenv("APPROVED_TEST_DATABASE_URL", mock_url)
    import app.db.models  # noqa: F401
    from app.core.config import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()

def _make_mock_db(execute_side_effect=None, scalar_result=None):
    """Build a mock AsyncSession for offline unit tests."""
    db = MagicMock()
    db.in_transaction, db.dirty, db.new = MagicMock(return_value=True), set(), set()
    db.add, db.flush, db.commit, db.refresh, db.rollback = MagicMock(), AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    if execute_side_effect is not None:
        db.execute = AsyncMock(side_effect=execute_side_effect)
    else:
        res = MagicMock()
        res.scalars.return_value.first.return_value = scalar_result
        res.scalar_one_or_none.return_value = scalar_result
        db.execute = AsyncMock(return_value=res)
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["missing_customer", "wrong_tenant"])
async def test_missing_or_wrong_tenant_customer_fails_closed_and_denies_dispatch(scenario):
    """Missing or wrong-tenant CustomerProfile fails outbox, marks intent FAILED, and denies dispatch."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    dedup_key = f"{pid}:meta:wamid.{scenario}"
    captured_sql: list[str] = []

    async def _exec(stmt, *args, **kwargs):
        captured_sql.append(str(stmt))
        res = MagicMock()
        res.scalar_one_or_none.return_value = None
        return res

    db = _make_mock_db(execute_side_effect=_exec)
    intent = SimpleNamespace(intent_id=f"msg:{mid}", status=DispatchIntentStatus.PENDING.value)
    with patch("app.services.takeover_guard.fail_outbox_job", new_callable=AsyncMock) as mock_fail, \
         patch("app.services.takeover_guard.DispatchIntentRepository") as mock_repo_cls:
        repo = mock_repo_cls.return_value
        repo.get_by_intent_id = AsyncMock(return_value=intent)
        repo.transition_status = AsyncMock()
        aborted = await takeover_guard.abort_if_takeover_active(db, pid, cid, mid, dedup_key)

    assert aborted is True
    assert any("customer_profiles.project_id =" in sql and "FOR UPDATE" in sql for sql in captured_sql)
    mock_fail.assert_awaited_once_with(db, dedup_key, "customer_not_found_or_tenant_mismatch", retryable=False, auto_commit=False)
    repo.transition_status.assert_awaited_once_with(
        f"msg:{mid}", DispatchIntentStatus.FAILED, reason="customer_not_found_or_tenant_mismatch"
    )
    db.commit.assert_awaited_once()

    db2 = _make_mock_db(scalar_result=None)
    with patch("app.services.takeover_guard.fail_outbox_job", new_callable=AsyncMock), \
         patch("app.services.takeover_guard.DispatchIntentRepository") as mock_repo_cls2, \
         patch("app.services.dispatch_bridge.bridge_claim_lease", new_callable=AsyncMock) as mock_claim:
        mock_repo_cls2.return_value.get_by_intent_id = AsyncMock(return_value=None)
        authorized, token = await takeover_guard.authorize_ai_dispatch(db2, pid, cid, mid, dedup_key)
    assert (authorized, token) == (False, None)
    mock_claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_db_lookup_error_propagates_and_trigger_records_failure_safely():
    """DB lookup errors propagate out of abort_if_takeover_active and trigger records failure safely."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    with pytest.raises(RuntimeError, match="db_connection_lost"):
        await takeover_guard.abort_if_takeover_active(
            _make_mock_db(execute_side_effect=RuntimeError("db_connection_lost")),
            pid, cid, mid, f"{pid}:meta:wamid.err",
        )

    msg = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, provider="meta",
        external_id="wamid.err", content="hi", platform="whatsapp", attachments=None, content_type="text",
    )
    tdb = _make_mock_db(execute_side_effect=[
        MagicMock(scalar_one_or_none=MagicMock(return_value=msg)),
        RuntimeError("db_lookup_failed"),
    ])

    @asynccontextmanager
    async def _tenant_db(_proj_id):
        yield tdb
    proc = WebhookProcessor(tdb, MagicMock())
    with patch("app.services.webhook_processor.tenant_database_session", _tenant_db), \
         patch("app.services.ai_outbox_service.claim_outbox_job", new_callable=AsyncMock, return_value=(True, 7)), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as mock_runtime_cls, \
         patch("app.services.webhook_processor.dispatch_bridge.record_ai_failure_safely", new_callable=AsyncMock) as mock_record:
        proc._trigger_ai_processing(mid, pid)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    mock_runtime_cls.return_value.process_customer_message.assert_not_called()
    mock_record.assert_awaited_once()
    args = mock_record.await_args.args
    assert args[:4] == (str(pid), f"{pid}:meta:wamid.err", 7, str(mid)) and isinstance(args[5], RuntimeError)


@pytest.mark.asyncio
async def test_authorize_ai_dispatch_claims_lease_and_commits_when_takeover_inactive():
    """Inactive takeover locks customer, claims dispatch lease, commits, and returns (True, token)."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    cust = SimpleNamespace(id=cid, ai_enabled=True, extra_data={"human_takeover": False}, status="AUTHORIZED")
    captured_sql: list[str] = []

    async def _exec(stmt, *args, **kwargs):
        captured_sql.append(str(stmt))
        res = MagicMock()
        res.scalar_one_or_none.return_value = cust
        return res

    db = _make_mock_db(execute_side_effect=_exec)
    with patch("app.services.dispatch_bridge.bridge_claim_lease", new_callable=AsyncMock, return_value="lease-tok-1") as mock_claim:
        authorized, lease_token = await takeover_guard.authorize_ai_dispatch(
            db, pid, cid, mid, f"{pid}:meta:wamid.ok", worker_id="w1"
        )
    assert (authorized, lease_token) == (True, "lease-tok-1")
    assert any("FOR UPDATE" in sql for sql in captured_sql)
    mock_claim.assert_awaited_once_with(db, mid, cid, worker_id="w1")
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("ai_enabled,extra_data", [(False, {}), (True, {"human_takeover": True})])
async def test_active_takeover_cancels_intent_and_denies_authorize_without_lease_or_runtime(ai_enabled, extra_data):
    """Active takeover cancels intent with CANCELLED_TAKEOVER_SUPERSEDED and skips lease claim."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    dedup_key = f"{pid}:meta:wamid.tk"
    db = _make_mock_db(scalar_result=SimpleNamespace(id=cid, ai_enabled=ai_enabled, extra_data=extra_data))
    intent = SimpleNamespace(intent_id=f"msg:{mid}", status=DispatchIntentStatus.PENDING.value)

    assert len(DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED.value) <= 32
    with patch("app.services.takeover_guard.fail_outbox_job", new_callable=AsyncMock) as mock_fail, \
         patch("app.services.takeover_guard.DispatchIntentRepository") as mock_repo_cls, \
         patch("app.services.dispatch_bridge.bridge_claim_lease", new_callable=AsyncMock) as mock_claim, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as mock_runtime_cls:
        repo = mock_repo_cls.return_value
        repo.get_by_intent_id = AsyncMock(return_value=intent)
        repo.transition_status = AsyncMock()
        authorized, lease_token = await takeover_guard.authorize_ai_dispatch(db, pid, cid, mid, dedup_key)

    assert (authorized, lease_token) == (False, None)
    mock_fail.assert_awaited_once_with(db, dedup_key, "human_takeover_active", retryable=False, auto_commit=False)
    repo.transition_status.assert_awaited_once_with(
        f"msg:{mid}", DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED, reason="human_takeover_active"
    )
    db.commit.assert_awaited_once()
    mock_claim.assert_not_awaited()
    mock_runtime_cls.return_value.process_customer_message.assert_not_called()


@pytest.mark.asyncio
async def test_transaction_ordering_takeover_before_worker_and_worker_before_takeover():
    """Verify both commit orderings: pre-worker takeover denies lease; post-lease takeover blocks send token."""
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    db_takeover_first = _make_mock_db(
        scalar_result=SimpleNamespace(id=cid, ai_enabled=False, extra_data={"human_takeover": True, "takeover_version": 2})
    )
    with patch("app.services.takeover_guard.fail_outbox_job", new_callable=AsyncMock), \
         patch("app.services.takeover_guard.DispatchIntentRepository") as mock_repo_cls, \
         patch("app.services.dispatch_bridge.bridge_claim_lease", new_callable=AsyncMock) as mock_claim:
        mock_repo_cls.return_value.get_by_intent_id = AsyncMock(return_value=None)
        assert await takeover_guard.authorize_ai_dispatch(db_takeover_first, pid, cid, mid, "k-order-a") == (False, None)
    mock_claim.assert_not_awaited()

    db_worker_first = _make_mock_db(
        scalar_result=SimpleNamespace(id=cid, ai_enabled=True, extra_data={"human_takeover": False, "takeover_version": 1}, status="AUTHORIZED")
    )
    with patch("app.services.dispatch_bridge.bridge_claim_lease", new_callable=AsyncMock, return_value="lease-b") as mock_claim_b:
        assert await takeover_guard.authorize_ai_dispatch(db_worker_first, pid, cid, mid, "k-order-b") == (True, "lease-b")
    mock_claim_b.assert_awaited_once()
    db_worker_first.commit.assert_awaited_once()

    tok1 = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", takeover_version=1)
    db_active = _make_mock_db(scalar_result=SimpleNamespace(id=cid, ai_enabled=False, extra_data={"human_takeover": True, "takeover_version": 2}))
    ok_active, reason_active = await ConversationControlService.validate_and_consume_token(db_active, tok1, pid, cid)
    assert ok_active is False and reason_active == "human_takeover_active"

    tok2 = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", takeover_version=1)
    db_bumped = _make_mock_db(scalar_result=SimpleNamespace(id=cid, ai_enabled=True, extra_data={"human_takeover": False, "takeover_version": 2}))
    ok_ver, reason_ver = await ConversationControlService.validate_and_consume_token(db_bumped, tok2, pid, cid)
    assert ok_ver is False and reason_ver.startswith("takeover_version_superseded:")


@pytest.mark.asyncio
async def test_poll_and_dispatch_outbox_batch_calls_authorize_and_skips_runtime_on_takeover():
    """Outbox recovery poller calls authorize_ai_dispatch and skips CanonicalAIRuntime when denied."""
    pid, mid, cid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, provider="meta",
        external_id="wamid.rec", content="hi", platform="whatsapp", attachments=None, content_type="text",
    )
    sdb, tdb = _make_mock_db(), _make_mock_db(scalar_result=msg)
    @asynccontextmanager
    async def _sched_db():
        yield sdb
    @asynccontextmanager
    async def _tenant_db(_proj_id):
        yield tdb

    job = {"project_id": pid, "message_id": mid, "dedup_key": f"{pid}:meta:wamid.rec"}
    with patch("app.services.dispatch_recovery.scheduler_discovery_session", _sched_db), \
         patch("app.services.dispatch_recovery.discover_and_throttle_outbox_jobs", new_callable=AsyncMock, return_value=[job]), \
         patch("app.services.dispatch_recovery.tenant_database_session", _tenant_db), \
         patch("app.services.dispatch_recovery.claim_outbox_job", new_callable=AsyncMock, return_value=(True, 1)), \
         patch("app.services.dispatch_recovery.authorize_ai_dispatch", new_callable=AsyncMock, return_value=(False, None)) as mock_auth, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as mock_runtime_cls:
        result = await dispatch_recovery.poll_and_dispatch_outbox_batch()

    assert result == {"discovered": 1, "dispatched": 0, "failed": 0}
    mock_auth.assert_awaited_once_with(tdb, pid, cid, mid, job["dedup_key"], worker_id="outbox_poller")
    mock_runtime_cls.return_value.process_customer_message.assert_not_called()


def test_dispatch_intent_schema_check_includes_cancel_and_failed_statuses():
    """Migration chk_dispatch_intent_status explicitly allows CANCELLED_TAKEOVER_SUPERSEDED and FAILED."""
    mig_path = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "2026_11_24_ai_dispatch_intents.py"
    text = mig_path.read_text(encoding="utf-8")
    assert "chk_dispatch_intent_status" in text
    assert f"'{DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED.value}'" in text
    assert f"'{DispatchIntentStatus.FAILED.value}'" in text
    assert len(DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED.value) <= 32
    assert len(DispatchIntentStatus.FAILED.value) <= 32
