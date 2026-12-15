"""Mocked/offline contract tests for AUTH-011G.1.6 (Uncertainty, Fencing, Runtime URL Fail-Closed)."""
from __future__ import annotations

import asyncio, os
from contextlib import asynccontextmanager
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
    class _Meter:
        token = None
        owner = None
        async def reserve(self): pass
        async def settle(self, _state): pass
    monkeypatch.setattr("app.services.subscription_service.SubscriptionService.meter", lambda *_args: _Meter())
    yield
    get_settings.cache_clear()


def _make_mock_db(rowcount: int = 1, scalar_result=None, fetchone_val=None):
    db = MagicMock()
    db.commit, db.rollback, db.flush = AsyncMock(), AsyncMock(), AsyncMock()
    res = MagicMock(rowcount=rowcount)
    res.scalar_one_or_none.return_value = scalar_result
    res.fetchone.return_value = fetchone_val
    db.execute = AsyncMock(return_value=res)
    return db


def _cm(db):
    @asynccontextmanager
    async def _ctx(*_a, **_kw):
        yield db
    return _ctx


# --- 1. Definite Rejection vs Ambiguous / Uncertain Outcome (mocked/offline) ---
@pytest.mark.asyncio
async def test_runtime_send_classifies_pre_http_error_vs_uncertain():
    from app.core.context import TenantContext
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime

    pid, cid = uuid4(), uuid4()
    rt = CanonicalAIRuntime(_make_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))
    rt._active_send_token = "tok"

    with patch.object(rt, "_authorize_outbound_send", AsyncMock(return_value=(True, "authorized"))), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m):
        for pre_err in ("No client for channel", "Customer not found"):
            rt.bind_dispatch_lease(uuid4(), "lease-pre", require_lease=True)
            with patch.object(AIOrchestrator, "_send_message", AsyncMock(return_value={"status": "error", "message": pre_err})), \
                 patch.object(AIOrchestrator, "_send_whatsapp_media", AsyncMock(return_value={"status": "error", "message": pre_err})):
                assert (await rt._send_message(cid, "hi", "whatsapp"))["status"] == "error"
                assert (await rt._send_whatsapp_media(cid, "https://x/a.png", "image", pid))["status"] == "error"

        for amb_err in ("Request timed out", "Lost HTTP response", "DB commit failed after HTTP send"):
            rt.bind_dispatch_lease(uuid4(), "lease-amb", require_lease=True)
            with patch.object(AIOrchestrator, "_send_message", AsyncMock(return_value={"status": "error", "message": amb_err})), \
                 patch.object(AIOrchestrator, "_send_whatsapp_media", AsyncMock(return_value={"status": "error", "message": amb_err})):
                r_msg = await rt._send_message(cid, "hi", "whatsapp")
                r_med = await rt._send_whatsapp_media(cid, "https://x/a.png", "image", pid)
                assert r_msg == {"status": "uncertain", "reason": amb_err}
                assert r_med == {"status": "uncertain", "reason": amb_err}


@pytest.mark.asyncio
async def test_poll_and_dispatch_outbox_batch_uncertain_fences_intent_and_outbox():
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.services.dispatch_recovery import poll_and_dispatch_outbox_batch

    pid, mid, cid = uuid4(), uuid4(), uuid4()
    job = {"project_id": pid, "message_id": mid, "dedup_key": f"msg:{mid}"}
    msg = SimpleNamespace(id=mid, project_id=pid, customer_id=cid, content="hi", platform="whatsapp", external_id="ext", attachments=None, content_type="text")
    sdb, tdb = _make_mock_db(), _make_mock_db(scalar_result=msg)
    rt_inst = SimpleNamespace(initialize_integrations=AsyncMock(), process_customer_message=AsyncMock(return_value={"status": "uncertain", "reason": "provider_timeout"}))

    with patch("app.services.dispatch_recovery.scheduler_discovery_session", _cm(sdb)), \
         patch("app.services.dispatch_recovery.discover_and_throttle_outbox_jobs", AsyncMock(return_value=[job])), \
         patch("app.services.dispatch_recovery.tenant_database_session", _cm(tdb)), \
         patch("app.services.dispatch_recovery.claim_outbox_job", AsyncMock(return_value=(True, 7))), \
         patch("app.services.dispatch_recovery.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-1"))), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime", return_value=rt_inst), \
         patch("app.services.dispatch_recovery.DispatchIntentRepository.update_status", AsyncMock()) as mock_upd, \
         patch("app.services.dispatch_recovery.fail_outbox_job", AsyncMock()) as mock_fail, \
         patch("app.services.dispatch_recovery.complete_outbox_job", AsyncMock()) as mock_comp, \
         patch("app.services.dispatch_bridge.record_ai_failure_safely", AsyncMock()) as mock_rec:
        summary = await poll_and_dispatch_outbox_batch()

    assert summary == {"discovered": 1, "dispatched": 0, "failed": 1}
    mock_upd.assert_awaited_once_with(f"msg:{mid}"[:64], "lease-1", DispatchIntentStatus.UNCERTAIN, error_details="provider_timeout")
    mock_fail.assert_awaited_once_with(tdb, job["dedup_key"], "provider_timeout", retryable=False, fencing_token=7)
    assert mock_comp.await_count == 0 and mock_rec.await_count == 0


