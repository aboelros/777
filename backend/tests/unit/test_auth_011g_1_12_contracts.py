"""Offline/SQL-contract tests for outbox RLS hardening & scheduler discovery (AUTH-011G.1.12)."""
from __future__ import annotations

import importlib.util
import inspect
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4
import pytest

MOCK_DB_URL = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
TENANT_PREDICATE = "project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid"
MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "2026_11_27_outbox_rls_scheduler_hardening.py"
)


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


def _load_migration():
    spec = importlib.util.spec_from_file_location("mig_011g_1_12", MIGRATION_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_mock_db(*, project_id=None, rowcount: int = 1, fetchone_val=None, fetchall_val=None, scalar_val=None):
    db = MagicMock()
    db.project_id = project_id
    db.commit, db.rollback, db.flush = AsyncMock(), AsyncMock(), AsyncMock()
    res = MagicMock(rowcount=rowcount)
    res.fetchone.return_value = fetchone_val
    res.fetchall.return_value = [] if fetchall_val is None else fetchall_val
    res.scalar_one_or_none.return_value = scalar_val
    db.execute = AsyncMock(return_value=res)
    return db


def test_migration_revision_and_chain():
    mod = _load_migration()
    assert mod.revision == "2026_11_27_outbox_rls_hardening"
    assert mod.down_revision == "2026_11_26_webhook_resolver_acl_repair"


def test_migration_upgrade_postgresql_executes_rls_and_least_privilege_sql():
    mod = _load_migration()
    executed: list[str] = []
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    with patch.object(mod.op, "get_bind", return_value=bind), \
         patch.object(mod.op, "execute", side_effect=lambda sql: executed.append(str(sql))):
        mod.upgrade()

    full_sql = "\n".join(executed)
    assert "RAISE EXCEPTION" in full_sql
    assert "DROP POLICY ai_dispatch_outbox_app_policy ON public.ai_dispatch_outbox;" in full_sql
    assert "ALTER TABLE public.ai_dispatch_outbox ENABLE ROW LEVEL SECURITY;" in full_sql
    assert "ALTER TABLE public.ai_dispatch_outbox FORCE ROW LEVEL SECURITY;" in full_sql

    for op_name in ("select", "insert", "update", "delete"):
        assert f"CREATE POLICY rls_ai_dispatch_outbox_app_{op_name} ON public.ai_dispatch_outbox" in full_sql
    assert full_sql.count(TENANT_PREDICATE) >= 4

    assert "REVOKE ALL ON TABLE public.ai_dispatch_outbox FROM PUBLIC, automio_scheduler;" in full_sql
    for role in ("anon", "authenticated", "service_role"):
        assert f"'{role}'" in full_sql

    assert (
        "GRANT SELECT (id, project_id, message_id, dedup_key, status, next_attempt_at) "
        "ON public.ai_dispatch_outbox TO automio_scheduler;"
    ) in full_sql
    assert "GRANT UPDATE (next_attempt_at, updated_at) ON public.ai_dispatch_outbox TO automio_scheduler;" in full_sql
    assert "CREATE POLICY rls_ai_dispatch_outbox_scheduler_select ON public.ai_dispatch_outbox" in full_sql
    assert "CREATE POLICY rls_ai_dispatch_outbox_scheduler_update ON public.ai_dispatch_outbox" in full_sql
    assert "has_table_privilege('automio_scheduler', 'public.ai_dispatch_outbox', 'INSERT')" in full_sql
    assert "has_column_privilege('automio_scheduler', 'public.ai_dispatch_outbox', 'status', 'UPDATE')" in full_sql


def test_migration_upgrade_non_postgresql_returns_early_without_sql():
    mod = _load_migration()
    bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    with patch.object(mod.op, "get_bind", return_value=bind), \
         patch.object(mod.op, "execute") as m_exec:
        mod.upgrade()
    m_exec.assert_not_called()


def test_migration_downgrade_fails_closed_never_restores_using_true():
    mod = _load_migration()
    down_src = inspect.getsource(mod.downgrade)
    assert "USING (true)" not in down_src
    with pytest.raises(RuntimeError, match="FAIL CLOSED"):
        mod.downgrade()


@pytest.mark.asyncio
async def test_discover_and_throttle_outbox_jobs_least_privilege_sql():
    from app.services.ai_outbox_service import discover_and_throttle_outbox_jobs

    job_id, proj_id, msg_id = uuid4(), uuid4(), uuid4()
    db = _make_mock_db(fetchall_val=[(job_id, proj_id, msg_id, "k-1")])
    rows = await discover_and_throttle_outbox_jobs(db, batch_limit=25, throttle_seconds=45)

    assert rows == [{"id": job_id, "project_id": proj_id, "message_id": msg_id, "dedup_key": "k-1"}]
    sql = str(db.execute.await_args.args[0])
    assert "SELECT id, project_id, message_id, dedup_key FROM public.ai_dispatch_outbox" in sql
    assert "WHERE status IN ('PENDING', 'RETRYABLE') AND next_attempt_at <= NOW()" in sql
    assert "SET next_attempt_at = NOW() + (:t_sec || ' seconds')::INTERVAL, updated_at = NOW()" in sql
    assert "RETURNING o.id, o.project_id, o.message_id, o.dedup_key;" in sql
    assert "SET status" not in sql


@pytest.mark.asyncio
async def test_poll_and_dispatch_outbox_batch_uses_scheduler_then_per_tenant_session():
    from app.services.dispatch_recovery import poll_and_dispatch_outbox_batch

    tenant_a, tenant_b = uuid4(), uuid4()
    msg_a, msg_b = uuid4(), uuid4()
    jobs = [
        {"id": uuid4(), "project_id": tenant_a, "message_id": msg_a, "dedup_key": "d-a"},
        {"id": uuid4(), "project_id": tenant_b, "message_id": msg_b, "dedup_key": "d-b"},
    ]
    events: list[tuple[str, str]] = []

    @asynccontextmanager
    async def _scheduler_cm():
        events.append(("scheduler_enter", "global"))
        yield _make_mock_db()

    @asynccontextmanager
    async def _tenant_cm(proj_id: str):
        events.append(("tenant_enter", proj_id))
        pid = UUID(proj_id)
        mid = msg_a if pid == tenant_a else msg_b
        msg = SimpleNamespace(
            id=mid, project_id=pid, customer_id=uuid4(),
            content="hi", platform="whatsapp", external_id="ext", attachments=None, content_type="text",
        )
        yield _make_mock_db(project_id=pid, scalar_val=msg)

    async def _fake_claim(tdb, dedup_key, **_kw):
        events.append(("claim", f"{dedup_key}:{tdb.project_id}"))
        return True, 1

    mock_rt = MagicMock()
    mock_rt.initialize_integrations = AsyncMock()
    mock_rt.process_customer_message = AsyncMock(return_value={"status": "sent"})

    with patch("app.services.dispatch_recovery.scheduler_discovery_session", _scheduler_cm), \
         patch("app.services.dispatch_recovery.discover_and_throttle_outbox_jobs", AsyncMock(return_value=jobs)), \
         patch("app.services.dispatch_recovery.tenant_database_session", _tenant_cm), \
         patch("app.services.dispatch_recovery.claim_outbox_job", AsyncMock(side_effect=_fake_claim)), \
          patch("app.services.dispatch_recovery.authorize_ai_dispatch", AsyncMock(return_value=(True, "l1"))), \
          patch("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True)), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime", return_value=mock_rt), \
         patch("app.services.dispatch_recovery.finalize_runtime_dispatch", AsyncMock(return_value="dispatched")), \
         patch("app.services.dispatch_bridge.bridge_complete_intent", AsyncMock()), \
         patch("app.services.dispatch_bridge.record_ai_failure_safely", AsyncMock()):
        summary = await poll_and_dispatch_outbox_batch(batch_limit=10, throttle_seconds=30)

    assert summary == {"discovered": 2, "dispatched": 2, "failed": 0}
    assert events == [
        ("scheduler_enter", "global"),
        ("tenant_enter", str(tenant_a)),
        ("claim", f"d-a:{tenant_a}"),
        ("tenant_enter", str(tenant_b)),
        ("claim", f"d-b:{tenant_b}"),
    ]


@pytest.mark.asyncio
async def test_cross_tenant_outbox_ops_and_intent_guard_fail_closed():
    from app.services.ai_outbox_service import (
        claim_outbox_job,
        complete_outbox_job,
        fail_outbox_job,
        renew_outbox_lease,
    )

    executed_sql: list[str] = []

    async def _fail_closed_execute(stmt, params=None):
        sql = str(stmt)
        assert TENANT_PREDICATE in sql
        executed_sql.append(sql)
        res = MagicMock(rowcount=0)
        res.fetchone.return_value = None
        return res

    db = MagicMock()
    db.project_id = uuid4()
    db.execute = AsyncMock(side_effect=_fail_closed_execute)
    db.commit, db.rollback = AsyncMock(), AsyncMock()

    assert await claim_outbox_job(db, "dedup-other") == (False, None)
    assert await renew_outbox_lease(db, "dedup-other", 1) is False
    assert await complete_outbox_job(db, "dedup-other", fencing_token=1) is False
    assert await fail_outbox_job(db, "dedup-other", "err", fencing_token=1) is False

    claim_sql = executed_sql[0]
    assert "NOT EXISTS (SELECT 1 FROM public.ai_dispatch_intents i" in claim_sql
    assert "i.project_id = o.project_id" in claim_sql
