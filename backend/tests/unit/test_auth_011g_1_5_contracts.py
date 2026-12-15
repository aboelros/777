"""Mocked/offline contract tests for AUTH-011G.1.5 (Session Isolation, Role Selection, Token Replay, Delivery Retry)."""
from __future__ import annotations

import asyncio, base64, json, os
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
    from app.domains.ai.conversation import service_control
    get_settings.cache_clear()
    service_control._CONSUMED_TOKENS.clear()
    class _Meter:
        token = None
        owner = None
        async def reserve(self): pass
        async def settle(self, _state): pass
    monkeypatch.setattr("app.services.subscription_service.SubscriptionService.meter", lambda *_args: _Meter())
    yield
    service_control._CONSUMED_TOKENS.clear()
    get_settings.cache_clear()


def _make_mock_db(execute_side_effect=None, scalar_result=None, spec=None):
    db = MagicMock(spec=spec) if spec is not None else MagicMock()
    db._session, db.dirty, db.new, db.deleted = db, set(), set(), set()
    db.add, db.flush, db.commit, db.rollback = MagicMock(), AsyncMock(), AsyncMock(), AsyncMock()
    @asynccontextmanager
    async def _nested():
        yield None
    db.begin_nested = _nested
    if execute_side_effect is not None:
        db.execute = AsyncMock(side_effect=execute_side_effect)
    else:
        res = MagicMock(rowcount=1)
        res.scalars.return_value.first.return_value = scalar_result
        res.scalar_one_or_none.return_value = scalar_result
        db.execute = AsyncMock(return_value=res)
    return db


def _customer(cid, ai_enabled=True, human_takeover=False, version=1, consumed=None):
    extra = {"human_takeover": human_takeover, "takeover_version": version}
    if consumed is not None:
        extra["consumed_tokens"] = list(consumed)
    return SimpleNamespace(id=cid, ai_enabled=ai_enabled, extra_data=extra)


def _cm_factory(db, events: list[str] | None = None):
    @asynccontextmanager
    async def _cm(_project_id):
        if events is not None:
            events.append("session.__aenter__")
        try:
            yield db
        finally:
            if events is not None:
                events.append("session.__aexit__")
    return _cm


def _token_id(token_str: str) -> str:
    return json.loads(base64.urlsafe_b64decode(token_str.encode("utf-8")).decode("utf-8"))["p"]["token_id"]


