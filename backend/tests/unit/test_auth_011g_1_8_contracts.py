"""Mocked/offline INVOKING fence contract tests for AUTH-011G.1.8."""
from __future__ import annotations

import os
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


def _make_mock_db(rowcount: int = 1, scalar_result=None, exec_err: Exception | None = None):
    db = MagicMock()
    db.commit, db.rollback, db.flush = AsyncMock(), AsyncMock(), AsyncMock()
    res = MagicMock(rowcount=rowcount)
    res.scalar_one_or_none.return_value = scalar_result
    db.execute = AsyncMock(side_effect=exec_err) if exec_err else AsyncMock(return_value=res)
    return db


def _make_runtime(pid, mid, lease_tok="lease-tok", send_tok="send-tok"):
    from app.core.context import TenantContext
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime
    rt = CanonicalAIRuntime(_make_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))
    rt._active_send_token = send_tok
    rt.bind_dispatch_lease(mid, lease_tok)
    return rt


def _nested_cm():
    @asynccontextmanager
    async def _cm():
        yield
    return _cm()


@pytest.mark.asyncio
async def test_mark_invoking_return_values_flush_and_error_propagation():
    from app.domains.ai.dispatch.repository import DispatchIntentRepository

    db_ok = _make_mock_db(rowcount=1)
    assert await DispatchIntentRepository(db_ok).mark_invoking("msg:1", "lease-tok") is True
    db_ok.execute.assert_awaited_once()
    db_ok.flush.assert_awaited_once()
    db_ok.commit.assert_not_called()

    db_miss = _make_mock_db(rowcount=0)
    assert await DispatchIntentRepository(db_miss).mark_invoking("msg:1", "lease-tok") is False
    db_miss.flush.assert_not_called()

    for blank in ("", "   "):
        db_blank = _make_mock_db(rowcount=1)
        assert await DispatchIntentRepository(db_blank).mark_invoking("msg:1", blank) is False
        db_blank.execute.assert_not_called()
        db_blank.flush.assert_not_called()

    db_err = _make_mock_db(exec_err=RuntimeError("db_connection_lost"))
    with pytest.raises(RuntimeError, match="db_connection_lost"):
        await DispatchIntentRepository(db_err).mark_invoking("msg:1", "lease-tok")


@pytest.mark.asyncio
async def test_mark_invoking_compiled_sql_where_enforces_full_cas_fence():
    from sqlalchemy.dialects import postgresql
    from app.domains.ai.dispatch.repository import DispatchIntentRepository

    captured = []
    db = _make_mock_db(rowcount=1)
    db.execute = AsyncMock(side_effect=lambda stmt, *a, **kw: (captured.append(stmt), MagicMock(rowcount=1))[1])
    assert await DispatchIntentRepository(db).mark_invoking("msg:42", "lease-xyz") is True

    stmt = captured[0]
    compiled = stmt.compile(dialect=postgresql.dialect())
    sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    set_clause, where_clause = sql.split(" WHERE ", 1)

    assert "dispatch_phase='INVOKING'" in set_clause and compiled.params["dispatch_phase"] == "INVOKING"
    for pred in (
        "intent_id = 'msg:42'", "status = 'DISPATCHING'", "dispatch_phase = 'CLAIMING'",
        "lease_token = 'lease-xyz'", "lease_expires_at IS NOT NULL", "lease_expires_at >",
    ):
        assert pred in where_clause


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["expired_lease", "stale_token", "wrong_status", "missing_row"])
async def test_runtime_aborts_and_rolls_back_when_mark_invoking_returns_false(scenario: str):
    from app.domains.ai.orchestrator import AIOrchestrator

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    for method in ("_send_message", "_send_whatsapp_media"):
        rt, token_db, mock_super = _make_runtime(pid, mid), _make_mock_db(), AsyncMock(return_value={"status": "success"})

        @asynccontextmanager
        async def _tdb(_pid):
            yield token_db

        with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb), \
             patch("app.domains.ai.service_live_runtime.ConversationControlService.validate_and_consume_token", AsyncMock(return_value=(True, "authorized"))), \
             patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=False)) as m_inv, \
             patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
             patch.object(AIOrchestrator, method, mock_super):
            res = await (rt._send_message(cid, "hi", "whatsapp") if method == "_send_message" else rt._send_whatsapp_media(cid, "https://x/a.png", "image", pid))

        assert res["status"] == "aborted" and res["reason"] == "invoking_fence_failed", scenario
        m_inv.assert_awaited_once_with(f"msg:{mid}"[:64], "lease-tok")
        token_db.rollback.assert_awaited_once()
        token_db.commit.assert_not_called()
        mock_super.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_propagates_mark_invoking_db_exception_without_calling_transport():
    from app.domains.ai.orchestrator import AIOrchestrator

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    for method in ("_send_message", "_send_whatsapp_media"):
        rt, token_db, exited, mock_super = _make_runtime(pid, mid), _make_mock_db(), [], AsyncMock(return_value={"status": "success"})

        @asynccontextmanager
        async def _tdb(_pid):
            try:
                yield token_db
            except BaseException as exc:
                exited.append(type(exc).__name__)
                raise

        with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb), \
             patch("app.domains.ai.service_live_runtime.ConversationControlService.validate_and_consume_token", AsyncMock(return_value=(True, "authorized"))), \
             patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(side_effect=RuntimeError("db_timeout"))), \
             patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
             patch.object(AIOrchestrator, method, mock_super):
            with pytest.raises(RuntimeError, match="db_timeout"):
                await (rt._send_message(cid, "hi", "whatsapp") if method == "_send_message" else rt._send_whatsapp_media(cid, "https://x/a.png", "image", pid))

        assert exited == ["RuntimeError"]
        token_db.commit.assert_not_called()
        mock_super.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_commits_and_exits_token_session_before_transport():
    from app.domains.ai.orchestrator import AIOrchestrator

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    for method in ("_send_message", "_send_whatsapp_media"):
        rt, events, token_db = _make_runtime(pid, mid), [], _make_mock_db()
        token_db.commit = AsyncMock(side_effect=lambda: events.append("token_db_commit"))

        @asynccontextmanager
        async def _tdb(_pid):
            events.append("session_enter")
            try:
                yield token_db
            finally:
                events.append("session_exit")

        async def _validate(*_a, **_kw):
            events.append("validate_token")
            return True, "authorized"

        async def _mark_inv(*_a, **_kw):
            events.append("mark_invoking")
            return True

        async def _super_send(*_a, **_kw):
            events.append(f"super{method}")
            return {"status": "success", "message_id": "pm-1"}

        with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb), \
             patch("app.domains.ai.service_live_runtime.ConversationControlService.validate_and_consume_token", side_effect=_validate), \
             patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", side_effect=_mark_inv), \
             patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
             patch.object(AIOrchestrator, method, side_effect=_super_send):
            res = await (rt._send_message(cid, "hi", "whatsapp") if method == "_send_message" else rt._send_whatsapp_media(cid, "https://x/a.png", "image", pid))

        assert res["status"] == "success"
        assert events == ["session_enter", "validate_token", "mark_invoking", "token_db_commit", "session_exit", f"super{method}"]


