"""Mocked/offline outbound fence & runtime context isolation tests for AUTH-011G.1.9."""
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
    class _Meter:
        token = None
        owner = None
        async def reserve(self): pass
        async def settle(self, _state): pass
    monkeypatch.setattr("app.services.subscription_service.SubscriptionService.meter", lambda *_args: _Meter())
    monkeypatch.setattr("app.services.beta_quota.bind_worker_billing_owner", AsyncMock())
    yield
    get_settings.cache_clear()


def _make_mock_db(scalar_result=None):
    db = MagicMock()
    db.commit, db.rollback, db.flush = AsyncMock(), AsyncMock(), AsyncMock()
    res = MagicMock(rowcount=1)
    res.scalar_one_or_none.return_value = scalar_result
    db.execute = AsyncMock(return_value=res)
    nested = MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False))
    db.begin_nested = MagicMock(return_value=nested)
    return db


def _tdb_cm(db):
    @asynccontextmanager
    async def _cm(_pid):
        yield db
    return _cm


def _make_rt(pid, mid=None, lease="lease-tok", *, require_lease=True, send_tok="send-tok"):
    from app.core.context import TenantContext
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime
    rt = CanonicalAIRuntime(_make_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))
    rt._active_send_token = send_tok
    if mid is not None or lease is not None or require_lease:
        rt.bind_dispatch_lease(mid, lease, require_lease=require_lease)
    return rt


def test_process_incoming_message_outbox_lease_and_abort():
    from app.workers.tasks.ai_tasks import process_incoming_message

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    msg = SimpleNamespace(
        id=mid, project_id=pid, customer_id=cid, provider="whatsapp",
        external_id="ext-1", content="hello", content_type="text", platform="whatsapp", attachments=None,
    )
    db, m_fin, m_bridge = _make_mock_db(scalar_result=msg), AsyncMock(return_value="completed"), AsyncMock()
    rt = MagicMock(initialize_integrations=AsyncMock(), bind_dispatch_lease=MagicMock(), process_customer_message=AsyncMock(return_value={"status": "success"}))
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(db)), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 11))), \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-1"))) as m_auth, \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime", return_value=rt), \
         patch("app.services.dispatch_recovery.finalize_runtime_dispatch", m_fin), \
         patch("app.services.dispatch_bridge.bridge_complete_intent", m_bridge):
        out = process_incoming_message(str(mid), str(pid))
    assert out == {"status": "success"}
    m_auth.assert_awaited_once_with(db, pid, cid, mid, f"{pid}:whatsapp:ext-1", worker_id="celery_ai_task")
    rt.bind_dispatch_lease.assert_called_once_with(mid, "lease-1", require_lease=True)
    m_fin.assert_awaited_once_with(db, mid, f"{pid}:whatsapp:ext-1", 11, "lease-1", {"status": "success"}, m_bridge)

    rt_abort, m_fin_abort = MagicMock(), AsyncMock()
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(db)), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 12))), \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(False, None))), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime", return_value=rt_abort), \
         patch("app.services.dispatch_recovery.finalize_runtime_dispatch", m_fin_abort):
        assert process_incoming_message(str(mid), str(pid)) is None
    rt_abort.bind_dispatch_lease.assert_not_called()
    m_fin_abort.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_mid,bad_lease", [(True, None), (True, "   "), (False, "lease-tok")])
async def test_missing_lease_or_message_id_when_required_fails_closed(bad_mid: bool, bad_lease: str | None):
    from app.domains.ai.orchestrator import AIOrchestrator

    pid, cid = uuid4(), uuid4()
    rt = _make_rt(pid, uuid4() if bad_mid else None, bad_lease, require_lease=True)
    token_db, mock_super = _make_mock_db(), AsyncMock(return_value={"status": "success"})
    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb_cm(token_db)), \
         patch("app.domains.ai.service_live_runtime.ConversationControlService.validate_and_consume_token", AsyncMock()) as m_val, \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch.object(AIOrchestrator, "_send_message", mock_super):
        res = await rt._send_message(cid, "hi", "whatsapp")
    assert res["status"] == "aborted" and res["reason"] == "missing_dispatch_lease"
    token_db.rollback.assert_awaited_once()
    token_db.commit.assert_not_called()
    m_val.assert_not_called()
    mock_super.assert_not_called()