# --- 1. Session Isolation & Role Selection (mocked/offline) ---
@pytest.mark.asyncio
async def test_session_isolation_delegates_for_async_and_tenant_sessions_even_with_clean_orm_sets():
    """Real AsyncSession/TenantSession with empty dirty/new (e.g. raw SQL pending) + owns_session=False must isolate."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.core.tenant_session import TenantSession
    from app.domains.ai.conversation.service_control import ConversationControlService

    pid, cid = uuid4(), uuid4()
    for sess_spec in (AsyncSession, TenantSession):
        caller_db, isolated_db = _make_mock_db(spec=sess_spec), _make_mock_db(scalar_result=_customer(cid))
        tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
        with patch("app.domains.ai.conversation.service_control.tenant_database_session", _cm_factory(isolated_db)):
            res = await ConversationControlService.validate_and_consume_token(caller_db, tok, pid, cid, owns_session=False)
        assert res == (True, "authorized") and isolated_db.commit.await_count == 1
        assert caller_db.commit.call_count == 0 and caller_db.rollback.call_count == 0


@pytest.mark.asyncio
async def test_authorize_outbound_send_passes_owns_session_true_and_closes_before_super_send():
    from app.core.context import TenantContext
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime

    pid, cid, events = uuid4(), uuid4(), []
    token_db = _make_mock_db(scalar_result=_customer(cid))
    token_db.commit = AsyncMock(side_effect=lambda: events.append("token_db.commit"))
    rt = CanonicalAIRuntime(_make_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))
    rt.bind_dispatch_lease(uuid4(), "lease-1", require_lease=True)
    rt._turn_set("send_token", "_active_send_token", ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1))

    async def _super_send(*_args, **_kwargs):
        events.append("super._send_message")
        return {"status": "sent"}

    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _cm_factory(token_db, events)), \
         patch.object(ConversationControlService, "validate_and_consume_token", wraps=ConversationControlService.validate_and_consume_token) as spy_val, \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=True)), \
         patch.object(AIOrchestrator, "_send_message", side_effect=_super_send):
        res = await rt._send_message(cid, "hello", "whatsapp", project_id=pid)
    rt.clear_turn_context()
    assert res == {"status": "sent"} and spy_val.call_args.kwargs["owns_session"] is True and spy_val.call_args.kwargs["session"] is token_db
    assert events == ["session.__aenter__", "token_db.commit", "token_db.commit", "session.__aexit__", "super._send_message"]


@pytest.mark.parametrize("role", ["postgres", "supabase_admin", "root", "admin"])
def test_resolve_runtime_database_url_rejects_privileged_roles_and_requires_app_url(role: str):
    from app.core.runtime_url_resolver import resolve_runtime_database_url

    for env in ("staging", "production"):
        with pytest.raises(RuntimeError, match="APP_DATABASE_URL"):
            resolve_runtime_database_url(SimpleNamespace(ENVIRONMENT=env, is_production=(env == "production"), APP_DATABASE_URL=""))
        bad_url = f"postgresql+asyncpg://{role}:pw@db.example.com:5432/app"
        with pytest.raises(RuntimeError, match="privileged database role"):
            resolve_runtime_database_url(SimpleNamespace(ENVIRONMENT=env, is_production=(env == "production"), APP_DATABASE_URL=bad_url))
    ok_url = "postgresql+asyncpg://automio_app:pw@db.example.com:5432/app"
    assert resolve_runtime_database_url(SimpleNamespace(ENVIRONMENT="production", is_production=True, APP_DATABASE_URL=ok_url)) == ok_url


@pytest.mark.asyncio
async def test_wrong_tenant_or_missing_customer_fails_closed():
    from app.domains.ai.conversation.service_control import ConversationControlService

    pid, other_pid, cid = uuid4(), uuid4(), uuid4()
    tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    assert await ConversationControlService.validate_and_consume_token(_make_mock_db(), tok, other_pid, cid) == (False, "tenant_or_customer_mismatch")
    assert await ConversationControlService.validate_and_consume_token(_make_mock_db(), tok, pid, uuid4()) == (False, "tenant_or_customer_mismatch")
    missing_db = _make_mock_db(scalar_result=None)
    assert await ConversationControlService.validate_and_consume_token(missing_db, tok, pid, cid) == (False, "customer_not_found")
    missing_db.rollback.assert_awaited_once()


# --- 2. Token Replay (mocked/offline) ---
@pytest.mark.asyncio
async def test_concurrent_duplicate_consumption_hits_pk_and_denies_second_worker():
    from app.domains.ai.conversation.service_control import ConversationControlService

    pid, cid = uuid4(), uuid4()
    tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    seen, lock, barrier = set(), asyncio.Lock(), asyncio.Barrier(2)

    def _worker_db():
        async def _exec(stmt, params=None, **_kwargs):
            if "ai_consumed_tokens" in str(stmt):
                await barrier.wait()
                async with lock:
                    if params["tid"] in seen:
                        raise RuntimeError('duplicate key value violates unique constraint "ai_consumed_tokens_pkey"')
                    seen.add(params["tid"])
            res = MagicMock(rowcount=1)
            res.scalar_one_or_none.return_value = _customer(cid)
            return res
        return _make_mock_db(execute_side_effect=_exec)

    r1, r2 = await asyncio.gather(
        ConversationControlService.validate_and_consume_token(_worker_db(), tok, pid, cid),
        ConversationControlService.validate_and_consume_token(_worker_db(), tok, pid, cid),
    )
    assert sorted([r1, r2]) == [(False, "token_already_consumed"), (True, "authorized")]


@pytest.mark.asyncio
async def test_bounded_cache_eviction_and_restart_independence():
    from app.domains.ai.conversation import service_control
    from app.domains.ai.conversation.service_control import ConversationControlService

    cap = service_control._MAX_LOCAL_CONSUMED_TOKENS
    for i in range(cap + 3):
        service_control._mark_local_consumed(f"tok-{i}")
    assert len(service_control._CONSUMED_TOKENS) == cap
    assert "tok-0" not in service_control._CONSUMED_TOKENS and f"tok-{cap + 2}" in service_control._CONSUMED_TOKENS

    pid, cid = uuid4(), uuid4()
    tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    service_control._CONSUMED_TOKENS.clear()
    db_extra = _make_mock_db(scalar_result=_customer(cid, consumed=[_token_id(tok)]))
    assert await ConversationControlService.validate_and_consume_token(db_extra, tok, pid, cid) == (False, "token_already_consumed")


@pytest.mark.asyncio
async def test_token_replay_denied_after_provider_failure():
    from app.core.context import TenantContext
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime

    pid, cid = uuid4(), uuid4()
    rt = CanonicalAIRuntime(_make_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))
    rt.bind_dispatch_lease(uuid4(), "lease-1", require_lease=True)
    rt._turn_set("send_token", "_active_send_token", ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1))
    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _cm_factory(_make_mock_db(scalar_result=_customer(cid)))), \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=True)), \
         patch.object(AIOrchestrator, "_send_message", new_callable=AsyncMock, return_value={"status": "error"}):
        assert await rt._send_message(cid, "hi", "whatsapp", project_id=pid) == {"status": "uncertain", "reason": ""}
        retry = await rt._send_message(cid, "hi", "whatsapp", project_id=pid)
    rt.clear_turn_context()
    assert retry["status"] == "aborted" and retry["reason"] == "token_already_consumed"


# --- 3. Delivery Retry Contracts (mocked/offline) ---
@pytest.mark.asyncio
async def test_definite_provider_rejection_marks_retryable_and_mints_new_token():
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.services.dispatch_bridge import record_ai_failure_safely

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    fail_db = _make_mock_db()
    with patch("app.services.dispatch_bridge.tenant_database_session", _cm_factory(fail_db)), \
         patch("app.services.dispatch_bridge.fail_outbox_job", new_callable=AsyncMock, return_value=True) as mock_outbox, \
         patch("app.services.dispatch_bridge.DispatchIntentRepository") as mock_repo_cls:
        mock_repo = mock_repo_cls.return_value
        mock_repo.update_status = AsyncMock()
        await record_ai_failure_safely(str(pid), "dedup:1", 7, str(mid), "lease-1", RuntimeError("provider_error"), retryable=True)
    mock_outbox.assert_awaited_once_with(fail_db, "dedup:1", "provider_error", retryable=True, fencing_token=7)
    assert mock_repo.update_status.await_args.kwargs["new_status"] == DispatchIntentStatus.DELIVERY_FAILED
    fail_db.commit.assert_awaited_once()
    t1, t2 = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1), ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    assert _token_id(t1) != _token_id(t2)


@pytest.mark.asyncio
async def test_ambiguous_outcome_reconciliation_moves_stale_dispatching_to_uncertain_with_stable_identity():
    """Timeout/crash post-HTTP: record_ai_failure_safely marks RETRYABLE/DELIVERY_FAILED when reached,
    while OrphanReconciliationService moves stale DISPATCHING intent (unverifiable provider) to UNCERTAIN."""
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.domains.ai.dispatch.reconciliation import OrphanReconciliationService
    from app.domains.ai.dispatch.schemas import ProviderVerificationStatus
    from app.services.dispatch_bridge import build_intent_id

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    assert build_intent_id(mid) == build_intent_id(str(mid)) == f"msg:{mid}"[:64]
    intent = SimpleNamespace(
        intent_id=build_intent_id(mid), project_id=pid, customer_id=cid, channel="whatsapp",
        status=DispatchIntentStatus.DISPATCHING.value, delivery_status="CLAIMED", dispatch_phase="INVOKING",
        provider_message_id=None, last_invocation_id="inv-1", lease_token="lease-1",
        takeover_version=1, idempotency_key="dedup:stable-1",
    )
    svc = OrphanReconciliationService(_make_mock_db(scalar_result=_customer(cid)), provider_checker=AsyncMock(return_value=ProviderVerificationStatus(is_unverifiable=True)))
    svc.repository.update_status = AsyncMock()
    decision = await svc.reconcile_intent(intent)
    assert decision.new_status == DispatchIntentStatus.UNCERTAIN.value
    assert svc.repository.update_status.await_args.kwargs["new_status"] == DispatchIntentStatus.UNCERTAIN
