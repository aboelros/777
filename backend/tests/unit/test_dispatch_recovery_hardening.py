"""AUTH-017.2.6 Failure-Injection & Recovery Hardening Test Suite.

Covers Gateway status classification, bounded recovery + manual_review escalation,
non-WhatsApp expired lease handling, synchronous MessageService lease protection,
and explicit operator resolution for manual_review messages.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import asyncio
import httpx
import pytest

from app.services.message_dispatch_protocol import (
    MAX_RECOVERY_ATTEMPTS,
    atomic_claim_message_dispatch,
    atomic_claim_recovery_lease,
    authorize_manual_review_retry,
    build_dispatch_id,
)
from app.services.whatsapp_gateway_client import (
    GatewayDispatchStatus,
    WhatsAppGatewayClient,
    build_dispatch_auth_token,
)
from app.workers.tasks.core import process_message_queue, send_message_task


def _make_gw_client_with_mock_get(mock_get):
    client = WhatsAppGatewayClient(base_url="http://gateway:3000", api_key="test-key")
    client._client = MagicMock()
    client._client.get = mock_get
    client.aclose = AsyncMock()
    return client


# ------------------------------------------------------------------------------
# 1-7: Gateway Dispatch Status Classification Tests
# ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_1_gateway_404_authoritative_returns_confirmed_not_found():
    resp = MagicMock(status_code=404)
    resp.json.return_value = {"status": "not_found", "authoritative": True, "dispatch_id": "d1"}
    gw = _make_gw_client_with_mock_get(AsyncMock(return_value=resp))

    res = await gw.get_dispatch_status("sess-1", "d1")
    assert res.status == GatewayDispatchStatus.CONFIRMED_NOT_FOUND
    assert res.http_status == 404


@pytest.mark.asyncio
async def test_2_gateway_404_without_authoritative_marker_is_invalid_response():
    resp = MagicMock(status_code=404)
    resp.json.return_value = {"status": "not_found"}  # Missing authoritative: true
    gw = _make_gw_client_with_mock_get(AsyncMock(return_value=resp))

    res = await gw.get_dispatch_status("sess-1", "d2")
    assert res.status == GatewayDispatchStatus.INVALID_RESPONSE
    assert res.error_code == "non_authoritative_404"


@pytest.mark.asyncio
async def test_3_gateway_connection_refused_returns_gateway_unavailable():
    gw = _make_gw_client_with_mock_get(AsyncMock(side_effect=httpx.ConnectError("Connection refused")))
    res = await gw.get_dispatch_status("sess-1", "d3")
    assert res.status == GatewayDispatchStatus.GATEWAY_UNAVAILABLE
    assert res.error_code == "network_unavailable"


@pytest.mark.asyncio
async def test_4_gateway_request_timeout_returns_gateway_unavailable():
    gw = _make_gw_client_with_mock_get(AsyncMock(side_effect=httpx.ReadTimeout("Read timed out")))
    res = await gw.get_dispatch_status("sess-1", "d4")
    assert res.status == GatewayDispatchStatus.GATEWAY_UNAVAILABLE


@pytest.mark.asyncio
async def test_5_gateway_http_500_returns_gateway_error():
    resp = MagicMock(status_code=500, text="Internal Server Error")
    gw = _make_gw_client_with_mock_get(AsyncMock(return_value=resp))
    res = await gw.get_dispatch_status("sess-1", "d5")
    assert res.status == GatewayDispatchStatus.GATEWAY_ERROR
    assert res.http_status == 500


@pytest.mark.asyncio
async def test_6_gateway_malformed_status_response_returns_invalid_response():
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"status": "success", "dispatch": {"status": "WEIRD_STATE"}}
    gw = _make_gw_client_with_mock_get(AsyncMock(return_value=resp))
    res = await gw.get_dispatch_status("sess-1", "d6")
    assert res.status == GatewayDispatchStatus.INVALID_RESPONSE
    assert res.error_code == "unknown_dispatch_status"


@pytest.mark.asyncio
async def test_7_gateway_auth_failure_returns_gateway_error_never_not_found():
    resp = MagicMock(status_code=401, text="Unauthorized")
    gw = _make_gw_client_with_mock_get(AsyncMock(return_value=resp))
    res = await gw.get_dispatch_status("sess-1", "d7")
    assert res.status == GatewayDispatchStatus.GATEWAY_ERROR
    assert res.error_code == "gateway_auth_error"


# ------------------------------------------------------------------------------
# 8-15: Bounded Recovery, Manual Review & Non-WhatsApp Providers
# ------------------------------------------------------------------------------

class _RecoverySimDB:
    def __init__(self, provider="whatsapp", platform="whatsapp", status="uncertain", recovery_attempts=0):
        self.id = uuid4()
        self.project_id = uuid4()
        self.provider = provider
        self.platform = platform
        self.status = status
        self.direction = "outbound"
        self.sender = {"type": "human", "user_id": str(uuid4())}
        self.extra_data = {
            "dispatch_id": build_dispatch_id(self.project_id, self.id),
            "fencing_token": 1,
            "recovery_attempts": recovery_attempts,
            "lease_expires_at": (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(),
        }
        self.error_message = None
        self.integration = SimpleNamespace(
            id=uuid4(),
            provider=provider,
            status="connected",
            extra_data={"session_id": "sess-1"},
            config={},
        )

    def make_db(self):
        store = self
        db = MagicMock()

        async def _execute(stmt, params=None):
            sql = str(stmt)
            params = params or {}
            if "recovery_attempts" in sql and "RETURNING status" in sql:
                if store.status not in ("sending", "uncertain"):
                    return MagicMock(fetchone=MagicMock(return_value=None))
                exp_str = store.extra_data.get("lease_expires_at")
                if exp_str and datetime.fromisoformat(exp_str.replace("Z", "+00:00")) >= datetime.now(timezone.utc):
                    return MagicMock(fetchone=MagicMock(return_value=None))
                store.extra_data["fencing_token"] = int(store.extra_data.get("fencing_token", 0)) + 1
                store.extra_data["recovery_attempts"] = int(store.extra_data.get("recovery_attempts", 0)) + 1
                store.extra_data["lease_expires_at"] = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
                store.extra_data["next_recovery_at"] = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat()
                from app.services.integrations.whatsapp_transport import transport_identity
                evidence = {"dispatch_id": store.extra_data["dispatch_id"],
                            "identity": transport_identity(store.integration)}
                return MagicMock(fetchone=MagicMock(return_value=(store.status, store.extra_data["fencing_token"],
                                                                 store.extra_data["recovery_attempts"], evidence)))
            if "SET status = 'manual_review'" in sql:
                if store.status not in ("sending", "uncertain") or int(store.extra_data.get("fencing_token", -1)) != int(params["token"]):
                    return MagicMock(fetchone=MagicMock(return_value=None))
                store.status = "manual_review"
                store.error_message = params["reason"]
                return MagicMock(fetchone=MagicMock(return_value=(store.id,)))
            if "SET status = :new_status" in sql:
                if store.status not in ("sending", "uncertain") or int(store.extra_data.get("fencing_token", -1)) != int(params["token"]):
                    return MagicMock(fetchone=MagicMock(return_value=None))
                store.status = params["new_status"]
                store.error_message = params["err_msg"]
                return MagicMock(fetchone=MagicMock(return_value=(store.id,)))
            if "SET status = 'queued'" in sql and "status = 'manual_review'" in sql:
                if store.status != "manual_review":
                    return MagicMock(fetchone=MagicMock(return_value=None))
                store.status = "queued"
                store.extra_data["fencing_token"] = int(store.extra_data.get("fencing_token", 0)) + 1
                store.extra_data["retry_generation"] = int(store.extra_data.get("retry_generation", 0)) + 1
                store.extra_data["recovery_attempts"] = 0
                store.extra_data.pop("lease_expires_at", None)
                store.extra_data.pop("next_recovery_at", None)
                return MagicMock(fetchone=MagicMock(return_value=(store.extra_data["fencing_token"], store.extra_data["retry_generation"])))
            if "SET status = 'sending'" in sql and "RETURNING id" in sql:
                return MagicMock(fetchone=MagicMock(return_value=None))
            if "SELECT status, direction, sender, extra_data" in sql:
                return MagicMock(fetchone=MagicMock(return_value=(store.status, store.direction, store.sender, store.extra_data)))
            return MagicMock(scalar_one_or_none=MagicMock(return_value=store.integration))

        db.execute = _execute
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        return db


def _run_sweeper_for_store(store, gw_lookup_result=None):
    mock_sdb = MagicMock()

    async def _disc_exec(stmt, params=None):
        if "FROM public.messages" in str(stmt):
            return MagicMock(fetchall=MagicMock(return_value=[
                (store.id, store.project_id, store.platform, store.provider, store.status, store.extra_data.get("dispatch_id", ""))
            ]))
        return MagicMock(all=MagicMock(return_value=[]))

    mock_sdb.execute = _disc_exec

    @asynccontextmanager
    async def _disc_cm():
        yield mock_sdb

    @asynccontextmanager
    async def _tdb_cm(_pid):
        yield store.make_db()

    delayed = []
    with patch.object(process_message_queue, "discovery_db", _disc_cm), \
         patch.object(process_message_queue, "tenant_db", _tdb_cm), \
         patch("app.services.subscription_service.SubscriptionService.dispatch_quota", AsyncMock()), \
         patch.object(send_message_task, "delay", side_effect=lambda p, m: delayed.append((p, m))), \
         patch("app.services.whatsapp_gateway_client.WhatsAppGatewayClient.get_dispatch_status", AsyncMock(return_value=gw_lookup_result)):
        res = process_message_queue.run()
    return res, delayed


def test_8_uncertain_below_limit_stays_uncertain_and_never_resends_when_gateway_unavailable():
    store = _RecoverySimDB(status="uncertain", recovery_attempts=1)
    from app.services.whatsapp_gateway_client import GatewayDispatchLookupResult
    lookup = GatewayDispatchLookupResult(status=GatewayDispatchStatus.GATEWAY_UNAVAILABLE, dispatch_id="d")
    res, delayed = _run_sweeper_for_store(store, lookup)

    assert store.status == "uncertain"
    assert store.extra_data["recovery_attempts"] == 2
    assert delayed == []
    assert res == {"status": "completed", "processed": 0}


def test_9_uncertain_reaching_recovery_limit_escalates_to_manual_review():
    store = _RecoverySimDB(status="uncertain", recovery_attempts=MAX_RECOVERY_ATTEMPTS - 1)
    from app.services.whatsapp_gateway_client import GatewayDispatchLookupResult
    lookup = GatewayDispatchLookupResult(status=GatewayDispatchStatus.FOUND_UNCERTAIN, dispatch_id="d")
    res, delayed = _run_sweeper_for_store(store, lookup)

    assert store.status == "manual_review"
    assert store.extra_data["recovery_attempts"] == MAX_RECOVERY_ATTEMPTS
    assert "max_recovery_attempts_exceeded" in store.error_message
    assert delayed == []
    assert res == {"status": "completed", "processed": 0, "reconciled": 0, "requeued": 0, "escalated": 1}


def test_10_manual_review_excluded_from_send_message_task():
    store = _RecoverySimDB(status="manual_review", recovery_attempts=MAX_RECOVERY_ATTEMPTS)

    @asynccontextmanager
    async def _tdb_cm(_pid):
        yield store.make_db()

    with patch.object(send_message_task, "tenant_db", _tdb_cm):
        res = send_message_task.run(str(store.project_id), str(store.id))

    assert res == {"status": "skipped", "reason": "manual_review_required"}
    assert store.status == "manual_review"


def test_11_concurrent_recovery_workers_only_one_claims_recovery_lease():
    store = _RecoverySimDB(status="uncertain", recovery_attempts=0)
    c1 = asyncio.run(atomic_claim_recovery_lease(store.make_db(), store.project_id, store.id, "r1"))
    c2 = asyncio.run(atomic_claim_recovery_lease(store.make_db(), store.project_id, store.id, "r2"))

    assert c1 is not None and c1[2] == 1
    assert c2 is None  # Second concurrent recovery worker fenced out


@pytest.mark.parametrize("provider_name", ["telegram", "instagram", "facebook", "sms"])
def test_12_to_15_non_whatsapp_and_unsupported_providers_escalate_to_manual_review(provider_name):
    store = _RecoverySimDB(provider=provider_name, platform=provider_name, status="sending", recovery_attempts=0)
    res, delayed = _run_sweeper_for_store(store, gw_lookup_result=None)

    assert store.status == "manual_review"
    assert store.error_message == f"unsupported_provider_status_lookup:{provider_name}"
    assert delayed == []
    assert res == {"status": "completed", "processed": 0, "reconciled": 0, "requeued": 0, "escalated": 1}


def test_19_missing_signing_secret_returns_none_dispatch_auth_safely():
    with patch.dict("os.environ", {}, clear=True), \
         patch("app.services.whatsapp_gateway_client.resolve_gateway_api_key", return_value=None):
        tok = build_dispatch_auth_token("p1", "m1", "disp:p1:m1", 1, 9999999999999, secret="")
    assert tok is None


@pytest.mark.asyncio
async def test_21_synchronous_message_service_acquires_lease_before_send():
    from app.core.context import TenantContext
    from app.domains.integrations.models import IntegrationProvider
    from app.domains.messages.schemas import MessageSend
    from app.domains.messages.service import MessageService
    from app.domains.ai.orchestrator import AIOrchestrator

    pid, uid, cid, msg_id = uuid4(), uuid4(), uuid4(), uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    db = MagicMock()
    db.execute = AsyncMock()
    db.refresh = AsyncMock(side_effect=lambda obj: setattr(obj, "id", msg_id))
    uow = MagicMock(session=db, commit=AsyncMock(), rollback=AsyncMock(), __aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
    uow.__aenter__.return_value = uow
    payload = MessageSend(recipient={"profile_id": str(cid)}, content="sync hello", provider=IntegrationProvider.WHATSAPP)

    captured = {}

    def _capture_add(msg):
        captured["initial_status"] = msg.status
        captured["extra_data"] = dict(msg.extra_data or {})

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.services.integration_policy_service.require_integration_enabled", AsyncMock()), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.MessageRepository.add", side_effect=_capture_add), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": msg_id, "fencing_token": 1, "dispatch_id": f"disp:{pid}:{msg_id}", "lease_expires_at_ms": 1700000060000}, None))) as m_claim, \
         patch("app.services.message_dispatch_protocol.fenced_fail_message_dispatch", AsyncMock(return_value=True)) as m_fail, \
         patch("app.domains.messages.service.CanonicalAIRuntime.initialize_integrations", AsyncMock()), \
         patch.object(AIOrchestrator, "_send_message", AsyncMock(side_effect=TimeoutError("Gateway timeout 504"))):
        msg = await MessageService(uow).send_message(ctx, payload)

    assert captured["initial_status"] == "queued"
    m_claim.assert_awaited_once()
    m_fail.assert_awaited_once()
    assert m_fail.call_args.kwargs["is_uncertain"] is True
    assert msg.status == "uncertain"


def test_22_manual_review_resolution_authorizes_retry_safely():
    store = _RecoverySimDB(status="manual_review", recovery_attempts=MAX_RECOVERY_ATTEMPTS)
    res = asyncio.run(
        authorize_manual_review_retry(
            store.make_db(), store.project_id, store.id, operator_user_id="admin-1", reason="Confirmed not sent"
        )
    )
    assert res["fencing_token"] == 2
    assert res["retry_generation"] == 1
    assert res["next_dispatch_id"] == build_dispatch_id(store.project_id, store.id, retry_generation=1)
    assert store.status == "queued"
    assert store.extra_data["recovery_attempts"] == 0