# --- 2. Durable Attempt Boundary & Outbox/Intent Fencing (mocked/offline) ---
@pytest.mark.asyncio
async def test_dispatch_intent_repository_claim_lease_and_mark_invoking_sql():
    from sqlalchemy.dialects import postgresql
    from app.domains.ai.dispatch.repository import DispatchIntentRepository

    captured = []
    db = _make_mock_db(rowcount=1)
    async def _exec(stmt, *a, **kw):
        captured.append(stmt)
        res = MagicMock(rowcount=1)
        res.scalar_one_or_none.return_value = SimpleNamespace(intent_id="msg:1")
        return res
    db.execute = AsyncMock(side_effect=_exec)
    repo = DispatchIntentRepository(db)

    ok, _ = await repo.claim_lease("msg:1", uuid4(), 1, "w1")
    assert ok is True
    claim_sql = str(captured[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "dispatch_phase='CLAIMING'" in claim_sql
    assert "ai_dispatch_intents.dispatch_phase = 'CLAIMING'" in claim_sql
    assert "lease_expires_at <=" in claim_sql

    captured.clear()
    assert await repo.mark_invoking("msg:1", "lease-tok") is True
    inv_sql = str(captured[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "dispatch_phase='INVOKING'" in inv_sql
    assert "status = 'DISPATCHING'" in inv_sql and "dispatch_phase = 'CLAIMING'" in inv_sql
    assert "lease_token = 'lease-tok'" in inv_sql and "lease_expires_at IS NOT NULL" in inv_sql
    assert await repo.mark_invoking("msg:1", "") is False

    db_miss = _make_mock_db(rowcount=0)
    assert await DispatchIntentRepository(db_miss).mark_invoking("msg:1", "wrong-tok") is False


@pytest.mark.asyncio
async def test_claim_outbox_job_sql_has_not_exists_guard_for_fenced_and_active_intents():
    from app.services.ai_outbox_service import claim_outbox_job

    db = _make_mock_db(fetchone_val=(3,))
    claimed, gen = await claim_outbox_job(db, "dedup-1")
    assert (claimed, gen) == (True, 3)
    sql = str(db.execute.call_args.args[0].text)
    assert "NOT EXISTS" in sql and "public.ai_dispatch_intents" in sql
    for token in ("UNCERTAIN", "PROVIDER_ACCEPTED", "DELIVERY_CONFIRMED", "i.status = 'DISPATCHING'", "i.dispatch_phase = 'INVOKING'"):
        assert token in sql
    assert "'HTTP_STARTED'" not in sql


@pytest.mark.asyncio
async def test_authorize_ai_dispatch_fences_terminal_uncertain_stale_http_and_none_lease():
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    dkey = f"msg:{mid}"

    async def _run(intent_obj, bridge_ret="tok"):
        db = _make_mock_db()
        repo = SimpleNamespace(get_by_intent_id=AsyncMock(return_value=intent_obj), update_status=AsyncMock())
        with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=False)), \
             patch("app.services.takeover_guard.DispatchIntentRepository", return_value=repo), \
             patch("app.services.takeover_guard.complete_outbox_job", AsyncMock()) as m_comp, \
             patch("app.services.takeover_guard.fail_outbox_job", AsyncMock()) as m_fail, \
             patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock(return_value=bridge_ret)):
            res = await authorize_ai_dispatch(db, pid, cid, mid, dkey)
        return res, db, repo, m_comp, m_fail

    res, db, _, _, m_fail = await _run(SimpleNamespace(intent_id=dkey, status="UNCERTAIN"))
    assert res == (False, None) and db.commit.await_count == 1
    m_fail.assert_awaited_once_with(db, dkey, "intent_fenced:UNCERTAIN", retryable=False, auto_commit=False)

    for st in ("PROVIDER_ACCEPTED", "DELIVERY_CONFIRMED"):
        res, _, _, m_comp, _ = await _run(SimpleNamespace(intent_id=dkey, status=st))
        assert res == (False, None) and m_comp.await_count == 1

    stale_http = SimpleNamespace(intent_id=dkey, status="DISPATCHING", dispatch_phase="INVOKING", lease_token="old-tok", is_lease_active=lambda: False)
    res, db, repo, _, m_fail = await _run(stale_http)
    assert res == (False, None) and db.commit.await_count == 1
    repo.update_status.assert_awaited_once_with(dkey, "old-tok", DispatchIntentStatus.UNCERTAIN, error_details="intent_fenced:stale_invoking")
    m_fail.assert_awaited_once_with(db, dkey, "intent_fenced:stale_invoking", retryable=False, auto_commit=False)

    res, _, _, _, _ = await _run(SimpleNamespace(intent_id=dkey, status="AUTHORIZED", dispatch_phase=None, attempt_count=0, max_attempts=3, is_lease_active=lambda: False), bridge_ret=None)
    assert res == (False, None)


@pytest.mark.asyncio
async def test_concurrent_recovery_identity_stability_takeover_and_tenant_mismatch():
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.services.dispatch_bridge import build_intent_id
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, other_pid, cid, mid = uuid4(), uuid4(), uuid4(), uuid4()
    dkey = f"msg:{mid}"
    assert build_intent_id(mid) == build_intent_id(str(mid)) == dkey[:64]

    tok1 = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    tok2 = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    assert tok1 != tok2 and build_intent_id(mid) == dkey[:64]

    uncertain_repo = SimpleNamespace(get_by_intent_id=AsyncMock(return_value=SimpleNamespace(intent_id=dkey, status="UNCERTAIN")))
    with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=False)), \
         patch("app.services.takeover_guard.DispatchIntentRepository", return_value=uncertain_repo), \
         patch("app.services.takeover_guard.fail_outbox_job", AsyncMock()), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock()) as m_bridge:
        r1, r2 = await asyncio.gather(
            authorize_ai_dispatch(_make_mock_db(), pid, cid, mid, dkey, "w1"),
            authorize_ai_dispatch(_make_mock_db(), pid, cid, mid, dkey, "w2"),
        )
    assert r1 == (False, None) and r2 == (False, None) and m_bridge.await_count == 0

    with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=True)):
        assert await authorize_ai_dispatch(_make_mock_db(), pid, cid, mid, dkey) == (False, None)

    ok_t, reason_t = await ConversationControlService.validate_and_consume_token(_make_mock_db(), tok1, other_pid, cid, owns_session=True)
    assert ok_t is False and reason_t == "tenant_or_customer_mismatch"


