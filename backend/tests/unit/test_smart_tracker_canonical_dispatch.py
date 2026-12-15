"""AUTH-017.2.8.2 SmartTracker Canonical Dispatch Remediation Tests.

Note: Live PostgreSQL is unavailable in unit tests; SQL operations (atomic_claim_message_dispatch,
fenced_complete_message_dispatch, fenced_fail_message_dispatch) are mocked or simulated.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import NAMESPACE_DNS, uuid4, uuid5

import pytest

from app.core.config import settings
from app.core.context import TenantContext
from app.domains.ai.service_live_runtime import CanonicalAIRuntime
from app.services.message_dispatch_protocol import build_dispatch_id
from app.services.smart_tracker import SmartTrackerService


def _make_fixtures(pid=None, cid=None, oid=None):
    pid = pid or uuid4()
    cid = cid or uuid4()
    oid = oid or uuid4()
    project = SimpleNamespace(id=pid, owner_id=uuid4(), name="Shop", extra_data={})
    order = SimpleNamespace(
        id=oid,
        project_id=pid,
        customer_id=cid,
        customer={"name": "Sara"},
        provider="whatsapp",
        status="confirmed",
        items=[],
        extra_data={},
    )
    rule = {"id": "rule-1", "trigger_status": "confirmed", "delay_hours": 2, "message_template": "Check in"}
    return pid, cid, oid, project, order, rule


def _make_tdb(existing_msg=None):
    tdb = MagicMock()
    tdb.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=existing_msg)))
    tdb.add = MagicMock()
    tdb.commit = AsyncMock()
    tdb.rollback = AsyncMock()
    return tdb


@pytest.fixture(autouse=True)
def _stub_quota_meter_for_dispatch_tests():
    """Keep the dispatch tests focused on fencing; quota tests cover reservations."""
    async def _generate(primary, fallback, owner, **kwargs):
        return primary, await primary.generate_response(**kwargs)

    meter = SimpleNamespace(generate=AsyncMock(side_effect=_generate))
    with patch("app.services.subscription_service.SubscriptionService.meter", return_value=meter):
        yield meter


@pytest.mark.asyncio
async def test_smart_tracker_quota_denial_does_not_persist_or_send(_stub_quota_meter_for_dispatch_tests):
    from app.services.beta_quota import QuotaDenied

    pid, cid, oid, project, order, rule = _make_fixtures()
    tdb = _make_tdb()
    runtime = MagicMock(gemini=MagicMock(), openrouter=MagicMock(), _send_message=AsyncMock())
    _stub_quota_meter_for_dispatch_tests.generate.side_effect = QuotaDenied("quota_exhausted")

    with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})):
        await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)

    _stub_quota_meter_for_dispatch_tests.generate.assert_awaited_once()
    tdb.add.assert_not_called()
    tdb.commit.assert_not_awaited()
    runtime._send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_smart_tracker_excluded_channel_skips_generation(_stub_quota_meter_for_dispatch_tests):
    pid, cid, oid, project, order, rule = _make_fixtures()
    rule["channel"] = "tiktok"
    tdb = _make_tdb()
    runtime = MagicMock(gemini=MagicMock(), openrouter=MagicMock(), _send_message=AsyncMock())

    with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})):
        await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)

    _stub_quota_meter_for_dispatch_tests.generate.assert_not_awaited()
    tdb.add.assert_not_called()
    runtime._send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["instagram", "facebook"])
async def test_smart_tracker_preserves_supported_order_channel(channel):
    pid, cid, oid, project, order, rule = _make_fixtures()
    order.provider = channel
    tdb = _make_tdb()
    message_id = uuid5(NAMESPACE_DNS, f"smart:{pid}:{oid}:rule-1")
    runtime = MagicMock(
        gemini=MagicMock(generate_response=AsyncMock(return_value={"text": "Follow up"})),
        _send_message=AsyncMock(return_value={"status": "success", "id": "provider-1"}),
        clear_turn_context=MagicMock(),
    )

    with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})), \
         patch("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True)), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": message_id, "fencing_token": 1, "dispatch_id": build_dispatch_id(pid, message_id)}, None))), \
         patch("app.services.message_dispatch_protocol.fenced_complete_message_dispatch", AsyncMock(return_value=True)):
        await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)

    assert tdb.add.call_args_list[0].args[0].platform == channel
    assert runtime._send_message.await_args.kwargs["channel"] == channel


@pytest.mark.asyncio
async def test_st_01_to_09_real_runtime_to_orchestrator_whatsapp_client_integration():
    """End-to-end SmartTracker -> CanonicalAIRuntime -> AIOrchestrator -> mock WhatsApp client."""
    pid, cid, oid, project, order, rule = _make_fixtures()
    tdb = _make_tdb(existing_msg=None)
    expected_mid = uuid5(NAMESPACE_DNS, f"smart:{pid}:{oid}:rule-1")
    expected_disp_id = build_dispatch_id(pid, expected_mid)
    call_order = []

    async def _commit_side_effect():
        call_order.append("db_commit")

    tdb.commit = AsyncMock(side_effect=_commit_side_effect)

    runtime = CanonicalAIRuntime(tdb, context=TenantContext(project_id=pid, roles=["system"]))
    runtime.gemini = MagicMock(generate_response=AsyncMock(return_value={"text": "Hi Sara, how is your order?"}))
    runtime.clear_turn_context = MagicMock(wraps=runtime.clear_turn_context)

    mock_gw_client = MagicMock()
    mock_gw_client.client = MagicMock()  # Matches WhatsAppBaileysService.client check in AIOrchestrator

    async def _client_send(platform_id, message, **kwargs):
        call_order.append("provider_send")
        return {"status": "success", "id": "wamid-st-1"}

    mock_gw_client.send_message = AsyncMock(side_effect=_client_send)
    runtime.integration_clients["whatsapp"] = mock_gw_client

    cust_profile = SimpleNamespace(
        id=cid, project_id=pid, customer_id="201000000001", platform_accounts={"whatsapp": "201000000001"}
    )

    async def _claim(*args, **kwargs):
        call_order.append("atomic_claim")
        return True, {"id": expected_mid, "fencing_token": 4, "dispatch_id": expected_disp_id, "lease_expires_at_ms": 1700000090000}, None

    orig_key = settings.WA_GATEWAY_API_KEY
    settings.WA_GATEWAY_API_KEY = "test-smart-tracker-hmac-secret-123456"
    try:
        with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 3})), \
             patch("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True)), \
             patch("app.services.integrations.whatsapp_transport.pin_transport", AsyncMock(return_value=True)), \
             patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context", AsyncMock(return_value=cust_profile)), \
             patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(side_effect=_claim)), \
             patch("app.services.message_dispatch_protocol.fenced_complete_message_dispatch", AsyncMock(return_value=True)) as m_complete:
            await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)
    finally:
        settings.WA_GATEWAY_API_KEY = orig_key

    # 1. Message persisted & committed BEFORE atomic_claim & provider_send
    assert call_order[:3] == ["db_commit", "atomic_claim", "provider_send"]
    added_msg = tdb.add.call_args_list[0].args[0]
    assert added_msg.id == expected_mid
    assert added_msg.status == "queued"
    assert added_msg.extra_data["takeover_version"] == 3

    # 2. Exact dispatch_id, dispatch_auth, fencing_token reached WhatsApp client
    gw_kwargs = mock_gw_client.send_message.call_args.kwargs
    assert gw_kwargs["dispatch_id"] == expected_disp_id
    assert gw_kwargs["fencing_token"] == 4
    assert gw_kwargs["dispatch_auth"]
    m_complete.assert_awaited_once_with(
        db=tdb, project_id=pid, message_id=expected_mid, fencing_token=4, external_id="wamid-st-1"
    )
    assert "rule-1" in order.extra_data["processed_rules"]
    runtime.clear_turn_context.assert_called_once()


@pytest.mark.asyncio
async def test_st_10_failed_claim_zero_provider_sends():
    pid, cid, oid, project, order, rule = _make_fixtures()
    tdb = _make_tdb()
    runtime = MagicMock()
    runtime.gemini.generate_response = AsyncMock(return_value={"text": "Follow up"})
    runtime._send_message = AsyncMock()

    with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(False, None, "concurrent_lease_active"))):
        await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)

    runtime._send_message.assert_not_called()


@pytest.mark.asyncio
async def test_st_11_missing_dispatch_auth_secret_fails_closed_before_gateway():
    pid, cid, oid, project, order, rule = _make_fixtures()
    tdb = _make_tdb()
    runtime = MagicMock()
    runtime.gemini.generate_response = AsyncMock(return_value={"text": "Follow up"})
    runtime._send_message = AsyncMock()
    expected_mid = uuid5(NAMESPACE_DNS, f"smart:{pid}:{oid}:rule-1")

    with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})), \
         patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": expected_mid, "fencing_token": 1, "dispatch_id": build_dispatch_id(pid, expected_mid), "lease_expires_at_ms": 1700000090000}, None))), \
         patch("app.services.smart_tracker.build_dispatch_auth_token", return_value=None, create=True), \
         patch("app.services.whatsapp_gateway_client.build_dispatch_auth_token", return_value=None), \
         patch("app.services.message_dispatch_protocol.fenced_fail_message_dispatch", AsyncMock(return_value=True)) as m_fail:
        await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)

    runtime._send_message.assert_not_called()
    m_fail.assert_awaited_once()
    assert m_fail.call_args.kwargs["error_message"] == "missing_dispatch_auth_secret"


@pytest.mark.asyncio
async def test_st_12_repeated_events_and_concurrent_workers_only_one_claims():
    pid, cid, oid, project, order, rule = _make_fixtures()
    expected_mid = uuid5(NAMESPACE_DNS, f"smart:{pid}:{oid}:rule-1")
    existing_row = SimpleNamespace(id=expected_mid, project_id=pid, customer_id=cid, status="sent")
    tdb = _make_tdb(existing_msg=existing_row)

    claim_state = {"claimed": False}

    async def _race_claim(*args, **kwargs):
        if not claim_state["claimed"]:
            claim_state["claimed"] = True
            return True, {"id": expected_mid, "fencing_token": 1, "dispatch_id": build_dispatch_id(pid, expected_mid), "lease_expires_at_ms": 1700000090000}, None
        return False, None, "already_sent"

    rt1 = MagicMock(gemini=MagicMock(generate_response=AsyncMock(return_value={"text": "Hi"})), _send_message=AsyncMock(return_value={"status": "success", "id": "w1"}), clear_turn_context=MagicMock())
    rt2 = MagicMock(gemini=MagicMock(generate_response=AsyncMock(return_value={"text": "Hi"})), _send_message=AsyncMock(), clear_turn_context=MagicMock())

    orig_key = settings.WA_GATEWAY_API_KEY
    settings.WA_GATEWAY_API_KEY = "test-smart-tracker-hmac-secret-123456"
    try:
        with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})), \
             patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", side_effect=_race_claim), \
             patch("app.services.message_dispatch_protocol.fenced_complete_message_dispatch", AsyncMock(return_value=True)):
            await SmartTrackerService(tdb)._process_order_followup(project, order, rule, rt1, tdb)
            order.extra_data = {}  # Simulate second worker before reading processed_rules
            await SmartTrackerService(tdb)._process_order_followup(project, order, rule, rt2, tdb)
    finally:
        settings.WA_GATEWAY_API_KEY = orig_key

    rt1._send_message.assert_awaited_once()
    rt2._send_message.assert_not_called()


@pytest.mark.asyncio
async def test_st_13_provider_timeout_marks_uncertain_not_failed():
    pid, cid, oid, project, order, rule = _make_fixtures()
    tdb = _make_tdb()
    expected_mid = uuid5(NAMESPACE_DNS, f"smart:{pid}:{oid}:rule-1")
    runtime = MagicMock(
        gemini=MagicMock(generate_response=AsyncMock(return_value={"text": "Hi"})),
        _send_message=AsyncMock(return_value={"status": "uncertain", "reason": "gateway_timeout"}),
        clear_turn_context=MagicMock(),
    )

    orig_key = settings.WA_GATEWAY_API_KEY
    settings.WA_GATEWAY_API_KEY = "test-smart-tracker-hmac-secret-123456"
    try:
        with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})), \
             patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": expected_mid, "fencing_token": 1, "dispatch_id": build_dispatch_id(pid, expected_mid), "lease_expires_at_ms": 1700000090000}, None))), \
             patch("app.services.message_dispatch_protocol.fenced_fail_message_dispatch", AsyncMock(return_value=True)) as m_fail:
            await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)
    finally:
        settings.WA_GATEWAY_API_KEY = orig_key

    assert m_fail.call_args.kwargs["is_uncertain"] is True


@pytest.mark.asyncio
async def test_st_14_fenced_out_completion_does_not_mark_rule_processed():
    pid, cid, oid, project, order, rule = _make_fixtures()
    tdb = _make_tdb()
    expected_mid = uuid5(NAMESPACE_DNS, f"smart:{pid}:{oid}:rule-1")
    runtime = MagicMock(
        gemini=MagicMock(generate_response=AsyncMock(return_value={"text": "Hi"})),
        _send_message=AsyncMock(return_value={"status": "success", "id": "w1"}),
        clear_turn_context=MagicMock(),
    )

    orig_key = settings.WA_GATEWAY_API_KEY
    settings.WA_GATEWAY_API_KEY = "test-smart-tracker-hmac-secret-123456"
    try:
        with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})), \
             patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": expected_mid, "fencing_token": 1, "dispatch_id": build_dispatch_id(pid, expected_mid), "lease_expires_at_ms": 1700000090000}, None))), \
             patch("app.services.message_dispatch_protocol.fenced_complete_message_dispatch", AsyncMock(return_value=False)):
            await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)
    finally:
        settings.WA_GATEWAY_API_KEY = orig_key

    assert "rule-1" not in order.extra_data.get("processed_rules", [])


@pytest.mark.asyncio
async def test_st_15_clear_turn_context_on_cancellation():
    pid, cid, oid, project, order, rule = _make_fixtures()
    tdb = _make_tdb()
    expected_mid = uuid5(NAMESPACE_DNS, f"smart:{pid}:{oid}:rule-1")
    runtime = MagicMock(
        gemini=MagicMock(generate_response=AsyncMock(return_value={"text": "Hi"})),
        _send_message=AsyncMock(side_effect=asyncio.CancelledError()),
        clear_turn_context=MagicMock(),
    )

    orig_key = settings.WA_GATEWAY_API_KEY
    settings.WA_GATEWAY_API_KEY = "test-smart-tracker-hmac-secret-123456"
    try:
        with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})), \
             patch("app.services.message_dispatch_protocol.atomic_claim_message_dispatch", AsyncMock(return_value=(True, {"id": expected_mid, "fencing_token": 1, "dispatch_id": build_dispatch_id(pid, expected_mid), "lease_expires_at_ms": 1700000090000}, None))), \
             patch("app.services.message_dispatch_protocol.fenced_fail_message_dispatch", AsyncMock(return_value=True)) as m_fail:
            with pytest.raises(asyncio.CancelledError):
                await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)
    finally:
        settings.WA_GATEWAY_API_KEY = orig_key

    assert m_fail.call_args.kwargs["is_uncertain"] is True
    runtime.clear_turn_context.assert_called_once()


@pytest.mark.asyncio
async def test_st_16_cross_project_or_takeover_rejected():
    pid, cid, oid, project, order, rule = _make_fixtures()
    # Case A: cross-project deterministic message row
    wrong_proj_msg = SimpleNamespace(id=uuid5(NAMESPACE_DNS, f"smart:{pid}:{oid}:rule-1"), project_id=uuid4(), customer_id=cid)
    tdb = _make_tdb(existing_msg=wrong_proj_msg)
    runtime = MagicMock(gemini=MagicMock(generate_response=AsyncMock(return_value={"text": "Hi"})), _send_message=AsyncMock())

    with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})):
        await SmartTrackerService(tdb)._process_order_followup(project, order, rule, runtime, tdb)
    runtime._send_message.assert_not_called()

    # Case B: active human takeover suppresses SmartTracker
    tdb2 = _make_tdb()
    with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": False, "is_takeover": True, "takeover_version": 4})):
        await SmartTrackerService(tdb2)._process_order_followup(project, order, rule, runtime, tdb2)
    runtime._send_message.assert_not_called()
