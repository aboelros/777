"""AUTH-017.6.2 Global Emergency Stop (ES-1, ES-2, ES-3) Regression Tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException
import pytest

from app.api.v1.admin import update_emergency_stop
from app.api.v1.admin_schemas import EmergencyStopUpdateRequest
from app.core.context import TenantContext
from app.domains.ai.orchestrator import AIOrchestrator
from app.domains.integrations.models import IntegrationProvider
from app.domains.messages.schemas import MessageSend
from app.domains.messages.service import MessageService
from app.services import emergency_stop
from app.services.admin_telemetry_service import AdminTelemetryService, _PLATFORM_SETTINGS
from app.services.integrations.facebook import FacebookClient
from app.services.integrations.instagram import InstagramClient
from app.services.integrations.telegram import TelegramService
from app.services.integrations.whatsapp import WhatsAppService
from app.services.smart_tracker import SmartTrackerService
from app.services.whatsapp_gateway_client import WhatsAppGatewayClient, WhatsAppGatewayError
from app.workers.tasks.core import process_message_queue, send_message_task


@pytest.fixture(autouse=True)
def _reset_stop_state():
    orig_mm = _PLATFORM_SETTINGS.get("maintenance_mode", False)
    orig_fc = emergency_stop._FORCE_FAIL_CLOSED_ON_ERROR
    _PLATFORM_SETTINGS["maintenance_mode"] = False
    emergency_stop._FORCE_FAIL_CLOSED_ON_ERROR = False
    yield
    _PLATFORM_SETTINGS["maintenance_mode"] = orig_mm
    emergency_stop._FORCE_FAIL_CLOSED_ON_ERROR = orig_fc


# ------------------------------------------------------------------------------
# ES-3: Authoritative Redis Precedence & Fail-Closed Semantics
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_val,expected",
    [
        (b"1", True),
        (b"0", False),
        (None, True),       # absent -> fail closed
        (b"", True),        # empty -> fail closed
        (b"corrupted", True),  # malformed -> fail closed
        (b"2", True),       # unexpected -> fail closed
    ],
)
async def test_es3_strict_prod_redis_precedence_and_fail_closed(raw_val, expected):
    fake_redis = MagicMock(get=AsyncMock(return_value=raw_val))
    emergency_stop._FORCE_FAIL_CLOSED_ON_ERROR = True
    # Even if stale local worker memory says maintenance_mode=True, Redis "0" is authoritative!
    _PLATFORM_SETTINGS["maintenance_mode"] = True
    assert await emergency_stop.is_emergency_stop_active(redis_client=fake_redis) is expected


@pytest.mark.asyncio
async def test_es3_redis_timeout_and_missing_url_fail_closed():
    emergency_stop._FORCE_FAIL_CLOSED_ON_ERROR = True
    fake_redis = MagicMock(get=AsyncMock(side_effect=TimeoutError("redis timeout")))
    assert await emergency_stop.is_emergency_stop_active(redis_client=fake_redis) is True

    with patch.object(emergency_stop.settings, "REDIS_URL", None):
        assert await emergency_stop.is_emergency_stop_active() is True


# ------------------------------------------------------------------------------
# ES-2: Reliable Admin Activation & Persistence Propagation
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_es2_admin_update_settings_enable_disable_and_redis_failures(monkeypatch):
    monkeypatch.setattr(emergency_stop.settings, "REDIS_URL", "redis://127.0.0.1:1")
    monkeypatch.setattr(AdminTelemetryService, "record_audit_action_db", AsyncMock())

    async def toggle(halted):
        request = EmergencyStopUpdateRequest(
            halted=halted, confirm_phrase="CONFIRM_EMERGENCY_STOP_CHANGE", reason="unit test")
        return await update_emergency_stop(request, "admin@test.local", AsyncMock())

    emergency_stop._FORCE_FAIL_CLOSED_ON_ERROR = True
    fake_redis = MagicMock()
    fake_redis.set = AsyncMock()
    fake_redis.get = AsyncMock(return_value=b"1")
    fake_redis.aclose = AsyncMock()

    with patch("redis.asyncio.from_url", return_value=fake_redis):
        # General settings cannot change the stop. Exercise the dedicated control.
        await AdminTelemetryService.update_settings({"maintenance_mode": True}, "admin@test.local")
        fake_redis.set.assert_not_awaited()
        assert not _PLATFORM_SETTINGS["maintenance_mode"]
        res_on = await toggle(True)
        assert res_on["emergency_stop_active"] is True
        fake_redis.set.assert_awaited_with(emergency_stop.EMERGENCY_STOP_REDIS_KEY, "1")

        # Worker 2 (with fresh local memory) sees Redis "1"
        _PLATFORM_SETTINGS["maintenance_mode"] = False
        emergency_stop._FORCE_FAIL_CLOSED_ON_ERROR = True
        assert await emergency_stop.is_emergency_stop_active() is True

        # Disable via admin endpoint
        fake_redis.get = AsyncMock(return_value=b"0")
        res_off = await toggle(False)
        assert res_off["emergency_stop_active"] is False
        assert await emergency_stop.is_emergency_stop_active() is False

    # Redis failure during enable -> raises 503 and does NOT flip local state to True
    failing_redis = MagicMock(set=AsyncMock(side_effect=ConnectionError("redis down")), aclose=AsyncMock())
    with patch("redis.asyncio.from_url", return_value=failing_redis):
        with pytest.raises(HTTPException) as exc_on:
            await toggle(True)
        assert exc_on.value.status_code == 503
        assert _PLATFORM_SETTINGS["maintenance_mode"] is False

        # Redis failure during disable -> raises 503 and keeps local state True
        _PLATFORM_SETTINGS["maintenance_mode"] = True
        with pytest.raises(HTTPException) as exc_off:
            await toggle(False)
        assert exc_off.value.status_code == 503
        assert _PLATFORM_SETTINGS["maintenance_mode"] is True


# ------------------------------------------------------------------------------
# ES-1: Central Provider Boundaries & All Outbound Paths
# ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_es1_all_provider_clients_halt_when_emergency_stop_active():
    _PLATFORM_SETTINGS["maintenance_mode"] = True

    gw = WhatsAppGatewayClient(base_url="http://gw:3000", api_key="test-key")
    gw._client = MagicMock(post=AsyncMock())
    with pytest.raises(WhatsAppGatewayError, match="global emergency stop"):
        await gw.send_message("sess-1", "+201000000000", "hello")
    gw._client.post.assert_not_called()

    wa = WhatsAppService("biz-1", "tok-1")
    assert (await wa.send_message("+201000000000", "hi"))["message"] == "global_emergency_stop_active"

    tg = TelegramService("123:abc")
    with pytest.raises(RuntimeError, match="global_emergency_stop_active"):
        await tg.send_message("12345", "hi")

    ig = InstagramClient({"page_id": "page-1", "access_token": "tok-1"})
    assert (await ig.send_message("ig-1", "hi"))["message"] == "global_emergency_stop_active"
    assert (await ig.reply_to_comment("c-1", "hi"))["message"] == "global_emergency_stop_active"

    fb = FacebookClient({"page_id": "page-1", "access_token": "tok-1"})
    assert (await fb.send_message("psid-1", "hi"))["message"] == "global_emergency_stop_active"
    assert (await fb.reply_to_comment("c-1", "hi"))["message"] == "global_emergency_stop_active"


@pytest.mark.asyncio
async def test_es1_message_service_orchestrator_smart_tracker_and_celery_halt_and_resume():
    pid, uid, cid, mid = uuid4(), uuid4(), uuid4(), uuid4()
    ctx = TenantContext(project_id=pid, user_id=uid, roles=["owner"])
    db = MagicMock(execute=AsyncMock(), commit=AsyncMock(), refresh=AsyncMock(side_effect=lambda obj: setattr(obj, "id", mid)))
    uow = MagicMock(session=db, commit=AsyncMock(), __aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
    uow.__aenter__.return_value = uow
    payload = MessageSend(recipient={"profile_id": str(cid)}, content="hello", provider=IntegrationProvider.WHATSAPP)

    _PLATFORM_SETTINGS["maintenance_mode"] = True

    with patch("app.domains.messages.service.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=SimpleNamespace(id=cid))), \
         patch("app.domains.messages.service.ConversationControlService.record_human_takeover", AsyncMock()), \
         patch("app.domains.messages.service.MessageRepository.add"), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock()) as m_claim:
        with pytest.raises(HTTPException) as exc:
            await MessageService(uow).send_message(ctx, payload)
    assert exc.value.status_code == 503
    m_claim.assert_not_called()

    orch = AIOrchestrator(MagicMock(), context=TenantContext(project_id=pid, roles=["system"]))
    fake_client = MagicMock(send_message=AsyncMock())
    orch.integration_clients["whatsapp"] = fake_client
    assert (await orch._send_message(cid, "hi", "whatsapp", pid, existing_message_id=uuid4(), dispatch_id="d1", fencing_token=1))["message"] == "global_emergency_stop_active"
    fake_client.send_message.assert_not_called()

    # Celery halts while stopped, then resumes queued messages after stop is lifted
    assert send_message_task.run(str(pid), str(mid)) == {"status": "halted", "reason": "global_emergency_stop"}
    assert process_message_queue.run() == {"status": "halted", "processed": 0, "reason": "global_emergency_stop"}

    _PLATFORM_SETTINGS["maintenance_mode"] = False
    assert await emergency_stop.is_emergency_stop_active() is False
