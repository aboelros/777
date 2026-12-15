"""AUTH-017.9 regression tests for MessageService.send_message transaction-local tenant context lifecycle.

Uses a deterministic transaction-local GUC & RLS session simulator (not live PostgreSQL)
to verify set_config(..., true), commit/rollback clearing, rebinding after uow.commit(),
fail-closed missing/cross-tenant context, and intact dispatch fencing/idempotency.
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from app.core.context import TenantContext
from app.core.uow import UnitOfWork
from app.domains.integrations.models import IntegrationProvider
from app.domains.messages.schemas import MessageSend
from app.domains.messages.service import MessageService
from app.services.message_dispatch_protocol import (
    atomic_claim_message_dispatch,
    build_dispatch_id,
    fenced_complete_message_dispatch,
)


class _SimulatedRLSSession:
    """Simulates PostgreSQL transaction-local set_config('app.current_project_id', ..., true) + RLS."""

    def __init__(self):
        self.current_project_id: str | None = None
        self.in_transaction: bool = False
        self.tx_aborted: bool = False
        self.guc_history: list[tuple[str, str | None]] = []
        self.rows: dict[str, dict] = {}
        self.pending_inserts: list[dict] = []

    def add(self, obj):
        self.in_transaction = True
        self.pending_inserts.append(obj)

    async def flush(self):
        pass

    async def refresh(self, obj):
        if self.tx_aborted:
            raise RuntimeError("InFailedSQLTransactionError: current transaction is aborted")
        self.in_transaction = True
        # Under RLS, refresh (SELECT) requires active app.current_project_id matching obj.project_id
        self.guc_history.append(("refresh", self.current_project_id))
        if self.current_project_id != str(obj.project_id):
            raise RuntimeError("RLS denied refresh: missing or mismatched app.current_project_id")

    async def commit(self):
        if self.tx_aborted:
            raise RuntimeError("InFailedSQLTransactionError: current transaction is aborted")
        for obj in self.pending_inserts:
            self.rows[str(obj.id)] = {
                "id": obj.id,
                "project_id": obj.project_id,
                "direction": "OUTBOUND",
                "status": obj.status,
                "sender": obj.sender,
                "recipient": obj.recipient,
                "content": obj.content,
                "platform": obj.platform,
                "provider": obj.provider,
                "extra_data": dict(getattr(obj, "extra_data", None) or {}),
            }
        self.pending_inserts.clear()
        self.guc_history.append(("commit_cleared", self.current_project_id))
        # PostgreSQL clears is_local=true GUCs on COMMIT
        self.current_project_id = None
        self.in_transaction = False

    async def rollback(self):
        self.pending_inserts.clear()
        self.guc_history.append(("rollback_cleared", self.current_project_id))
        # PostgreSQL clears is_local=true GUCs on ROLLBACK
        self.current_project_id = None
        self.in_transaction = False
        self.tx_aborted = False

    async def scalar(self, statement, params=None):
        if "SELECT owner_id FROM projects" in str(statement):
            assert str(params["p"]) == self.current_project_id
            return uuid4()
        assert "clock_timestamp()" in str(statement)
        from datetime import datetime, timezone
        return datetime.now(timezone.utc)

    async def execute(self, statement, params=None):
        if self.tx_aborted:
            raise RuntimeError("InFailedSQLTransactionError: current transaction is aborted")
        self.in_transaction = True
        sql = str(statement)
        params = params or {}
        if "FROM subscriptions" in sql:
            assert self.current_project_id
            result = MagicMock()
            result.mappings.return_value.one_or_none.return_value = {
                "status": "ACTIVE", "expires_at": None, "extra_data": {}
            }
            return result
        if "set_config('app.current_project_id'" in sql:
            self.current_project_id = str(params["pid"])
            self.guc_history.append(("set_config", self.current_project_id))
            return MagicMock(fetchone=lambda: (self.current_project_id,))

        if "SELECT status, direction, sender, extra_data" in sql and "FROM public.messages" in sql:
            mid = str(params.get("mid"))
            pid = str(params.get("pid"))
            row = self.rows.get(mid)
            if not row or self.current_project_id != str(row["project_id"]) or str(row["project_id"]) != pid:
                return MagicMock(fetchone=lambda: None)
            return MagicMock(
                fetchone=lambda: (row["status"], row["direction"], row["sender"], row["extra_data"])
            )

        if "UPDATE public.messages" in sql and "RETURNING" in sql:
            self.guc_history.append(("dispatch_sql", self.current_project_id))
            mid = str(params.get("mid"))
            pid = str(params.get("pid"))
            row = self.rows.get(mid)
            # Enforce RLS: row invisible unless app.current_project_id == row.project_id
            if not row or self.current_project_id != str(row["project_id"]) or str(row["project_id"]) != pid:
                return MagicMock(fetchone=lambda: None)
            if "status = 'sending'" in sql:
                if row["status"] != "queued":
                    return MagicMock(fetchone=lambda: None)
                row["status"] = "sending"
                token = int(row["extra_data"].get("fencing_token", 0)) + 1
                row["extra_data"]["fencing_token"] = token
                row["extra_data"]["dispatch_id"] = params["base_dispatch_id"]
                return MagicMock(
                    fetchone=lambda: (
                        row["id"],
                        row["project_id"],
                        row["platform"],
                        row["provider"],
                        row["content"],
                        row["recipient"],
                        row["extra_data"],
                        token,
                        row["extra_data"]["dispatch_id"],
                        1700000060000,
                    )
                )
            if "status = 'sent'" in sql:
                if row["status"] not in ("sending", "uncertain"):
                    return MagicMock(fetchone=lambda: None)
                if int(row["extra_data"].get("fencing_token", 0)) != int(params["token"]):
                    return MagicMock(fetchone=lambda: None)
                row["status"] = "sent"
                return MagicMock(fetchone=lambda: (row["id"],))
            if "SET status = :new_status" in sql:
                if row["status"] not in ("sending", "uncertain"):
                    return MagicMock(fetchone=lambda: None)
                if int(row["extra_data"].get("fencing_token", 0)) != int(params["token"]):
                    return MagicMock(fetchone=lambda: None)
                row["status"] = params["new_status"]
                return MagicMock(fetchone=lambda: (row["id"],))
        return MagicMock(fetchone=lambda: None)


@pytest.mark.asyncio
async def test_01_context_exists_before_insert_cleared_on_commit_and_rebound_before_claim():
    pid = uuid4()
    uid = uuid4()
    cid = uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    sim_db = _SimulatedRLSSession()
    uow = UnitOfWork(sim_db)
    payload = MessageSend(
        recipient={"profile_id": str(cid)},
        content="hello",
        provider=IntegrationProvider.WHATSAPP,
    )

    observed_ctx_at_insert = {}

    def _capture_add(self_repo, msg):
        observed_ctx_at_insert["pid"] = sim_db.current_project_id
        sim_db.add(msg)

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.MessageRepository.add", _capture_add), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime._send_message", AsyncMock(return_value={"status": "success", "id": "wamid-rls-1"})):
        msg = await MessageService(uow).send_message(ctx, payload)

    # 1. Tenant context existed before initial message INSERT
    assert observed_ctx_at_insert["pid"] == str(pid)
    # 2. Commit cleared transaction-local context, and 3. Rebound before refresh & dispatch claim
    assert ("commit_cleared", str(pid)) in sim_db.guc_history
    assert ("refresh", str(pid)) in sim_db.guc_history
    assert sim_db.guc_history.count(("dispatch_sql", str(pid))) == 2  # claim + fenced_complete
    # Final commit cleared transaction-local context cleanly
    assert sim_db.current_project_id is None
    assert msg.status == "sent"
    assert msg.external_id == "wamid-rls-1"


@pytest.mark.asyncio
async def test_02_authoritative_context_project_id_is_rebound_not_client_payload():
    auth_pid = uuid4()
    spoofed_pid = uuid4()
    uid = uuid4()
    cid = uuid4()
    ctx = TenantContext(project_id=auth_pid, user_id=uid, roles=["owner"])
    sim_db = _SimulatedRLSSession()
    uow = UnitOfWork(sim_db)
    # Client recipient metadata attempts to reference another project_id
    payload = MessageSend(
        recipient={"profile_id": str(cid), "project_id": str(spoofed_pid)},
        content="hello",
        provider=IntegrationProvider.WHATSAPP,
    )

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime._send_message", AsyncMock(return_value={"status": "success", "id": "wamid-auth"})):
        msg = await MessageService(uow).send_message(ctx, payload)

    set_values = [val for op, val in sim_db.guc_history if op == "set_config"]
    assert set_values and all(val == str(auth_pid) for val in set_values)
    assert str(spoofed_pid) not in set_values
    assert msg.project_id == auth_pid


@pytest.mark.asyncio
async def test_03_missing_or_cross_tenant_context_fails_closed_on_claim_and_fencing():
    tenant_a = uuid4()
    tenant_b = uuid4()
    msg_id = uuid4()
    sim_db = _SimulatedRLSSession()
    sim_db.rows[str(msg_id)] = {
        "id": msg_id,
        "project_id": tenant_a,
        "direction": "OUTBOUND",
        "status": "queued",
        "sender": {"type": "human", "user_id": str(uuid4())},
        "recipient": {"id": "123"},
        "content": "hi",
        "platform": "whatsapp",
        "provider": "whatsapp",
        "extra_data": {},
    }

    # Missing context fails closed
    claimed_missing, _, reason_missing = await atomic_claim_message_dispatch(
        db=sim_db, project_id=tenant_a, message_id=msg_id, lease_owner="worker-1"
    )
    assert claimed_missing is False
    assert reason_missing == "not_found"

    # Cross-tenant context (Tenant B) cannot claim Tenant A's message
    sim_db.current_project_id = str(tenant_b)
    claimed_cross, _, reason_cross = await atomic_claim_message_dispatch(
        db=sim_db, project_id=tenant_a, message_id=msg_id, lease_owner="worker-1"
    )
    assert claimed_cross is False
    assert reason_cross == "not_found"

    # Matching Tenant A context claims once, second claim is rejected, and stale token is fenced
    sim_db.current_project_id = str(tenant_a)
    claimed_ok, data, _ = await atomic_claim_message_dispatch(
        db=sim_db, project_id=tenant_a, message_id=msg_id, lease_owner="worker-1"
    )
    assert claimed_ok is True
    assert data["fencing_token"] == 1
    assert data["dispatch_id"] == build_dispatch_id(tenant_a, msg_id)

    # Rebind Tenant A after commit; duplicate claim is rejected
    sim_db.current_project_id = str(tenant_a)
    claimed_dup, _, reason_dup = await atomic_claim_message_dispatch(
        db=sim_db, project_id=tenant_a, message_id=msg_id, lease_owner="worker-2"
    )
    assert claimed_dup is False
    assert reason_dup == "concurrent_lease_active"

    # Stale fencing token (999) fails fenced_complete_message_dispatch
    sim_db.current_project_id = str(tenant_a)
    assert await fenced_complete_message_dispatch(sim_db, tenant_a, msg_id, 999, "ext-stale") is False
    sim_db.current_project_id = str(tenant_a)
    assert await fenced_complete_message_dispatch(sim_db, tenant_a, msg_id, 1, "ext-valid") is True


@pytest.mark.asyncio
async def test_04_rollback_and_exception_paths_leave_no_stale_tenant_context():
    pid = uuid4()
    uid = uuid4()
    cid = uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    sim_db = _SimulatedRLSSession()
    uow = UnitOfWork(sim_db)
    payload = MessageSend(
        recipient={"profile_id": str(cid)},
        content="hello",
        provider=IntegrationProvider.WHATSAPP,
    )

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock(side_effect=RuntimeError("provider_boom"))):
        msg = await MessageService(uow).send_message(ctx, payload)

    assert msg.status == "failed"
    assert sim_db.current_project_id is None

    # Exception before commit triggers UnitOfWork rollback and clears context
    sim_db2 = _SimulatedRLSSession()
    uow2 = UnitOfWork(sim_db2)
    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(side_effect=RuntimeError("db_boom"))):
        with pytest.raises(RuntimeError, match="db_boom"):
            await MessageService(uow2).send_message(ctx, payload)
    assert ("rollback_cleared", str(pid)) in sim_db2.guc_history
    assert sim_db2.current_project_id is None


@pytest.mark.asyncio
async def test_05_aborted_tx_during_runtime_rolls_back_rebinds_and_fences_failure():
    pid = uuid4()
    uid = uuid4()
    cid = uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    sim_db = _SimulatedRLSSession()
    uow = UnitOfWork(sim_db)
    payload = MessageSend(
        recipient={"profile_id": str(cid)},
        content="hello",
        provider=IntegrationProvider.WHATSAPP,
    )

    async def _aborting_runtime_init(_project_id):
        sim_db.tx_aborted = True
        raise RuntimeError("db_query_error_aborted_tx")

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", side_effect=_aborting_runtime_init):
        msg = await MessageService(uow).send_message(ctx, payload)

    # Rollback cleared aborted tx, context was rebound, fenced_fail committed 'failed', and context is clean
    assert ("rollback_cleared", str(pid)) in sim_db.guc_history
    assert msg.status == "failed"
    assert "db_query_error_aborted_tx" in (msg.error_message or "")
    assert sim_db.tx_aborted is False
    assert sim_db.in_transaction is False
    assert sim_db.current_project_id is None


@pytest.mark.asyncio
async def test_06_rollback_failure_preserves_original_runtime_exception():
    pid = uuid4()
    uid = uuid4()
    cid = uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    sim_db = _SimulatedRLSSession()
    uow = UnitOfWork(sim_db)
    uow.rollback = AsyncMock(side_effect=RuntimeError("rollback_connection_lost"))
    payload = MessageSend(
        recipient={"profile_id": str(cid)},
        content="hello",
        provider=IntegrationProvider.WHATSAPP,
    )

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock(side_effect=RuntimeError("original_runtime_db_error"))), \
         patch("app.services.message_dispatch_protocol.fenced_fail_message_dispatch", AsyncMock()) as m_fail:
        with pytest.raises(RuntimeError, match="original_runtime_db_error"):
            await MessageService(uow).send_message(ctx, payload)

    m_fail.assert_not_awaited()


@pytest.mark.asyncio
async def test_07_not_claimed_path_rolls_back_read_tx_without_commit_or_duplicate_dispatch():
    pid = uuid4()
    uid = uuid4()
    cid = uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    sim_db = _SimulatedRLSSession()
    uow = UnitOfWork(sim_db)
    payload = MessageSend(
        recipient={"profile_id": str(cid)},
        content="hello",
        provider=IntegrationProvider.WHATSAPP,
    )

    async def _fake_not_claimed(db, project_id, message_id, lease_owner, lease_seconds=60):
        # Simulate atomic_claim_message_dispatch opening a read tx (UPDATE 0 rows + SELECT diag)
        await db.execute("SELECT status, direction, sender, extra_data FROM public.messages WHERE id = :mid AND project_id = :pid", {"mid": str(message_id), "pid": str(project_id)})
        return False, None, "concurrent_lease_active"

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", side_effect=_fake_not_claimed), \
         patch("app.domains.messages.service.CanonicalAIRuntime._send_message", AsyncMock()) as m_send:
        msg = await MessageService(uow).send_message(ctx, payload)

    m_send.assert_not_called()
    assert msg.status == "queued"
    assert sim_db.in_transaction is False
    assert sim_db.current_project_id is None
    # Only the initial INSERT commit occurred; not-claimed path ended with rollback, not commit
    assert [op for op, _ in sim_db.guc_history].count("commit_cleared") == 1
    assert ("rollback_cleared", str(pid)) in sim_db.guc_history


@pytest.mark.asyncio
async def test_08_expired_orm_message_after_rollback_uses_captured_scalar_id():
    import asyncio
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.exc import MissingGreenlet
    import app.db.models  # noqa: F401
    from app.domains.messages.models import Message

    pid = uuid4()
    uid = uuid4()
    cid = uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])

    class _ExpiringRLSSession(_SimulatedRLSSession):
        def __init__(self):
            super().__init__()
            self._orm_objs = []

        def add(self, obj):
            super().add(obj)
            if isinstance(obj, Message):
                self._orm_objs.append(obj)

        async def rollback(self):
            await super().rollback()
            for obj in self._orm_objs:
                state = sa_inspect(obj)
                state.key = (Message, (obj.id,), None)
                state._expire_attributes(state.dict, state.manager.keys())
                # Simulate AsyncSession sync-IO guard if expired attribute is read
                state._load_expired = lambda *_a, **_kw: (_ for _ in ()).throw(
                    MissingGreenlet("greenlet_spawn has not been called")
                )

    sim_db = _ExpiringRLSSession()
    uow = UnitOfWork(sim_db)
    payload = MessageSend(
        recipient={"profile_id": str(cid)},
        content="hello",
        provider=IntegrationProvider.WHATSAPP,
    )

    async def _abort_runtime(_project_id):
        sim_db.tx_aborted = True
        raise RuntimeError("db_aborted_runtime_err")

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", side_effect=_abort_runtime):
        msg = await MessageService(uow).send_message(ctx, payload)

    assert "id" in sa_inspect(msg).expired_attributes
    with pytest.raises(MissingGreenlet):
        _ = msg.id
    assert msg.status == "failed"
    assert "db_aborted_runtime_err" in (msg.error_message or "")
    assert sim_db.tx_aborted is False
    assert sim_db.current_project_id is None


@pytest.mark.asyncio
async def test_09_tenant_session_recovery_and_cancellation_preserved():
    import asyncio
    from app.core.tenant_session import TenantSession

    pid = uuid4()
    uid = uuid4()
    cid = uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    raw_sim = _SimulatedRLSSession()
    tenant_sess = TenantSession(raw_sim, pid)
    uow = UnitOfWork(tenant_sess)
    payload = MessageSend(
        recipient={"profile_id": str(cid)},
        content="hello",
        provider=IntegrationProvider.WHATSAPP,
    )

    async def _abort_runtime(_project_id):
        raw_sim.tx_aborted = True
        raise RuntimeError("tenant_session_aborted_err")

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", side_effect=_abort_runtime):
        msg = await MessageService(uow).send_message(ctx, payload)

    assert msg.status == "failed"
    assert raw_sim.current_project_id is None

    # CancelledError propagates and triggers UnitOfWork.__aexit__ rollback cleanly
    raw_sim2 = _SimulatedRLSSession()
    uow2 = UnitOfWork(raw_sim2)
    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch("app.domains.messages.service.CanonicalAIRuntime._send_message", AsyncMock(side_effect=asyncio.CancelledError())):
        with pytest.raises(asyncio.CancelledError):
            await MessageService(uow2).send_message(ctx, payload)

    assert raw_sim2.current_project_id is None
    assert ("rollback_cleared", str(pid)) in raw_sim2.guc_history
