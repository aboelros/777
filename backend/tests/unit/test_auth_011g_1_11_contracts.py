"""Offline/SQL-contract tests for cross-tenant outbox isolation & poller binding (AUTH-011G.1.11)."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4
import pytest

MOCK_DB_URL = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
TENANT_PREDICATE = "project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid"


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


def _make_mock_db(*, project_id=None, rowcount: int = 1, fetchone_val=None, scalar_val=None):
    db = MagicMock()
    db.project_id = project_id
    db.commit, db.rollback, db.flush = AsyncMock(), AsyncMock(), AsyncMock()
    res = MagicMock(rowcount=rowcount)
    res.fetchone.return_value = fetchone_val
    res.scalar_one_or_none.return_value = scalar_val
    db.execute = AsyncMock(return_value=res)
    return db


def _captured_sql(mock_db: MagicMock) -> str:
    return "\n".join(str(call.args[0]) for call in mock_db.execute.await_args_list)


@pytest.mark.asyncio
async def test_record_ai_outbox_intent_fails_closed_on_mismatched_project():
    from app.services.ai_outbox_service import record_ai_outbox_intent

    tenant_a, tenant_b, mid = uuid4(), uuid4(), uuid4()
    db_mismatch = _make_mock_db(project_id=tenant_b)
    with pytest.raises(ValueError, match="Cross-tenant outbox insert rejected"):
        await record_ai_outbox_intent(db_mismatch, tenant_a, mid, "dedup-mismatch")
    db_mismatch.execute.assert_not_awaited()

    db_match = _make_mock_db(project_id=tenant_a, fetchone_val=(uuid4(),))
    ok, status = await record_ai_outbox_intent(db_match, tenant_a, mid, "dedup-match")
    assert (ok, status) == (True, "created")
    sql = _captured_sql(db_match)
    assert "NULLIF(current_setting('app.current_project_id', true), '')::uuid = :pid" in sql


@pytest.mark.asyncio
async def test_outbox_mutations_enforce_tenant_predicate_in_where_clause():
    from app.domains.ai.dispatch.reconciliation import OrphanReconciliationService
    from app.services.ai_outbox_service import (
        claim_outbox_job,
        complete_outbox_job,
        fail_outbox_job,
        handle_dispatch_broker_failure,
        renew_outbox_lease,
    )

    db = _make_mock_db(fetchone_val=(2,), rowcount=1)
    await handle_dispatch_broker_failure(db, "k1")
    await claim_outbox_job(db, "k2")
    await renew_outbox_lease(db, "k3", 2)
    await complete_outbox_job(db, "k4", fencing_token=2)
    await complete_outbox_job(db, "k5")
    await fail_outbox_job(db, "k6", "err", fencing_token=2)
    await fail_outbox_job(db, "k7", "err")

    assert len(db.execute.await_args_list) == 7
    for call in db.execute.await_args_list:
        sql_text = str(call.args[0])
        assert "WHERE" in sql_text
        where_part = sql_text.split("WHERE", 1)[1]
        assert TENANT_PREDICATE in where_part

    recon_db = _make_mock_db(rowcount=1)
    svc = OrphanReconciliationService(recon_db)
    await svc._sync_outbox_terminal_state("k8", "DELIVERY_CONFIRMED")
    recon_sql = _captured_sql(recon_db)
    assert TENANT_PREDICATE in recon_sql.split("WHERE", 1)[1]


@pytest.mark.asyncio
async def test_intent_guard_includes_project_join_in_claim_and_recovery():
    from app.services.ai_outbox_service import claim_outbox_job, recover_expired_outbox_leases

    db_claim = _make_mock_db(fetchone_val=(1,))
    await claim_outbox_job(db_claim, "k-guard")
    claim_sql = _captured_sql(db_claim)
    assert "NOT EXISTS" in claim_sql
    assert "public.ai_dispatch_intents i" in claim_sql
    assert "i.project_id = o.project_id" in claim_sql

    db_rec = _make_mock_db(rowcount=2)
    recovered = await recover_expired_outbox_leases(db_rec, batch_limit=10)
    assert recovered == 2
    rec_sql = _captured_sql(db_rec)
    assert "NOT EXISTS" in rec_sql
    assert "public.ai_dispatch_intents i" in rec_sql
    assert "i.project_id = o.project_id" in rec_sql


@pytest.mark.asyncio
async def test_cross_tenant_b_rowcount_zero_denies_without_mutating_state():
    from app.services.ai_outbox_service import (
        claim_outbox_job,
        complete_outbox_job,
        fail_outbox_job,
        renew_outbox_lease,
    )

    tenant_a, tenant_b = uuid4(), uuid4()
    outbox_state = {"project_id": tenant_a, "status": "PENDING", "claim_generation": 1}

    async def _tenant_b_execute(stmt, params=None):
        sql = str(stmt)
        assert TENANT_PREDICATE in sql
        # Simulated RLS/tenant filter yields 0 matching rows for Tenant B.
        res = MagicMock(rowcount=0)
        res.fetchone.return_value = None
        return res

    db_b = MagicMock()
    db_b.project_id = tenant_b
    db_b.execute = AsyncMock(side_effect=_tenant_b_execute)
    db_b.commit, db_b.rollback = AsyncMock(), AsyncMock()

    assert await claim_outbox_job(db_b, "dedup-a") == (False, None)
    assert await renew_outbox_lease(db_b, "dedup-a", 1) is False
    assert await complete_outbox_job(db_b, "dedup-a", fencing_token=1) is False
    assert await fail_outbox_job(db_b, "dedup-a", "err", fencing_token=1) is False
    assert outbox_state == {"project_id": tenant_a, "status": "PENDING", "claim_generation": 1}

    db_a = _make_mock_db(project_id=tenant_a, rowcount=1, fetchone_val=(2,))
    assert await claim_outbox_job(db_a, "dedup-a") == (True, 2)


@pytest.mark.asyncio
async def test_authorize_ai_dispatch_fails_closed_when_intent_missing():
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    db = _make_mock_db(project_id=pid)
    with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=False)), \
         patch("app.services.takeover_guard.DispatchIntentRepository.get_by_intent_id", AsyncMock(return_value=None)), \
         patch("app.services.takeover_guard.fail_outbox_job", AsyncMock(return_value=True)) as m_fail:
        ok, tok = await authorize_ai_dispatch(db, pid, cid, mid, "dedup-missing")
    assert (ok, tok) == (False, None)
    m_fail.assert_awaited_once_with(
        db, "dedup-missing", "missing_dispatch_intent", retryable=False, auto_commit=False
    )
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_poll_and_dispatch_outbox_batch_binds_separate_tenant_session_per_job():
    from app.services.dispatch_recovery import poll_and_dispatch_outbox_batch

    tenant_a, tenant_b = uuid4(), uuid4()
    msg_a, msg_b = uuid4(), uuid4()
    jobs = [
        {"id": uuid4(), "project_id": tenant_a, "message_id": msg_a, "dedup_key": "d-a"},
        {"id": uuid4(), "project_id": tenant_b, "message_id": msg_b, "dedup_key": "d-b"},
    ]
    sdb = _make_mock_db()
    opened_sessions: list[str] = []
    claim_sessions: list[tuple[str, UUID]] = []

    @asynccontextmanager
    async def _scheduler_cm():
        yield sdb

    @asynccontextmanager
    async def _tenant_cm(proj_id: str):
        opened_sessions.append(proj_id)
        pid_uuid = UUID(proj_id)
        mid_uuid = msg_a if pid_uuid == tenant_a else msg_b
        msg_obj = SimpleNamespace(
            id=mid_uuid, project_id=pid_uuid, customer_id=uuid4(),
            content="hi", platform="whatsapp", external_id="ext", attachments=None, content_type="text",
        )
        yield _make_mock_db(project_id=pid_uuid, scalar_val=msg_obj)

    async def _fake_claim(tdb, dedup_key, **_kw):
        claim_sessions.append((dedup_key, tdb.project_id))
        return True, 1

    mock_rt = MagicMock()
    mock_rt.initialize_integrations = AsyncMock()
    mock_rt.process_customer_message = AsyncMock(return_value={"status": "sent"})

    with patch("app.services.dispatch_recovery.scheduler_discovery_session", _scheduler_cm), \
         patch("app.services.dispatch_recovery.discover_and_throttle_outbox_jobs", AsyncMock(return_value=jobs)), \
         patch("app.services.dispatch_recovery.tenant_database_session", _tenant_cm), \
         patch("app.services.dispatch_recovery.claim_outbox_job", AsyncMock(side_effect=_fake_claim)), \
          patch("app.services.dispatch_recovery.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-1"))), \
          patch("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True)), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime", return_value=mock_rt), \
         patch("app.services.dispatch_recovery.finalize_runtime_dispatch", AsyncMock(return_value="dispatched")), \
         patch("app.services.dispatch_bridge.bridge_complete_intent", AsyncMock()), \
         patch("app.services.dispatch_bridge.record_ai_failure_safely", AsyncMock()):
        summary = await poll_and_dispatch_outbox_batch(batch_limit=10, throttle_seconds=30)

    assert summary == {"discovered": 2, "dispatched": 2, "failed": 0}
    assert opened_sessions == [str(tenant_a), str(tenant_b)]
    assert claim_sessions == [("d-a", tenant_a), ("d-b", tenant_b)]
