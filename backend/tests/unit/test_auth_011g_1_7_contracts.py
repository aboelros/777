"""Mocked/offline state compatibility contract tests for AUTH-011G.1.7."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

MOCK_DB_URL = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
PILOT_CHK_DISPATCH_PHASE = frozenset({
    "PREPARING",
    "CLAIMING",
    "INVOKING",
    "COMPLETED",
    "UNKNOWN",
    "FAILED",
    "AUTHORIZED",
})
FORBIDDEN_DISPATCH_PHASES = frozenset({"CLAIMED", "HTTP_STARTED"})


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


def _make_mock_db(rowcount: int = 1, scalar_result=None, fetchone_val=None):
    db = MagicMock()
    db.add = MagicMock()
    db.commit, db.rollback, db.flush = AsyncMock(), AsyncMock(), AsyncMock()
    res = MagicMock(rowcount=rowcount)
    res.scalar_one_or_none.return_value = scalar_result
    res.fetchone.return_value = fetchone_val
    db.execute = AsyncMock(return_value=res)
    return db


def _compile_pg(stmt):
    from sqlalchemy.dialects import postgresql

    compiled = stmt.compile(dialect=postgresql.dialect())
    literal_sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    return compiled.params, literal_sql


def test_dispatch_phase_enum_matches_pilot_chk_dispatch_phase():
    from app.domains.ai.dispatch.models import AIDispatchIntent, DispatchPhase

    enum_values = {member.value for member in DispatchPhase}
    assert enum_values == PILOT_CHK_DISPATCH_PHASE
    assert enum_values.isdisjoint(FORBIDDEN_DISPATCH_PHASES)
    assert AIDispatchIntent.__table__.c.dispatch_phase.default.arg == DispatchPhase.AUTHORIZED.value


@pytest.mark.asyncio
async def test_repository_sql_bound_dispatch_phases_match_pilot_allowlist():
    from app.domains.ai.dispatch.repository import DispatchIntentRepository
    from app.domains.ai.dispatch.schemas import DispatchIntentCreate

    captured = []
    db = _make_mock_db(rowcount=1)

    async def _exec(stmt, *a, **kw):
        captured.append(stmt)
        res = MagicMock(rowcount=1)
        res.scalar_one_or_none.return_value = SimpleNamespace(intent_id="msg:1")
        return res

    db.execute = AsyncMock(side_effect=_exec)
    repo = DispatchIntentRepository(db)
    pid, cid = uuid4(), uuid4()

    # 1. create_intent -> AUTHORIZED
    intent = await repo.create_intent(
        DispatchIntentCreate(
            intent_id="msg:1", token_id="tok:1", project_id=pid, customer_id=cid,
            channel="whatsapp", takeover_version=1, payload_hash="h" * 64, idempotency_key="msg:1",
        )
    )
    assert intent.dispatch_phase == "AUTHORIZED"
    assert intent.dispatch_phase in PILOT_CHK_DISPATCH_PHASE

    # 2. claim_lease -> CLAIMING write + CLAIMING reclaim predicate, delivery_status='CLAIMED'
    captured.clear()
    ok, _ = await repo.claim_lease("msg:1", cid, 1, "w1")
    assert ok is True
    params, sql = _compile_pg(captured[0])
    assert params["dispatch_phase"] == "CLAIMING"
    assert params["delivery_status"] == "CLAIMED"
    assert "dispatch_phase='CLAIMING'" in sql
    assert "ai_dispatch_intents.dispatch_phase = 'CLAIMING'" in sql
    assert "delivery_status='CLAIMED'" in sql

    # 3. mark_invoking -> CLAIMING predicate -> INVOKING write
    captured.clear()
    assert await repo.mark_invoking("msg:1", "lease-tok") is True
    params, sql = _compile_pg(captured[0])
    assert params["dispatch_phase"] == "INVOKING"
    assert "dispatch_phase='INVOKING'" in sql
    assert "dispatch_phase = 'CLAIMING'" in sql
    assert "lease_expires_at IS NOT NULL" in sql
    assert "lease_expires_at >" in sql

    # 4. complete_intent -> COMPLETED
    captured.clear()
    await repo.complete_intent("msg:1", "lease-tok", provider_message_id="pm-1")
    params, sql = _compile_pg(captured[0])
    assert params["dispatch_phase"] == "COMPLETED"
    assert "dispatch_phase='COMPLETED'" in sql

    # 5. execute_branch_7_cas -> INVOKING/UNKNOWN predicate -> COMPLETED write
    captured.clear()
    await repo.execute_branch_7_cas("msg:1", pid, "inv-1", "pm-2", datetime.now(timezone.utc), "lease-tok")
    params, sql = _compile_pg(captured[0])
    assert params["dispatch_phase"] == "COMPLETED"
    pred_phases = {
        item
        for k, v in params.items()
        if k.startswith("dispatch_phase_") and v is not None
        for item in (v if isinstance(v, (list, tuple, set)) else [v])
    }
    assert pred_phases == {"INVOKING", "UNKNOWN"}
    assert "dispatch_phase='COMPLETED'" in sql
    assert "dispatch_phase IN ('INVOKING', 'UNKNOWN')" in sql

    # All phase params across all compiled statements are in allowlist and never forbidden
    assert pred_phases | {"AUTHORIZED", "CLAIMING", "INVOKING", "COMPLETED"} <= PILOT_CHK_DISPATCH_PHASE
    for bad in FORBIDDEN_DISPATCH_PHASES:
        assert f"dispatch_phase='{bad}'" not in sql
        assert f"dispatch_phase = '{bad}'" not in sql


@pytest.mark.asyncio
async def test_claim_outbox_job_sql_fences_invoking_and_terminal_without_http_started():
    from app.services.ai_outbox_service import claim_outbox_job

    db = _make_mock_db(fetchone_val=(5,))
    claimed, gen = await claim_outbox_job(db, "dedup-1")
    assert (claimed, gen) == (True, 5)

    stmt, bind_params = db.execute.call_args.args[0], db.execute.call_args.args[1]
    sql = str(stmt.text)
    assert bind_params["dkey"] == "dedup-1"
    assert "NOT EXISTS" in sql and "public.ai_dispatch_intents" in sql
    assert "i.status = 'DISPATCHING' AND i.dispatch_phase = 'INVOKING'" in sql
    assert "'HTTP_STARTED'" not in sql
    assert "PROVIDER_ACCEPTED" in sql and "DELIVERY_CONFIRMED" in sql


@pytest.mark.asyncio
async def test_authorize_ai_dispatch_reclaims_claiming_and_fences_invoking_and_terminal():
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    dkey = f"msg:{mid}"

    async def _run(intent_obj, bridge_ret="new-lease-tok"):
        db = _make_mock_db()
        repo = SimpleNamespace(get_by_intent_id=AsyncMock(return_value=intent_obj), update_status=AsyncMock())
        with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=False)), \
             patch("app.services.takeover_guard.DispatchIntentRepository", return_value=repo), \
             patch("app.services.takeover_guard.complete_outbox_job", AsyncMock()) as m_comp, \
             patch("app.services.takeover_guard.fail_outbox_job", AsyncMock()) as m_fail, \
             patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock(return_value=bridge_ret)) as m_bridge:
            res = await authorize_ai_dispatch(db, pid, cid, mid, dkey)
        return res, db, repo, m_comp, m_fail, m_bridge

    # Expired DISPATCHING with dispatch_phase='CLAIMING' is reclaimable when takeover inactive
    stale_claiming = SimpleNamespace(
        intent_id=dkey, status="DISPATCHING", dispatch_phase="CLAIMING",
        lease_token="old-tok", is_lease_active=lambda: False,
    )
    res, db, repo, m_comp, m_fail, m_bridge = await _run(stale_claiming, bridge_ret="reclaimed-tok")
    assert res == (True, "reclaimed-tok")
    assert db.commit.await_count == 1
    assert m_bridge.await_count == 1
    assert repo.update_status.await_count == 0
    assert m_fail.await_count == 0 and m_comp.await_count == 0

    # Expired DISPATCHING with dispatch_phase='INVOKING' is fenced -> UNCERTAIN + non-retryable fail
    stale_invoking = SimpleNamespace(
        intent_id=dkey, status="DISPATCHING", dispatch_phase="INVOKING",
        lease_token="old-tok", is_lease_active=lambda: False,
    )
    res, db, repo, _, m_fail, m_bridge = await _run(stale_invoking)
    assert res == (False, None)
    assert db.commit.await_count == 1
    assert m_bridge.await_count == 0
    repo.update_status.assert_awaited_once_with(
        dkey, "old-tok", DispatchIntentStatus.UNCERTAIN, error_details="intent_fenced:stale_invoking"
    )
    m_fail.assert_awaited_once_with(db, dkey, "intent_fenced:stale_invoking", retryable=False, auto_commit=False)

    # PROVIDER_ACCEPTED and DELIVERY_CONFIRMED remain fenced
    for terminal_status in ("PROVIDER_ACCEPTED", "DELIVERY_CONFIRMED"):
        res, _, _, m_comp, m_fail, m_bridge = await _run(SimpleNamespace(intent_id=dkey, status=terminal_status))
        assert res == (False, None)
        assert m_comp.await_count == 1
        assert m_fail.await_count == 0 and m_bridge.await_count == 0