@pytest.mark.asyncio
async def test_failed_mark_invoking_cas_aborts_transport():
    from app.domains.ai.orchestrator import AIOrchestrator

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    rt, token_db, mock_super = _make_rt(pid, mid), _make_mock_db(), AsyncMock(return_value={"status": "success"})
    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb_cm(token_db)), \
         patch("app.domains.ai.service_live_runtime.ConversationControlService.validate_and_consume_token", AsyncMock(return_value=(True, "ok"))), \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=False)), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch.object(AIOrchestrator, "_send_message", mock_super):
        res = await rt._send_message(cid, "hi", "whatsapp")
    assert res["status"] == "aborted" and res["reason"] == "invoking_fence_failed"
    token_db.rollback.assert_awaited_once()
    token_db.commit.assert_not_called()
    mock_super.assert_not_called()


@pytest.mark.asyncio
async def test_existing_message_id_skips_ai_token_and_lease_gate():
    from app.domains.ai.orchestrator import AIOrchestrator

    pid, cid, existing_mid = uuid4(), uuid4(), uuid4()
    rt = _make_rt(pid, None, None, require_lease=True, send_tok=None)
    mock_super = AsyncMock(return_value={"status": "success", "message_id": str(existing_mid)})
    with patch.object(rt, "_authorize_outbound_send", AsyncMock()) as m_auth, \
         patch.object(AIOrchestrator, "_send_message", mock_super):
        res = await rt._send_message(cid, "human agent reply", "whatsapp", existing_message_id=existing_mid)
    assert res["status"] == "success"
    m_auth.assert_not_called()
    mock_super.assert_awaited_once()
    assert mock_super.call_args.kwargs["existing_message_id"] == existing_mid


