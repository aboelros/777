"""Mocked/offline outbox terminalization, context isolation & manual outbound tests (AUTH-011G.1.10)."""
from __future__ import annotations

import asyncio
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
    # Historical transport tests use mock sessions without a tenant transaction
    # or subscription ledger. Quota enforcement has separate focused coverage.
    monkeypatch.setattr("app.services.beta_quota.bind_worker_billing_owner", AsyncMock())

    class _Meter:
        token = None
        owner = None

        async def reserve(self):
            pass

        async def settle(self, _state):
            pass

    monkeypatch.setattr("app.services.subscription_service.SubscriptionService.meter", lambda *_args: _Meter())
    yield
    get_settings.cache_clear()


def _make_mock_db(scalar_result=None):
    db = MagicMock()
    db.commit, db.rollback, db.flush, db.refresh = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    res = MagicMock(rowcount=1)
    res.scalar_one_or_none.return_value = scalar_result
    db.execute = AsyncMock(return_value=res)
    db.begin_nested = MagicMock(return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False)))
    return db


def _tdb_cm(db):
    @asynccontextmanager
    async def _cm(_pid):
        yield db
    return _cm


@pytest.mark.asyncio
@pytest.mark.parametrize("status_val", ["PROVIDER_ACCEPTED", "UNCERTAIN"])
async def test_authorize_ai_dispatch_terminalizes_accepted_and_uncertain(status_val: str):
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, cid, mid, db = uuid4(), uuid4(), uuid4(), _make_mock_db()
    intent = SimpleNamespace(status=status_val, dispatch_phase="COMPLETED", is_lease_active=lambda: False)
    with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=False)), \
         patch("app.services.takeover_guard.DispatchIntentRepository.get_by_intent_id", AsyncMock(return_value=intent)), \
         patch("app.services.takeover_guard.complete_outbox_job", AsyncMock()) as m_comp, \
         patch("app.services.takeover_guard.fail_outbox_job", AsyncMock()) as m_fail, \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock()) as m_claim:
        ok, tok = await authorize_ai_dispatch(db, pid, cid, mid, "dedup-1")
    assert (ok, tok) == (False, None)
    m_claim.assert_not_called()
    if status_val == "PROVIDER_ACCEPTED":
        m_comp.assert_awaited_once_with(db, "dedup-1"); m_fail.assert_not_called()
    else:
        m_comp.assert_not_called()
        m_fail.assert_awaited_once_with(db, "dedup-1", "intent_fenced:UNCERTAIN", retryable=False, auto_commit=False)
        db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_authorize_ai_dispatch_takeover_suppresses_outbox_and_intent():
    from app.domains.ai.dispatch.models import DispatchIntentStatus
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    db = _make_mock_db(scalar_result=SimpleNamespace(id=cid, ai_enabled=False, extra_data={"human_takeover": True}))
    intent = SimpleNamespace(intent_id=f"msg:{mid}"[:64], status="AUTHORIZED", lease_token=None)
    repo = MagicMock(get_by_intent_id=AsyncMock(return_value=intent), transition_status=AsyncMock())
    with patch("app.services.takeover_guard.fail_outbox_job", AsyncMock()) as m_fail, \
         patch("app.services.takeover_guard.DispatchIntentRepository", return_value=repo), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock()) as m_claim:
        assert await authorize_ai_dispatch(db, pid, cid, mid, "dedup-takeover") == (False, None)
    m_fail.assert_awaited_once_with(db, "dedup-takeover", "human_takeover_active", retryable=False, auto_commit=False)
    repo.transition_status.assert_awaited_once_with(
        intent.intent_id, DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED, reason="human_takeover_active"
    )
    db.commit.assert_awaited_once()
    m_claim.assert_not_called()


