"""Durable WhatsApp Dispatch Protocol, Atomic Claim & Failure Injection Test Suite.

Covers all backend & recovery scenarios required by AUTH-017.2.4:
- Scenario 1: Two workers claiming the same message simultaneously (from 'queued').
- Scenario 2: Worker crash after claim and before Gateway request.
- Scenario 3: Worker crash after Gateway acceptance.
- Scenario 4: Stale worker attempting to update after fencing token changes.
- Scenario 5: Expired sending lease recovery via process_message_queue.
- Scenario 6: Redis task loss followed by PostgreSQL reconciliation.
- Scenario 12: Provider timeout with unknown outcome ('uncertain' -> never blindly resent).
- Scenario 13: Database failure after external acceptance.
- Scenario 14: Complete Worker restart while dispatches are pending.
- Container Security Contract: Gateway Dockerfile non-root 'node' & docker-compose volume/caps.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import re
import pytest

from app.workers.tasks.core import process_message_queue, send_message_task


@pytest.fixture(autouse=True)
def _mock_admission_for_dispatch_state_tests():
    """Keep policy, quota, and route pinning separate from fencing simulations."""
    with patch(
        "app.services.integration_policy_service.resolve_effective_policy",
        AsyncMock(return_value={"blocked_by": None, "effective_enabled": True}),
    ), patch(
        "app.services.integration_policy_service.is_integration_enabled",
        AsyncMock(return_value=True),
    ), patch(
        "app.services.subscription_service.SubscriptionService.dispatch_quota",
        AsyncMock(),
    ), patch(
        "app.services.integrations.whatsapp_transport.pin_transport",
        AsyncMock(return_value=True),
    ):
        yield


class _SimulatedMessageStore:
    """In-memory PostgreSQL row state machine enforcing atomic UPDATE WHERE semantics."""

    def __init__(self, status="queued", sender=None, direction="outbound", extra_data=None):
        self.id = uuid4()
        self.project_id = uuid4()
        self.status = status
        self.direction = direction
        self.sender = sender or {"type": "human", "user_id": str(uuid4())}
        self.provider = "whatsapp"
        self.platform = "whatsapp"
        self.content = "Durable dispatch test message"
        self.recipient = {"phone": "+201234567890"}
        self.external_id = None
        self.sent_at = None
        self.error_message = None
        self.extra_data = dict(extra_data or {})
        if status in ("sending", "uncertain"):
            self.extra_data.setdefault("dispatch_id", f"disp:{self.project_id}:{self.id}")
        self.integration = SimpleNamespace(
            id=uuid4(),
            provider="whatsapp",
            status="connected",
            extra_data={"session_id": "sess-prod-1"},
            config={},
        )
        self.commit_failures_remaining = 0

    def make_db(self):
        store = self
        db = MagicMock()

        async def _execute(stmt, params=None):
            sql = str(stmt)
            params = params or {}

            # 1. Atomic claim UPDATE ... RETURNING
            if "SET status = 'sending'" in sql and "RETURNING id" in sql:
                now = datetime.now(timezone.utc)
                exp_str = store.extra_data.get("lease_expires_at")
                lease_expired = False
                if exp_str:
                    exp_dt = datetime.fromisoformat(str(exp_str).replace("Z", "+00:00"))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    lease_expired = exp_dt < now

                is_human = store.sender.get("type") == "human" and bool(store.sender.get("user_id"))
                eligible = (
                    store.direction == "outbound"
                    and is_human
                    and (store.status == "queued" or (store.status == "sending" and lease_expired))
                )
                if not eligible:
                    return MagicMock(fetchone=MagicMock(return_value=None))

                new_token = int(store.extra_data.get("fencing_token", 0)) + 1
                store.status = "sending"
                disp_id = params.get("base_dispatch_id") or params.get("dispatch_id")
                store.extra_data["dispatch_id"] = disp_id
                store.extra_data["fencing_token"] = new_token
                store.extra_data["lease_owner"] = params["lease_owner"]
                exp_dt = now + timedelta(seconds=int(params["lease_sec"]))
                store.extra_data["lease_expires_at"] = exp_dt.isoformat()
                store.extra_data["attempts"] = int(store.extra_data.get("attempts", 0)) + 1
                row = (
                    store.id, store.project_id, store.platform, store.provider,
                    store.content, store.recipient, dict(store.extra_data), new_token,
                    disp_id, int(exp_dt.timestamp() * 1000),
                )
                return MagicMock(fetchone=MagicMock(return_value=row))

            # 2. Diagnostic SELECT
            if "SELECT status, direction, sender, extra_data" in sql:
                return MagicMock(
                    fetchone=MagicMock(return_value=(store.status, store.direction, store.sender, store.extra_data))
                )

            # 3. Fenced complete UPDATE
            if "SET status = 'sent'" in sql and "fencing_token" in sql:
                if int(store.extra_data.get("fencing_token", -1)) != int(params["token"]):
                    return MagicMock(fetchone=MagicMock(return_value=None))
                store.status = "sent"
                store.external_id = params["ext_id"] or store.external_id
                store.sent_at = datetime.now(timezone.utc)
                return MagicMock(fetchone=MagicMock(return_value=(store.id,)))

            # 4. Fenced fail / uncertain UPDATE
            if "SET status = :new_status" in sql and "fencing_token" in sql:
                if int(store.extra_data.get("fencing_token", -1)) != int(params["token"]):
                    return MagicMock(fetchone=MagicMock(return_value=None))
                store.status = params["new_status"]
                store.error_message = params["err_msg"]
                return MagicMock(fetchone=MagicMock(return_value=(store.id,)))

            # 5. Recovery lease claim
            if "recovery_attempts" in sql and "RETURNING status" in sql:
                now = datetime.now(timezone.utc)
                exp_str = store.extra_data.get("lease_expires_at")
                lease_expired = True
                if exp_str:
                    exp_dt = datetime.fromisoformat(str(exp_str).replace("Z", "+00:00"))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    lease_expired = exp_dt < now
                if store.status not in ("sending", "uncertain") or not lease_expired:
                    return MagicMock(fetchone=MagicMock(return_value=None))
                new_token = int(store.extra_data.get("fencing_token", 0)) + 1
                store.extra_data["fencing_token"] = new_token
                store.extra_data["recovery_attempts"] = int(store.extra_data.get("recovery_attempts", 0)) + 1
                store.extra_data["last_recovery_reason"] = params["reason"]
                store.extra_data["lease_expires_at"] = (
                    now + timedelta(seconds=int(params["lease_sec"]))
                ).isoformat()
                from app.services.integrations.whatsapp_transport import transport_identity
                evidence = {
                    "dispatch_id": store.extra_data.get("dispatch_id"),
                    "identity": transport_identity(store.integration),
                }
                return MagicMock(fetchone=MagicMock(return_value=(
                    store.status, new_token, store.extra_data["recovery_attempts"], evidence,
                )))

            # 6. Fenced requeue
            if "SET status = 'queued'" in sql and "fencing_token" in sql:
                if store.status != "sending" or int(store.extra_data.get("fencing_token", -1)) != int(params["token"]):
                    return MagicMock(fetchone=MagicMock(return_value=None))
                store.status = "queued"
                return MagicMock(fetchone=MagicMock(return_value=(store.id,)))

            # 7. Integration lookup
            return MagicMock(scalar_one_or_none=MagicMock(return_value=store.integration))

        async def _commit():
            if store.commit_failures_remaining > 0:
                store.commit_failures_remaining -= 1
                raise RuntimeError("DB OperationalError: connection reset during commit")

        db.execute = _execute
        db.commit = AsyncMock(side_effect=_commit)
        db.rollback = AsyncMock()
        return db


def _tdb_from_store(store):
    @asynccontextmanager
    async def _cm(_pid):
        yield store.make_db()
    return _cm


def test_scenario_1_two_workers_claim_same_queued_message_simultaneously():
    """Atomic SQL claim ensures only Worker 1 claims from 'queued'; Worker 2 is rejected."""
    store = _SimulatedMessageStore(status="queued")
    send_calls = []

    async def _fake_send(self, to, message, dispatch_id=None, **kwargs):
        send_calls.append(dispatch_id)
        return {"id": "WAP-001", "message_id": "WAP-001"}

    # Worker 1 claims and succeeds; Worker 2 attempts concurrently while Worker 1 holds lease
    # First test sequential atomic claim race directly on DB protocol
    from app.services.message_dispatch_protocol import atomic_claim_message_dispatch
    import asyncio

    db1 = store.make_db()
    db2 = store.make_db()
    ok1, row1, _ = asyncio.run(atomic_claim_message_dispatch(db1, store.project_id, store.id, "worker-1"))
    ok2, row2, reason2 = asyncio.run(atomic_claim_message_dispatch(db2, store.project_id, store.id, "worker-2"))

    assert ok1 is True and row1["fencing_token"] == 1
    assert ok2 is False and reason2 == "concurrent_lease_active"


def test_scenario_2_worker_crash_after_claim_before_gateway_recovers():
    """A transport failure is uncertain and cannot be resent without reconciliation."""
    store = _SimulatedMessageStore(status="queued")

    with patch.object(send_message_task, "tenant_db", _tdb_from_store(store)), \
         patch("app.services.integrations.whatsapp_baileys.WhatsAppBaileysService.send_message", AsyncMock(side_effect=RuntimeError("Worker SIGKILL before HTTP"))), \
         patch.object(send_message_task, "retry", side_effect=RuntimeError("celery_retry")):
        first = send_message_task.run(str(store.project_id), str(store.id))
    assert first == {"status": "uncertain", "reason": "delivery_requires_review"}
    assert store.status == "uncertain"

    # Lease expiry alone cannot prove the provider did not accept the request.
    store.extra_data["lease_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()

    mock_send = AsyncMock(return_value={"id": "WAP-RECOVERED-2"})
    with patch.object(send_message_task, "tenant_db", _tdb_from_store(store)), \
         patch("app.services.integrations.whatsapp_baileys.WhatsAppBaileysService.send_message", mock_send):
        res = send_message_task.run(str(store.project_id), str(store.id))

    assert res == {"status": "skipped", "reason": "uncertain_pending_reconciliation"}
    assert store.status == "uncertain"
    assert store.extra_data["fencing_token"] == 1
    mock_send.assert_not_awaited()


def test_scenario_3_worker_crash_after_gateway_acceptance_deduplicated():
    """A completion commit failure retains uncertainty and prevents a blind resend."""
    store = _SimulatedMessageStore(status="queued")
    store.commit_failures_remaining = 0

    # Inject crash on 2nd commit (post-send completion commit)
    db_crash = store.make_db()
    orig_commit = db_crash.commit
    commit_count = 0

    async def _crash_on_second():
        nonlocal commit_count
        commit_count += 1
        if commit_count == 2:
            raise RuntimeError("Worker SIGKILL after Gateway acceptance")
        await orig_commit()

    db_crash.commit = _crash_on_second

    @asynccontextmanager
    async def _tdb_crash(_pid):
        yield db_crash

    sent_ids = []

    async def _gw_accept(*args, **kwargs):
        sent_ids.append(kwargs.get("dispatch_id"))
        return {"id": "WAP-ACCEPTED-3", "message_id": "WAP-ACCEPTED-3"}

    with patch.object(send_message_task, "tenant_db", _tdb_crash), \
         patch("app.services.integrations.whatsapp_baileys.WhatsAppBaileysService.send_message", side_effect=_gw_accept), \
         patch.object(send_message_task, "retry", side_effect=RuntimeError("celery_retry")):
        first = send_message_task.run(str(store.project_id), str(store.id))
    assert first == {"status": "uncertain", "reason": "delivery_requires_review"}
    assert store.status == "uncertain"
    assert len(sent_ids) == 1

    # Lease expiry alone is insufficient to authorize Worker 2 to resend.
    store.extra_data["lease_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    mock_dedup = AsyncMock(return_value={"id": "WAP-ACCEPTED-3", "deduplicated": True})

    with patch.object(send_message_task, "tenant_db", _tdb_from_store(store)), \
         patch("app.services.integrations.whatsapp_baileys.WhatsAppBaileysService.send_message", mock_dedup):
        res = send_message_task.run(str(store.project_id), str(store.id))

    assert res == {"status": "skipped", "reason": "uncertain_pending_reconciliation"}
    assert store.status == "uncertain"
    mock_dedup.assert_not_awaited()


def test_scenario_4_stale_worker_fenced_out_by_sql_on_fencing_token_change():
    """Stale worker whose fencing_token was superseded in DB is fenced out by SQL WHERE clause."""
    store = _SimulatedMessageStore(status="queued")

    async def _slow_send_while_reclaimed(*args, **kwargs):
        # Simulate Worker 2 reclaiming expired lease and bumping fencing_token to 2 in PostgreSQL
        store.extra_data["fencing_token"] = 2
        return {"id": "WAP-STALE-IGNORED"}

    with patch.object(send_message_task, "tenant_db", _tdb_from_store(store)), \
         patch("app.services.integrations.whatsapp_baileys.WhatsAppBaileysService.send_message", side_effect=_slow_send_while_reclaimed):
        res = send_message_task.run(str(store.project_id), str(store.id))

    assert res == {"status": "fenced_out", "reason": "lease_expired_and_reclaimed"}
    assert store.status == "sending"  # Worker 1 blocked from overwriting DB to 'sent'


def test_scenario_5_and_6_stale_lease_and_redis_loss_reconciled_by_sweeper():
    """process_message_queue recovers lost 'queued' tasks AND reconciles expired 'sending' via Gateway."""
    store_queued = _SimulatedMessageStore(status="queued")
    store_stale = _SimulatedMessageStore(
        status="sending",
        extra_data={
            "fencing_token": 1,
            "lease_expires_at": (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(),
        },
    )

    mock_sdb = MagicMock()

    async def _disc_exec(stmt, params=None):
        sql = str(stmt)
        if "FROM public.messages" in sql:
            return MagicMock(fetchall=MagicMock(return_value=[
                (store_stale.id, store_stale.project_id, "whatsapp", "whatsapp", "sending", store_stale.extra_data.get("dispatch_id", ""))
            ]))
        return MagicMock(all=MagicMock(return_value=[(store_queued.id, store_queued.project_id)]))

    mock_sdb.execute = _disc_exec

    @asynccontextmanager
    async def _disc_cm():
        yield mock_sdb

    delayed_calls = []

    from app.services.whatsapp_gateway_client import GatewayDispatchLookupResult, GatewayDispatchStatus
    with patch.object(process_message_queue, "discovery_db", _disc_cm), \
         patch.object(process_message_queue, "tenant_db", _tdb_from_store(store_stale)), \
         patch.object(send_message_task, "delay", side_effect=lambda p, m: delayed_calls.append((p, m))), \
         patch("app.services.whatsapp_gateway_client.WhatsAppGatewayClient.get_dispatch_status", AsyncMock(return_value=GatewayDispatchLookupResult(
             status=GatewayDispatchStatus.FOUND_SENT,
             dispatch_id="d",
             provider_message_id="WAP-RECONCILED-55",
         ))):
        res = process_message_queue.run()

    assert res == {"status": "completed", "processed": 1, "reconciled": 1, "requeued": 0, "escalated": 0}
    assert delayed_calls == [(str(store_queued.project_id), str(store_queued.id))]
    assert store_stale.status == "sent"
    assert store_stale.external_id == "WAP-RECONCILED-55"


def test_scenario_12_provider_timeout_sets_uncertain_and_sweeper_never_blindly_resends():
    """Timeout sets status='uncertain'; sweeper checks Gateway and refuses blind resend while UNCERTAIN."""
    store = _SimulatedMessageStore(status="queued")

    with patch.object(send_message_task, "tenant_db", _tdb_from_store(store)), \
         patch("app.services.integrations.whatsapp_baileys.WhatsAppBaileysService.send_message", AsyncMock(side_effect=Exception("Gateway timeout 504"))), \
         patch.object(send_message_task, "retry", side_effect=RuntimeError("celery_retry")):
        first = send_message_task.run(str(store.project_id), str(store.id))

    assert first == {"status": "uncertain", "reason": "delivery_requires_review"}
    assert store.status == "uncertain"

    # Expire lease and run sweeper; Gateway also reports UNCERTAIN -> must NOT requeue/resend
    store.extra_data["lease_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    mock_sdb = MagicMock()

    async def _disc_exec(stmt, params=None):
        if "FROM public.messages" in str(stmt):
            return MagicMock(fetchall=MagicMock(return_value=[
                (store.id, store.project_id, "whatsapp", "whatsapp", "uncertain", store.extra_data.get("dispatch_id", ""))
            ]))
        return MagicMock(all=MagicMock(return_value=[]))

    mock_sdb.execute = _disc_exec

    @asynccontextmanager
    async def _disc_cm():
        yield mock_sdb

    from app.services.whatsapp_gateway_client import GatewayDispatchLookupResult, GatewayDispatchStatus
    delayed = []
    with patch.object(process_message_queue, "discovery_db", _disc_cm), \
         patch.object(process_message_queue, "tenant_db", _tdb_from_store(store)), \
         patch.object(send_message_task, "delay", side_effect=lambda p, m: delayed.append((p, m))), \
         patch("app.services.whatsapp_gateway_client.WhatsAppGatewayClient.get_dispatch_status", AsyncMock(return_value=GatewayDispatchLookupResult(
             status=GatewayDispatchStatus.FOUND_UNCERTAIN,
             dispatch_id="d",
         ))):
        res = process_message_queue.run()

    assert delayed == []
    assert store.status == "uncertain"
    assert res == {"status": "completed", "processed": 0}


def test_scenario_13_db_failure_after_acceptance_retries_safely():
    """A completion commit error after acceptance retains uncertainty without retry."""
    store = _SimulatedMessageStore(status="queued")
    # Fail on 2nd commit (completion), succeed on 3rd (error save)
    db = store.make_db()
    orig_commit = db.commit
    calls = 0

    async def _fail_second():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("DB OperationalError: SSL connection closed")
        await orig_commit()

    db.commit = _fail_second

    @asynccontextmanager
    async def _tdb_fail(_pid):
        yield db

    with patch.object(send_message_task, "tenant_db", _tdb_fail), \
         patch("app.services.integrations.whatsapp_baileys.WhatsAppBaileysService.send_message", AsyncMock(return_value={"id": "WAP-13"})), \
         patch.object(send_message_task, "retry", side_effect=RuntimeError("celery_retry")):
        result = send_message_task.run(str(store.project_id), str(store.id))

    assert result == {"status": "uncertain", "reason": "delivery_requires_review"}
    assert store.status == "uncertain"


def test_scenario_14_worker_restart_requeues_expired_sending_not_found_on_gateway():
    """After complete worker restart, expired 'sending' dispatch with 404 on Gateway is safely requeued."""
    store = _SimulatedMessageStore(
        status="sending",
        extra_data={
            "fencing_token": 1,
            "lease_expires_at": (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(),
        },
    )
    mock_sdb = MagicMock()

    async def _disc_exec(stmt, params=None):
        if "FROM public.messages" in str(stmt):
            return MagicMock(fetchall=MagicMock(return_value=[
                (store.id, store.project_id, "whatsapp", "whatsapp", "sending", store.extra_data.get("dispatch_id", ""))
            ]))
        return MagicMock(all=MagicMock(return_value=[]))

    mock_sdb.execute = _disc_exec

    @asynccontextmanager
    async def _disc_cm():
        yield mock_sdb

    from app.services.whatsapp_gateway_client import GatewayDispatchLookupResult, GatewayDispatchStatus
    delayed = []
    with patch.object(process_message_queue, "discovery_db", _disc_cm), \
         patch.object(process_message_queue, "tenant_db", _tdb_from_store(store)), \
         patch.object(send_message_task, "delay", side_effect=lambda p, m: delayed.append((p, m))), \
         patch("app.services.whatsapp_gateway_client.WhatsAppGatewayClient.get_dispatch_status", AsyncMock(return_value=GatewayDispatchLookupResult(
             status=GatewayDispatchStatus.CONFIRMED_NOT_FOUND,
             dispatch_id="d",
             http_status=404,
         ))):
        res = process_message_queue.run()

    assert res == {"status": "completed", "processed": 0, "reconciled": 0, "requeued": 1, "escalated": 0}
    assert store.status == "queued"
    assert delayed == [(str(store.project_id), str(store.id))]


def test_gateway_container_non_root_security_and_volume_contract():
    """Verify Gateway Dockerfile runs as non-root 'node' and Compose mounts gateway_data with cap_drop ALL."""
    root = Path(__file__).resolve().parents[3]
    gw_dockerfile = (root / "whatsapp-gateway" / "Dockerfile").read_text(encoding="utf-8")
    compose = (root / "docker-compose.prod.yml").read_text(encoding="utf-8")

    assert "USER node" in gw_dockerfile
    assert "chown -R node:node /app" in gw_dockerfile
    assert "/app/data" in gw_dockerfile

    gw_block = re.search(r"whatsapp-gateway:.*?(?=\Z)", compose, re.DOTALL)
    assert gw_block is not None
    gw_text = gw_block.group(0)
    assert "gateway_data:/app/data" in gw_text
    assert "GATEWAY_DATA_DIR=/app/data" in gw_text
    assert "no-new-privileges:true" in gw_text
    assert "- ALL" in gw_text
    assert "privileged: true" not in gw_text
    assert "docker.sock" not in gw_text
