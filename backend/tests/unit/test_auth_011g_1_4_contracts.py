"""Offline contract & regression tests for AUTH-011G.1.4."""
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
    # Keep token and session tests independent of the quota ledger.
    class _Meter:
        token = None
        owner = None

        async def reserve(self):
            pass

        async def settle(self, _state):
            pass

    monkeypatch.setattr("app.services.subscription_service.SubscriptionService.meter", lambda *_args: _Meter())
    yield
    service_control._CONSUMED_TOKENS.clear()
    get_settings.cache_clear()


def _make_mock_db(execute_side_effect=None, scalar_result=None, dirty=None, new=None, spec=None):
    db = MagicMock(spec=spec) if spec is not None else MagicMock()
    db._session = db
    db.in_transaction, db.dirty, db.new, db.deleted = MagicMock(return_value=True), set(dirty or ()), set(new or ()), set()
    db.add, db.flush, db.commit, db.refresh, db.rollback = MagicMock(), AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()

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


@pytest.mark.asyncio
async def test_runtime_send_message_and_media_isolate_shared_session_on_allow_and_deny():
    from app.core.context import TenantContext
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime

    pid, cid = uuid4(), uuid4()
    shared_db = _make_mock_db()
    rt = CanonicalAIRuntime(shared_db, context=TenantContext(project_id=pid, roles=["system"]))
    rt.bind_dispatch_lease(uuid4(), "lease-allow", require_lease=True)
    rt._turn_set("takeover_version", "_turn_takeover_version", 1)

    rt._turn_set("send_token", "_active_send_token", ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1))
    token_db_ok = _make_mock_db(scalar_result=_customer(cid, ai_enabled=True, human_takeover=False, version=1))
    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _cm_factory(token_db_ok)), \
         patch.object(AIOrchestrator, "_send_message", new_callable=AsyncMock, return_value={"status": "sent"}) as sup_msg, \
         patch.object(AIOrchestrator, "_send_whatsapp_media", new_callable=AsyncMock, return_value={"status": "sent"}) as sup_med:
        res_msg = await rt._send_message(cid, "hello", "whatsapp", project_id=pid)
        res_med = await rt._send_whatsapp_media(cid, "https://x.test/a.jpg", "image", project_id=pid, caption="")
    assert res_msg == {"status": "sent"} and res_med == {"status": "sent"} and token_db_ok.commit.await_count == 4
    sup_msg.assert_awaited_once() and sup_med.assert_awaited_once()
    assert shared_db.commit.call_count == 0 and shared_db.rollback.call_count == 0

    rt.bind_dispatch_lease(uuid4(), "lease-deny", require_lease=True)
    rt._turn_set("takeover_version", "_turn_takeover_version", 1)
    rt._turn_set("send_token", "_active_send_token", ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1))
    token_db_deny = _make_mock_db(scalar_result=_customer(cid, ai_enabled=False, human_takeover=True, version=1))
    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _cm_factory(token_db_deny)), \
         patch.object(AIOrchestrator, "_send_message", new_callable=AsyncMock) as sup_msg_d, \
         patch.object(AIOrchestrator, "_send_whatsapp_media", new_callable=AsyncMock) as sup_med_d:
        deny_msg = await rt._send_message(cid, "hello", "whatsapp", project_id=pid)
        rt._turn_set("media_aborted", "_media_dispatch_aborted", False)
        deny_med = await rt._send_whatsapp_media(cid, "https://x.test/a.jpg", "image", project_id=pid, caption="")
    assert deny_msg["status"] == "aborted" and deny_med["status"] == "aborted" and token_db_deny.rollback.await_count == 2
    sup_msg_d.assert_not_called() and sup_med_d.assert_not_called()
    assert shared_db.commit.call_count == 0 and shared_db.rollback.call_count == 0


@pytest.mark.asyncio
async def test_validate_and_consume_token_dirty_and_none_sessions():
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.domains.ai.conversation.service_control import ConversationControlService

    pid, cid = uuid4(), uuid4()
    for kwargs in ({"dirty": {object()}}, {"new": {object()}}):
        shared_db, isolated_db = _make_mock_db(spec=AsyncSession, **kwargs), _make_mock_db(scalar_result=_customer(cid))
        tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
        with patch("app.domains.ai.conversation.service_control.tenant_database_session", _cm_factory(isolated_db)):
            assert await ConversationControlService.validate_and_consume_token(shared_db, tok, pid, cid) == (True, "authorized")
        isolated_db.commit.assert_awaited_once()
        assert shared_db.commit.call_count == 0 and shared_db.rollback.call_count == 0

    none_db = _make_mock_db(scalar_result=_customer(cid))
    tok_none = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    with patch("app.domains.ai.conversation.service_control.tenant_database_session", _cm_factory(none_db)):
        assert await ConversationControlService.validate_and_consume_token(None, tok_none, pid, cid) == (True, "authorized")
    none_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_lock_released_and_committed_before_provider_http_call():
    from app.core.context import TenantContext
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime

    pid, cid = uuid4(), uuid4()
    for method_name in ("_send_message", "_send_whatsapp_media"):
        events: list[str] = []
        token_db = _make_mock_db(scalar_result=_customer(cid))
        token_db.commit = AsyncMock(side_effect=lambda ev=events: ev.append("token_db.commit"))
        rt = CanonicalAIRuntime(_make_mock_db(), context=TenantContext(project_id=pid, roles=["system"]))
        rt.bind_dispatch_lease(uuid4(), f"lease-{method_name}", require_lease=True)
        rt._turn_set("send_token", "_active_send_token", ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1))

        async def _provider_call(*_args, ev=events, **_kwargs):
            ev.append("provider_http_call")
            return {"status": "sent"}

        with patch("app.domains.ai.service_live_runtime.tenant_database_session", _cm_factory(token_db, events)), \
             patch.object(AIOrchestrator, method_name, side_effect=_provider_call):
            if method_name == "_send_message":
                await rt._send_message(cid, "hi", "whatsapp", project_id=pid)
            else:
                await rt._send_whatsapp_media(cid, "https://x.test/a.jpg", "image", project_id=pid, caption="")
        assert events == ["session.__aenter__", "token_db.commit", "token_db.commit", "session.__aexit__", "provider_http_call"]