@pytest.mark.asyncio
async def test_authorize_ai_dispatch_missing_intent_and_active_lease():
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    db_missing = _make_mock_db()
    with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=False)), \
         patch("app.services.takeover_guard.DispatchIntentRepository.get_by_intent_id", AsyncMock(return_value=None)), \
         patch("app.services.takeover_guard.fail_outbox_job", AsyncMock()) as m_fail, \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock()) as m_claim:
        assert await authorize_ai_dispatch(db_missing, pid, cid, mid, "dedup-miss") == (False, None)
    m_fail.assert_awaited_once_with(db_missing, "dedup-miss", "missing_dispatch_intent", retryable=False, auto_commit=False)
    db_missing.commit.assert_awaited_once(); m_claim.assert_not_called()

    db_active = _make_mock_db()
    active_intent = SimpleNamespace(status="DISPATCHING", dispatch_phase="CLAIMING", is_lease_active=lambda: True)
    with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=False)), \
         patch("app.services.takeover_guard.DispatchIntentRepository.get_by_intent_id", AsyncMock(return_value=active_intent)), \
         patch("app.services.takeover_guard.fail_outbox_job", AsyncMock()) as m_fail_act, \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock()) as m_claim_act:
        assert await authorize_ai_dispatch(db_active, pid, cid, mid, "dedup-act") == (False, None)
    m_fail_act.assert_awaited_once_with(db_active, "dedup-act", "dispatch_lease_active", retryable=True, auto_commit=False)
    db_active.commit.assert_awaited_once(); m_claim_act.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("attempts,max_attempts,exp_reason,exp_retry", [
    (3, 3, "max_attempts_exhausted", False),
    (1, 3, "dispatch_lease_unavailable", True),
])
async def test_authorize_ai_dispatch_failed_cas_terminalization(attempts: int, max_attempts: int, exp_reason: str, exp_retry: bool):
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, cid, mid, db = uuid4(), uuid4(), uuid4(), _make_mock_db()
    intent = SimpleNamespace(status="AUTHORIZED", dispatch_phase="AUTHORIZED", attempt_count=attempts, max_attempts=max_attempts, is_lease_active=lambda: False)
    with patch("app.services.takeover_guard.abort_if_takeover_active", AsyncMock(return_value=False)), \
         patch("app.services.takeover_guard.DispatchIntentRepository.get_by_intent_id", AsyncMock(return_value=intent)), \
         patch("app.services.dispatch_bridge.bridge_claim_lease", AsyncMock(return_value=None)), \
         patch("app.services.takeover_guard.fail_outbox_job", AsyncMock()) as m_fail:
        assert await authorize_ai_dispatch(db, pid, cid, mid, "dedup-cas") == (False, None)
    m_fail.assert_awaited_once_with(db, "dedup-cas", exp_reason, retryable=exp_retry, auto_commit=False)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_bind_yield_and_process_isolates_turn_context():
    from app.core.context import TenantContext
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime, _TURN_CTX

    pid, cid_a, cid_b, mid_a, mid_b = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    rt = CanonicalAIRuntime(_make_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))
    seen, gate = {}, asyncio.Event()

    async def _super_proc(self, *, customer_id, **_kw):
        lbl = "a" if customer_id == cid_a else "b"
        if lbl == "a":
            self._classify_send_result({"status": "error", "message": "timeout-a"})
            await gate.wait()
        else:
            gate.set()
            await asyncio.sleep(0)
        ctx = _TURN_CTX.get()
        seen[lbl] = {"mid": ctx["message_id"], "lease": ctx["lease_token"], "out": self._turn_get("last_outcome", "_last_send_outcome")}
        return {"status": "success", "who": lbl}

    async def _run_one(cid, mid, lease, msg):
        rt.bind_dispatch_lease(mid, lease, require_lease=True)
        await asyncio.sleep(0)
        return await rt.process_customer_message(cid, msg, "whatsapp")

    with patch("app.domains.ai.service_live_runtime.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "takeover_version": 2})), \
         patch("app.domains.ai.guardrails.injection_detector.PromptInjectionDetector.scan", return_value=SimpleNamespace(is_injection=False)), \
         patch("app.domains.ai.service_live_runtime.PersonaService.get_active_persona", AsyncMock(return_value=None)), \
         patch.object(AIOrchestrator, "process_customer_message", _super_proc):
        res_a, res_b = await asyncio.gather(_run_one(cid_a, mid_a, "lease-a", "hi a"), _run_one(cid_b, mid_b, "lease-b", "hi b"))

    assert res_a == {"status": "uncertain", "reason": "timeout-a"} and res_b == {"status": "success", "who": "b"}
    assert seen["a"] == {"mid": mid_a, "lease": "lease-a", "out": {"status": "uncertain", "reason": "timeout-a"}}
    assert seen["b"] == {"mid": mid_b, "lease": "lease-b", "out": None}
    assert _TURN_CTX.get() is None and rt._active_message_id is None and rt._last_send_outcome is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_cls", [RuntimeError, asyncio.CancelledError])
async def test_exception_and_cancellation_clean_up_turn_ctx(exc_cls):
    from app.core.context import TenantContext
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime, _TURN_CTX

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    rt = CanonicalAIRuntime(_make_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))

    async def _boom(self, **_kw):
        self._classify_send_result({"status": "error", "message": "reset"})
        raise exc_cls("aborted")

    with patch("app.domains.ai.service_live_runtime.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "takeover_version": 1})), \
         patch("app.domains.ai.guardrails.injection_detector.PromptInjectionDetector.scan", return_value=SimpleNamespace(is_injection=False)), \
         patch("app.domains.ai.service_live_runtime.PersonaService.get_active_persona", AsyncMock(return_value=None)), \
         patch.object(AIOrchestrator, "process_customer_message", _boom):
        with pytest.raises(exc_cls):
            await rt.process_customer_message(cid, "hi", "whatsapp", dispatch_message_id=mid, dispatch_lease_token="lease-x", require_lease=True)
    assert _TURN_CTX.get() is None and rt._active_message_id is None and rt._active_lease_token is None and rt._last_send_outcome is None


@pytest.mark.asyncio
async def test_sequential_smart_tracker_send_message_on_reused_runtime():
    from app.core.context import TenantContext
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime

    pid, cid1, cid2 = uuid4(), uuid4(), uuid4()
    rt = CanonicalAIRuntime(_make_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))
    token_db, outcomes = _make_mock_db(), [{"status": "error", "message": "gateway_timeout"}, {"status": "success", "id": "ext-2"}]

    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb_cm(token_db)), \
         patch("app.domains.ai.service_live_runtime.ConversationControlService.validate_and_consume_token", AsyncMock(return_value=(True, "ok"))) as m_val, \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=True)), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch.object(AIOrchestrator, "_send_message", AsyncMock(side_effect=outcomes)) as m_super:
        rt.bind_dispatch_lease(uuid4(), "lease-1", require_lease=True)
        rt._turn_set("send_token", "_active_send_token", "tok-1")
        r1 = await rt._send_message(cid1, "nudge 1", "whatsapp")
        rt.bind_dispatch_lease(uuid4(), "lease-2", require_lease=True)
        rt._turn_set("send_token", "_active_send_token", "tok-2")
        r2 = await rt._send_message(cid2, "nudge 2", "whatsapp")
        rt.clear_turn_context()

    assert r1 == {"status": "uncertain", "reason": "gateway_timeout"} and r2 == {"status": "success", "id": "ext-2"}
    assert m_super.await_count == 2 and [c.kwargs["token_str"] for c in m_val.await_args_list] == ["tok-1", "tok-2"]


