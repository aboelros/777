"""Offline contract & regression tests for AUTH-011G.1.3."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import pytest

MOCK_DB_URL = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"


@pytest.fixture(autouse=True)
def _isolated_mock_test_env(monkeypatch: pytest.MonkeyPatch):
    if not os.environ.get("TEST_DATABASE_URL"):
        monkeypatch.setenv("TEST_DATABASE_URL", MOCK_DB_URL)
        monkeypatch.setenv("APPROVED_TEST_DATABASE_URL", MOCK_DB_URL)
    import app.db.models  # noqa: F401
    from app.core.config import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _cm(val):
    @asynccontextmanager
    async def _gen(*_args, **_kwargs):
        yield val
    return _gen


def _make_mock_db(execute_side_effect=None, scalar_result=None):
    db = MagicMock()
    db.in_transaction, db.dirty, db.new = MagicMock(return_value=True), set(), set()
    db.add, db.flush, db.commit, db.refresh, db.rollback = MagicMock(), AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    db.begin_nested = _cm(None)
    if execute_side_effect is not None:
        db.execute = AsyncMock(side_effect=execute_side_effect)
    else:
        res = MagicMock(rowcount=1)
        res.scalars.return_value.first.return_value = scalar_result
        res.scalar_one_or_none.return_value = scalar_result
        db.execute = AsyncMock(return_value=res)
    return db


def _cust_db(customer, captured_sql: list[str] | None = None, fail_outbox: bool = False):
    async def _exec(stmt, *args, **kwargs):
        sql = str(stmt)
        if captured_sql is not None:
            captured_sql.append(sql)
        if fail_outbox and "ai_dispatch_outbox" in sql:
            raise RuntimeError("outbox_update_failed")
        res = MagicMock(rowcount=1)
        res.scalar_one_or_none.return_value = customer if "customer_profiles" in sql else None
        return res
    return _make_mock_db(execute_side_effect=_exec)


def _mock_intent_repo(intent=None, update_side_effect=None):
    from app.domains.ai.dispatch.repository import DispatchIntentRepository
    repo = MagicMock(spec=DispatchIntentRepository)
    repo.get_by_intent_id = AsyncMock(return_value=intent)
    repo.update_status = AsyncMock(side_effect=update_side_effect)
    return repo


@pytest.mark.asyncio
async def test_atomicity_outbox_and_intent_commit_in_single_commit_on_takeover():
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.services import takeover_guard
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    cust = SimpleNamespace(id=cid, ai_enabled=False, extra_data={"human_takeover": True})
    intent = SimpleNamespace(intent_id=f"msg:{mid}", status=DispatchIntentStatus.DISPATCHING.value, lease_token="lt-1")
    captured_sql: list[str] = []
    db, repo = _cust_db(cust, captured_sql=captured_sql), _mock_intent_repo(intent=intent)
    with patch("app.services.takeover_guard.DispatchIntentRepository", return_value=repo):
        aborted = await takeover_guard.abort_if_takeover_active(db, pid, cid, mid, f"{pid}:meta:wamid.a1")
    assert aborted is True and any("ai_dispatch_outbox" in s for s in captured_sql)
    repo.update_status.assert_awaited_once_with(
        intent_id=f"msg:{mid}", expected_lease_token="lt-1",
        new_status=DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED, error_details="human_takeover_active",
    )
    db.commit.assert_awaited_once(); db.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_atomicity_intent_failure_rolls_back_outbox():
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.services import takeover_guard
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    cust = SimpleNamespace(id=cid, ai_enabled=False, extra_data={"human_takeover": True})
    intent = SimpleNamespace(intent_id=f"msg:{mid}", status=DispatchIntentStatus.DISPATCHING.value, lease_token="lt-2")
    db, repo = _cust_db(cust), _mock_intent_repo(intent=intent, update_side_effect=RuntimeError("intent_update_failed"))
    with patch("app.services.takeover_guard.DispatchIntentRepository", return_value=repo):
        with pytest.raises(RuntimeError, match="intent_update_failed"):
            await takeover_guard.abort_if_takeover_active(db, pid, cid, mid, f"{pid}:meta:wamid.a2")
    db.rollback.assert_awaited_once(); db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_atomicity_outbox_failure_rolls_back_intent():
    from app.services import takeover_guard
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    db = _cust_db(SimpleNamespace(id=cid, ai_enabled=False, extra_data={"human_takeover": True}), fail_outbox=True)
    repo = _mock_intent_repo()
    with patch("app.services.takeover_guard.DispatchIntentRepository", return_value=repo):
        with pytest.raises(RuntimeError, match="outbox_update_failed"):
            await takeover_guard.abort_if_takeover_active(db, pid, cid, mid, f"{pid}:meta:wamid.a3")
    repo.update_status.assert_not_awaited(); db.rollback.assert_awaited_once(); db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_fail_outbox_job_auto_commit_false_does_not_commit_under_for_update_lock():
    from app.services.ai_outbox_service import fail_outbox_job
    db = _make_mock_db()
    assert await fail_outbox_job(db, "p:meta:w.lock", "human_takeover_active", retryable=False, auto_commit=False) is True
    db.execute.assert_awaited_once(); db.commit.assert_not_awaited(); db.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrency_takeover_before_authorize_and_authorize_before_takeover():
    from app.services import takeover_guard
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    db_tk = _cust_db(SimpleNamespace(id=cid, ai_enabled=False, extra_data={"human_takeover": True}))
    with patch("app.services.takeover_guard.DispatchIntentRepository", return_value=_mock_intent_repo()), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", new_callable=AsyncMock) as mock_claim:
        assert await takeover_guard.authorize_ai_dispatch(db_tk, pid, cid, mid, "k-tk") == (False, None)
    mock_claim.assert_not_awaited()
    db_ok = _cust_db(SimpleNamespace(id=cid, ai_enabled=True, extra_data={"human_takeover": False}))
    intent_ok = SimpleNamespace(intent_id=f"msg:{mid}"[:64], status="AUTHORIZED", dispatch_phase=None, attempt_count=0, max_attempts=3, is_lease_active=lambda: False)
    with patch("app.services.takeover_guard.DispatchIntentRepository.get_by_intent_id", AsyncMock(return_value=intent_ok)), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", new_callable=AsyncMock, return_value="lease-1") as mock_claim2:
        assert await takeover_guard.authorize_ai_dispatch(db_ok, pid, cid, mid, "k-ok", worker_id="w1") == (True, "lease-1")
    mock_claim2.assert_awaited_once_with(db_ok, mid, cid, worker_id="w1"); db_ok.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrency_two_workers_same_outbox_job_only_winner_authorizes():
    from app.services import dispatch_recovery
    pid, mid, cid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(id=mid, project_id=pid, customer_id=cid, provider="meta", external_id="w.r", content="hi", platform="whatsapp", attachments=None, content_type="text")
    job = {"project_id": pid, "message_id": mid, "dedup_key": f"{pid}:meta:w.r"}
    sdb, tdb = _make_mock_db(), _make_mock_db(scalar_result=msg)
    with patch("app.services.dispatch_recovery.scheduler_discovery_session", _cm(sdb)), \
         patch("app.services.dispatch_recovery.discover_and_throttle_outbox_jobs", new_callable=AsyncMock, return_value=[job]), \
         patch("app.services.dispatch_recovery.tenant_database_session", _cm(tdb)), \
         patch("app.services.dispatch_recovery.claim_outbox_job", new_callable=AsyncMock, side_effect=[(True, 1), (False, None)]), \
         patch("app.services.dispatch_recovery.authorize_ai_dispatch", new_callable=AsyncMock, return_value=(True, "l-1")) as mock_auth, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as mock_rt, \
         patch("app.services.dispatch_recovery.complete_outbox_job", new_callable=AsyncMock), \
         patch("app.services.dispatch_bridge.bridge_complete_intent", new_callable=AsyncMock, return_value=True):
        mock_rt.return_value.initialize_integrations = AsyncMock()
        mock_rt.return_value.process_customer_message = AsyncMock(return_value={"status": "ok"})
        r1, r2 = await asyncio.gather(dispatch_recovery.poll_and_dispatch_outbox_batch(), dispatch_recovery.poll_and_dispatch_outbox_batch())
    assert sorted([r1["dispatched"], r2["dispatched"]]) == [0, 1]
    mock_auth.assert_awaited_once(); mock_rt.return_value.process_customer_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrency_pending_retry_poller_cannot_bypass_takeover_guard():
    from app.services import dispatch_recovery
    pid, mid, cid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(id=mid, project_id=pid, customer_id=cid, provider="meta", external_id="w.rt", content="hi", platform="whatsapp", attachments=None, content_type="text")
    job = {"project_id": pid, "message_id": mid, "dedup_key": f"{pid}:meta:w.rt"}
    sdb, tdb = _make_mock_db(), _make_mock_db(scalar_result=msg)
    with patch("app.services.dispatch_recovery.scheduler_discovery_session", _cm(sdb)), \
         patch("app.services.dispatch_recovery.discover_and_throttle_outbox_jobs", new_callable=AsyncMock, return_value=[job]), \
         patch("app.services.dispatch_recovery.tenant_database_session", _cm(tdb)), \
         patch("app.services.dispatch_recovery.claim_outbox_job", new_callable=AsyncMock, return_value=(True, 2)), \
         patch("app.services.dispatch_recovery.authorize_ai_dispatch", new_callable=AsyncMock, return_value=(False, None)) as mock_auth, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime") as mock_rt:
        res = await dispatch_recovery.poll_and_dispatch_outbox_batch()
    assert res == {"discovered": 1, "dispatched": 0, "failed": 0}
    mock_auth.assert_awaited_once_with(tdb, pid, cid, mid, job["dedup_key"], worker_id="outbox_poller")
    mock_rt.return_value.process_customer_message.assert_not_called()


@pytest.mark.asyncio
async def test_send_boundary_token_validation_lifecycle_and_security():
    from app.domains.ai.conversation.service_control import ConversationControlService
    pid, cid = uuid4(), uuid4()
    tok_tk = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", takeover_version=1)
    db_tk = _make_mock_db(scalar_result=SimpleNamespace(id=cid, ai_enabled=False, extra_data={"human_takeover": True, "takeover_version": 2}))
    assert await ConversationControlService.validate_and_consume_token(db_tk, tok_tk, pid, cid) == (False, "human_takeover_active")
    db_tk.rollback.assert_awaited_once()
    db_ver = _make_mock_db(scalar_result=SimpleNamespace(id=cid, ai_enabled=True, extra_data={"human_takeover": False, "takeover_version": 2}))
    ok_v, reason_v = await ConversationControlService.validate_and_consume_token(db_ver, tok_tk, pid, cid)
    assert ok_v is False and reason_v.startswith("takeover_version_superseded:")
    db_ver.rollback.assert_awaited_once()
    tok_ok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", takeover_version=1)
    db_ok = _make_mock_db(scalar_result=SimpleNamespace(id=cid, ai_enabled=True, extra_data={"human_takeover": False, "takeover_version": 1}))
    assert await ConversationControlService.validate_and_consume_token(db_ok, tok_ok, pid, cid) == (True, "authorized")
    db_ok.commit.assert_awaited_once()
    assert await ConversationControlService.validate_and_consume_token(db_ok, tok_ok, pid, cid) == (False, "token_already_consumed")
    tok_x, db_x = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", takeover_version=1), _make_mock_db()
    assert await ConversationControlService.validate_and_consume_token(db_x, tok_x, uuid4(), cid) == (False, "tenant_or_customer_mismatch")
    db_x.execute.assert_not_called()


@pytest.mark.asyncio
async def test_regression_missing_customer_and_db_error_fail_closed():
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.services import takeover_guard
    pid, cid, mid = uuid4(), uuid4(), uuid4()
    with patch("app.services.takeover_guard.DispatchIntentRepository", return_value=_mock_intent_repo()), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", new_callable=AsyncMock) as mock_claim:
        assert await takeover_guard.authorize_ai_dispatch(_make_mock_db(scalar_result=None), pid, cid, mid, f"{pid}:meta:w.miss") == (False, None)
    mock_claim.assert_not_awaited()
    tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", takeover_version=1)
    assert await ConversationControlService.validate_and_consume_token(_make_mock_db(scalar_result=None), tok, pid, cid) == (False, "customer_not_found")
    ok_err, reason_err = await ConversationControlService.validate_and_consume_token(_make_mock_db(execute_side_effect=RuntimeError("db_down")), tok, pid, cid)
    assert ok_err is False and reason_err.startswith("authorization_error:")


@pytest.mark.asyncio
async def test_regression_human_ws_notification_and_takeover_release():
    from app.core.context import ServiceContext
    from app.services.webhook_domain import NormalizedMessage
    from app.services.webhook_processor import WebhookProcessor
    async def _run(cust):
        pid, db = uuid4(), _cust_db(cust)
        db.add.side_effect = lambda o: (setattr(o, "id", getattr(o, "id", None) or uuid4()), setattr(o, "created_at", getattr(o, "created_at", None) or datetime.now(timezone.utc)))
        proc = WebhookProcessor(db, MagicMock()); proc._trigger_ai_processing = MagicMock()
        ctx = ServiceContext(service_name="webhook_processor", operation="process_message", project_id=pid)
        msg = NormalizedMessage(provider="meta", platform="whatsapp", external_id=f"wamid.{uuid4()}", sender_id="c1", sender_name="Alice", content="hi")
        with patch("app.services.webhook_processor._is_duplicate", new_callable=AsyncMock, return_value=False), \
             patch("app.services.webhook_processor.ws_manager.broadcast_to_project", new_callable=AsyncMock) as mock_ws, \
             patch("app.services.ai_outbox_service.record_ai_outbox_intent", new_callable=AsyncMock) as mock_outbox, \
             patch("app.services.dispatch_bridge.bridge_create_intent", new_callable=AsyncMock) as mock_bridge:
            res = await proc.process_message(ctx, msg)
        return res, mock_ws, mock_outbox, mock_bridge, proc
    res_tk, ws_tk, out_tk, br_tk, proc_tk = await _run(SimpleNamespace(id=uuid4(), name="Alice", ai_enabled=False, extra_data={"human_takeover": True}))
    assert res_tk["ai_suppressed"] is True and res_tk["reason"] == "human_takeover"
    ws_tk.assert_awaited_once(); out_tk.assert_not_awaited(); br_tk.assert_not_awaited(); proc_tk._trigger_ai_processing.assert_not_called()
    res_rel, ws_rel, out_rel, br_rel, proc_rel = await _run(SimpleNamespace(id=uuid4(), name="Alice", ai_enabled=True, extra_data={"human_takeover": False}))
    assert res_rel["status"] == "processed" and "ai_suppressed" not in res_rel
    ws_rel.assert_awaited_once(); out_rel.assert_awaited_once(); br_rel.assert_awaited_once(); proc_rel._trigger_ai_processing.assert_called_once()