@pytest.mark.asyncio
async def test_durable_replay_protection_after_local_cache_clear():
    from app.domains.ai.conversation import service_control
    from app.domains.ai.conversation.service_control import ConversationControlService

    pid, cid = uuid4(), uuid4()
    tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    assert await ConversationControlService.validate_and_consume_token(_make_mock_db(scalar_result=_customer(cid)), tok, pid, cid) == (True, "authorized")

    service_control._CONSUMED_TOKENS.clear()
    cust_a = _customer(cid)
    async def _dup_exec(stmt, *args, **kwargs):
        if "ai_consumed_tokens" in str(stmt):
            raise RuntimeError('duplicate key value violates unique constraint "ai_consumed_tokens_pkey"')
        res = MagicMock(rowcount=1)
        res.scalar_one_or_none.return_value = cust_a
        return res

    db_dup = _make_mock_db(execute_side_effect=_dup_exec)
    assert await ConversationControlService.validate_and_consume_token(db_dup, tok, pid, cid) == (False, "token_already_consumed")
    db_dup.rollback.assert_awaited_once()

    service_control._CONSUMED_TOKENS.clear()
    db_extra = _make_mock_db(scalar_result=_customer(cid, consumed=[_token_id(tok)]))
    assert await ConversationControlService.validate_and_consume_token(db_extra, tok, pid, cid) == (False, "token_already_consumed")
    db_extra.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_workers_same_token_only_one_succeeds():
    from app.domains.ai.conversation.service_control import ConversationControlService

    pid, cid = uuid4(), uuid4()
    tok = ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1)
    seen_tids, lock, barrier = set(), asyncio.Lock(), asyncio.Barrier(2)

    def _worker_db():
        async def _exec(stmt, params=None, **_kwargs):
            if "ai_consumed_tokens" in str(stmt):
                await barrier.wait()
                async with lock:
                    if params["tid"] in seen_tids:
                        raise RuntimeError("duplicate key value violates unique constraint")
                    seen_tids.add(params["tid"])
            res = MagicMock(rowcount=1)
            res.scalar_one_or_none.return_value = _customer(cid)
            return res
        return _make_mock_db(execute_side_effect=_exec)

    r1, r2 = await asyncio.gather(
        ConversationControlService.validate_and_consume_token(_worker_db(), tok, pid, cid),
        ConversationControlService.validate_and_consume_token(_worker_db(), tok, pid, cid),
    )
    assert sorted([r1, r2]) == [(False, "token_already_consumed"), (True, "authorized")]


def test_consumed_tokens_cache_is_bounded_and_evicts_oldest():
    from app.domains.ai.conversation import service_control

    cap = service_control._MAX_LOCAL_CONSUMED_TOKENS
    for i in range(cap + 5):
        service_control._mark_local_consumed(f"tok-{i}")
    assert len(service_control._CONSUMED_TOKENS) == cap
    assert all(f"tok-{old}" not in service_control._CONSUMED_TOKENS for old in range(5))
    assert "tok-5" in service_control._CONSUMED_TOKENS and f"tok-{cap + 4}" in service_control._CONSUMED_TOKENS


@pytest.mark.asyncio
async def test_provider_failure_after_token_consumption_blocks_replay_and_leaves_shared_db_untouched():
    from app.core.context import TenantContext
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime

    pid, cid = uuid4(), uuid4()
    shared_db, token_db = _make_mock_db(), _make_mock_db(scalar_result=_customer(cid))
    rt = CanonicalAIRuntime(shared_db, context=TenantContext(project_id=pid, roles=["system"]))
    rt.bind_dispatch_lease(uuid4(), "lease-fail", require_lease=True)
    rt._turn_set("send_token", "_active_send_token", ConversationControlService.issue_ai_send_token(pid, cid, "whatsapp", 1))

    with patch("app.domains.ai.service_live_runtime.tenant_database_session", _cm_factory(token_db)), \
         patch.object(AIOrchestrator, "_send_message", new_callable=AsyncMock, side_effect=RuntimeError("meta_http_502")) as sup_msg:
        with pytest.raises(RuntimeError, match="meta_http_502"):
            await rt._send_message(cid, "hello", "whatsapp", project_id=pid)
        retry = await rt._send_message(cid, "hello", "whatsapp", project_id=pid)

    assert token_db.commit.await_count == 2
    sup_msg.assert_awaited_once()
    assert retry["status"] == "aborted" and retry["reason"] == "token_already_consumed"
    assert shared_db.commit.call_count == 0 and shared_db.rollback.call_count == 0