# --- 3. Runtime URL Fail-Closed (runtime_url_resolver.py, mocked/offline) ---
def test_resolve_runtime_database_url_rejects_malformed_and_privileged_without_leaking_secrets():
    from app.core.runtime_url_resolver import resolve_runtime_database_url

    secret, host = "Sup3rS3cr3tPass!", "db.internal.secret"
    bad_urls = [
        f"automio_app:{secret}@{host}:5432/app",
        f"postgresql+asyncpg://automio_app:{secret}@/app",
        f"postgresql+asyncpg://:{secret}@{host}:5432/app",
        f"postgresql+asyncpg://automio_app:{secret}@[invalid/app",
        f"postgresql+asyncpg://postgres:{secret}@{host}:5432/app",
        f"postgresql+asyncpg://supabase_admin:{secret}@{host}:5432/app",
    ]
    for bad in bad_urls:
        settings = SimpleNamespace(ENVIRONMENT="production", is_production=True, APP_DATABASE_URL=bad)
        with pytest.raises(RuntimeError) as exc_info:
            resolve_runtime_database_url(settings, is_test_active=False)
        msg = str(exc_info.value)
        assert secret not in msg and host not in msg and bad not in msg


def test_resolve_runtime_database_url_accepts_valid_automio_app_url():
    from app.core.runtime_url_resolver import resolve_runtime_database_url

    valid = "postgresql+asyncpg://automio_app:mockpass@db.internal:5432/aisales"
    for env in ("staging", "production"):
        settings = SimpleNamespace(ENVIRONMENT=env, is_production=(env == "production"), APP_DATABASE_URL=valid)
        assert resolve_runtime_database_url(settings, is_test_active=False) == valid