@pytest.mark.asyncio
async def test_consumed_token_not_replayable_after_failed_mark_invoking_and_uncertain_fencing_intact():
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.services.dispatch_recovery import finalize_runtime_dispatch

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    rt, token_db = _make_runtime(pid, mid, send_tok=tok), _make_mock_db()
    token_db.begin_nested = MagicMock(side_effect=lambda: _nested_cm())
    token_db.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(
        id=cid, ai_enabled=True, extra_data={"takeover_version": 1, "consumed_tokens": []}
    )

    @asynccontextmanager
    async def _tdb(_pid):
        yield token_db

    mock_super = AsyncMock(return_value={"status": "error", "message": "Request timed out"})
    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb), \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=False)), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch.object(AIOrchestrator, "_send_message", mock_super):
        first = await rt._send_message(cid, "hi", "whatsapp")
        replay = await rt._send_message(cid, "hi", "whatsapp")

    assert first["status"] == "aborted" and first["reason"] == "invoking_fence_failed"
    assert replay["status"] == "aborted" and replay["reason"] == "token_already_consumed"
    mock_super.assert_not_called()

    rt2 = _make_runtime(pid, mid)
    with patch.object(rt2, "_authorize_outbound_send", AsyncMock(return_value=(True, "authorized"))), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch.object(AIOrchestrator, "_send_message", mock_super):
        uncertain_res = await rt2._send_message(cid, "hi", "whatsapp")
    assert uncertain_res == {"status": "uncertain", "reason": "Request timed out"}

    fdb = _make_mock_db()
    with patch("app.services.dispatch_recovery.DispatchIntentRepository.update_status", AsyncMock()) as m_upd, \
         patch("app.services.dispatch_recovery.fail_outbox_job", AsyncMock()) as m_fail:
        outcome = await finalize_runtime_dispatch(fdb, mid, f"msg:{mid}", 7, "lease-tok", uncertain_res, AsyncMock())
    assert outcome == "uncertain"
    m_upd.assert_awaited_once_with(f"msg:{mid}"[:64], "lease-tok", DispatchIntentStatus.UNCERTAIN, error_details="Request timed out")
    m_fail.assert_awaited_once_with(fdb, f"msg:{mid}", "Request timed out", retryable=False, fencing_token=7)