@pytest.mark.asyncio
async def test_manual_outbound_cross_tenant_404_and_authorized_send_failure():
    from fastapi import HTTPException
    from app.core.context import TenantContext
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.integrations.models import IntegrationProvider
    from app.domains.messages.schemas import MessageSend
    from app.domains.messages.service import MessageService

    pid, uid, cid, msg_id = uuid4(), uuid4(), uuid4(), uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    db = _make_mock_db()
    db.refresh = AsyncMock(side_effect=lambda obj: setattr(obj, "id", msg_id))
    uow = MagicMock(session=db, commit=AsyncMock(), __aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
    uow.__aenter__.return_value = uow
    payload = MessageSend(recipient={"profile_id": str(cid)}, content="hello", provider=IntegrationProvider.WHATSAPP)

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=None)), \
         patch.object(AIOrchestrator, "_send_message", AsyncMock()) as m_transport:
        with pytest.raises(HTTPException) as exc:
            await MessageService(uow).send_message(ctx, payload)
    assert exc.value.status_code == 404
    m_transport.assert_not_called()

    async def _fake_fail(*args, **kwargs):
        return True

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()) as m_takeover, \
         patch("app.domains.messages.service.MessageRepository.add"), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": msg_id, "fencing_token": 1, "dispatch_id": f"disp:{pid}:{msg_id}", "lease_expires_at_ms": 1700000060000}, None))) as m_claim, \
         patch("app.services.message_dispatch_protocol.fenced_fail_message_dispatch", AsyncMock(side_effect=_fake_fail)) as m_fail, \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch.object(AIOrchestrator, "_send_message", AsyncMock(return_value={"status": "error", "message": "provider_500"})) as m_send:
        msg = await MessageService(uow).send_message(ctx, payload)
    m_takeover.assert_awaited_once_with(session=db, project_id=pid, customer_id=cid, preserve_ownership=True)
    m_claim.assert_awaited_once()
    m_fail.assert_awaited_once()
    m_send.assert_awaited_once()
    assert m_send.call_args.kwargs["existing_message_id"] == msg_id
    assert m_send.call_args.kwargs["dispatch_id"] == f"disp:{pid}:{msg_id}"
    assert m_send.call_args.kwargs["fencing_token"] == 1
    assert m_fail.await_args.kwargs["is_uncertain"] is True
    assert msg.status == "uncertain"