def test_auto_respond_enforces_tenant_customer_takeover_and_single_use_token():
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.workers.tasks.ai_tasks import auto_respond_to_customer

    pid, cid = uuid4(), uuid4()
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(_make_mock_db())), \
         patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=None)), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock()) as m_ctrl:
        assert auto_respond_to_customer(str(cid), str(pid), {"message": "hi"}) is None
    m_ctrl.assert_not_called()

    cust = SimpleNamespace(id=cid, ai_enabled=True, extra_data={"takeover_version": 2, "consumed_tokens": []})
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(_make_mock_db())), \
         patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=cust)), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": False, "takeover_version": 2})), \
         patch.object(AIOrchestrator, "_send_message", AsyncMock()) as m_send_off:
        assert auto_respond_to_customer(str(cid), str(pid), {"message": "hi"})["status"] == "ai_disabled"
    m_send_off.assert_not_called()

    db_ok, mock_super = _make_mock_db(scalar_result=cust), AsyncMock(return_value={"status": "success"})
    with patch("app.workers.tasks.ai_tasks.tenant_database_session", _tdb_cm(db_ok)), \
         patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=cust)), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "takeover_version": 2})), \
         patch("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock()), \
         patch("app.services.dispatch_bridge.bridge_create_intent", AsyncMock()), \
         patch("app.services.ai_outbox_service.claim_outbox_job", AsyncMock(return_value=(True, 1))), \
         patch("app.services.takeover_guard.authorize_ai_dispatch", AsyncMock(return_value=(True, "lease-tok"))), \
         patch("app.services.dispatch_recovery.finalize_runtime_dispatch", AsyncMock()), \
         patch("app.domains.ai.service_live_runtime.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.ai.service_live_runtime.tenant_database_session", _tdb_cm(db_ok)), \
         patch("app.domains.ai.rag.evidence_gate.EvidenceSufficiencyGate.verify_post_generation", side_effect=lambda m, *a, **kw: m), \
         patch("app.domains.ai.conversation.service_control.ConversationControlService.validate_and_consume_token", AsyncMock(return_value=(True, "authorized"))) as m_val, \
         patch("app.domains.ai.dispatch.repository.DispatchIntentRepository.mark_invoking", AsyncMock(return_value=True)) as m_inv, \
         patch.object(AIOrchestrator, "_send_message", mock_super):
        res_ok = auto_respond_to_customer(str(cid), str(pid), {"message": "welcome", "channel": "whatsapp"})
    assert res_ok == {"status": "success"}
    m_val.assert_awaited_once()
    assert m_val.call_args.kwargs["owns_session"] is True
    m_inv.assert_awaited_once()
    mock_super.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_process_customer_message_isolates_turn_context():
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import _TURN_CTX

    pid, cid_a, cid_b, mid_a, mid_b = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    rt, seen, ready = _make_rt(pid, lease=None, require_lease=False, send_tok=None), {}, asyncio.Event()

    async def _ctrl(_db, _pid, cid):
        return {"ai_enabled": True, "takeover_version": 3 if cid == cid_a else 9}

    async def _super_proc(self, *, customer_id, **_kw):
        lbl = "a" if customer_id == cid_a else "b"
        if lbl == "a":
            self._classify_send_result({"status": "error", "message": "timeout-a"})
            await ready.wait()
        else:
            ready.set()
            await asyncio.sleep(0)
        ctx = _TURN_CTX.get()
        seen[lbl] = {
            "tok": self._turn_get("send_token", "_active_send_token"), "tv": self._turn_get("takeover_version", "_turn_takeover_version"),
            "out": self._turn_get("last_outcome", "_last_send_outcome"), "mid": ctx["message_id"], "lease": ctx["lease_token"],
        }
        return {"status": "success", "who": lbl}

    async def _run_one(cid, mid, lease, msg):
        rt.bind_dispatch_lease(mid, lease, require_lease=True)
        return await rt.process_customer_message(cid, msg, "whatsapp")

    with patch("app.domains.ai.service_live_runtime.ConversationControlService.get_control_state", side_effect=_ctrl), \
         patch("app.domains.ai.guardrails.injection_detector.PromptInjectionDetector.scan", return_value=SimpleNamespace(is_injection=False)), \
         patch("app.domains.ai.service_live_runtime.PersonaService.get_active_persona", AsyncMock(return_value=None)), \
         patch.object(AIOrchestrator, "process_customer_message", _super_proc):
        task_a = asyncio.create_task(_run_one(cid_a, mid_a, "lease-a", "hi a"))
        await asyncio.sleep(0)
        task_b = asyncio.create_task(_run_one(cid_b, mid_b, "lease-b", "hi b"))
        res_a, res_b = await asyncio.gather(task_a, task_b)

    assert res_a == {"status": "uncertain", "reason": "timeout-a"} and res_b == {"status": "success", "who": "b"}
    assert seen["a"]["tv"] == 3 and seen["a"]["mid"] == mid_a and seen["a"]["lease"] == "lease-a"
    assert seen["b"]["tv"] == 9 and seen["b"]["mid"] == mid_b and seen["b"]["lease"] == "lease-b"
    assert seen["a"]["tok"] != seen["b"]["tok"] and seen["b"]["out"] is None and _TURN_CTX.get() is None


@pytest.mark.asyncio
async def test_exception_in_process_customer_message_cleans_up_context():
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import _TURN_CTX

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    rt = _make_rt(pid, mid, "lease-err", require_lease=True, send_tok=None)

    async def _boom(self, **_kw):
        self._classify_send_result({"status": "error", "message": "gateway_reset"})
        raise RuntimeError("boom")

    with patch("app.domains.ai.service_live_runtime.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "takeover_version": 4})), \
         patch("app.domains.ai.guardrails.injection_detector.PromptInjectionDetector.scan", return_value=SimpleNamespace(is_injection=False)), \
         patch("app.domains.ai.service_live_runtime.PersonaService.get_active_persona", AsyncMock(return_value=None)), \
         patch.object(AIOrchestrator, "process_customer_message", _boom):
        with pytest.raises(RuntimeError, match="boom"):
            await rt.process_customer_message(cid, "hi", "whatsapp")

    assert rt._active_message_id is None and rt._active_lease_token is None
    assert rt._active_lease_required is False and rt._active_send_token is None
    assert rt._last_send_outcome is None and _TURN_CTX.get() is None
