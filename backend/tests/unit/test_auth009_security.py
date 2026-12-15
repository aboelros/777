"""
AUTH-009 Send Authorization & Human Takeover Security Regression Tests.
Covers token validation, cross-tenant isolation, outbound classes, and /reset system-control security.
"""

import base64
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.core.context import TenantContext
from app.domains.ai.conversation.service_control import ConversationControlService
from app.domains.ai.service_live_runtime import CanonicalAIRuntime
from app.domains.customers.models import CustomerProfile
from app.domains.messages.models import Message


def _cm(val):
    @asynccontextmanager
    async def _ctx(*_a, **_kw):
        yield val
    return _ctx()


def _make_mock_db(scalar_result=None) -> AsyncMock:
    """Create an AsyncMock session with a valid synchronous begin_nested async context manager."""
    mock_db = AsyncMock()
    mock_nested = MagicMock()
    mock_nested.__aenter__ = AsyncMock(return_value=None)
    mock_nested.__aexit__ = AsyncMock(return_value=False)
    mock_db.begin_nested = MagicMock(return_value=mock_nested)
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = scalar_result
    mock_db.execute = AsyncMock(return_value=mock_res)
    mock_db.add = MagicMock()
    return mock_db


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_token,expected_reason", [
    (None, "missing_send_token"),
    ("", "missing_send_token"),
])
async def test_missing_send_token_rejected(bad_token, expected_reason):
    """Missing or empty send tokens must fail closed."""
    ok, reason = await ConversationControlService.validate_and_consume_token(
        _make_mock_db(), bad_token, uuid4(), uuid4()
    )
    assert ok is False
    assert reason == expected_reason


@pytest.mark.asyncio
async def test_tampered_token_signature_rejected():
    """Tokens with modified payloads or invalid HMAC signatures must be rejected."""
    project_id, customer_id = uuid4(), uuid4()
    token = ConversationControlService.issue_ai_send_token(
        project_id=project_id, customer_id=customer_id, channel="whatsapp", takeover_version=1
    )
    envelope = json.loads(base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8"))
    envelope["p"]["takeover_version"] = 999
    tampered = base64.urlsafe_b64encode(json.dumps(envelope).encode("utf-8")).decode("utf-8")

    ok, reason = await ConversationControlService.validate_and_consume_token(
        _make_mock_db(), tampered, project_id, customer_id
    )
    assert ok is False
    assert reason == "invalid_token_signature"


@pytest.mark.asyncio
async def test_expired_and_reused_token_rejected():
    """Expired tokens and DB-level duplicate token consumption must both be rejected."""
    project_id, customer_id = uuid4(), uuid4()
    expired = ConversationControlService.issue_ai_send_token(
        project_id=project_id, customer_id=customer_id, channel="telegram", takeover_version=1, ttl_seconds=-10
    )
    ok_exp, reason_exp = await ConversationControlService.validate_and_consume_token(
        _make_mock_db(), expired, project_id, customer_id
    )
    assert ok_exp is False
    assert reason_exp == "token_expired"

    # Simulate another worker already consuming the token in extra_data
    token = ConversationControlService.issue_ai_send_token(
        project_id=project_id, customer_id=customer_id, channel="whatsapp", takeover_version=1
    )
    tid = json.loads(base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8"))["p"]["token_id"]
    cust = CustomerProfile(
        id=customer_id, project_id=project_id, ai_enabled=True,
        extra_data={"takeover_version": 1, "consumed_tokens": [tid]},
    )
    ok_reuse, reason_reuse = await ConversationControlService.validate_and_consume_token(
        _make_mock_db(cust), token, project_id, customer_id
    )
    assert ok_reuse is False
    assert reason_reuse == "token_already_consumed"


@pytest.mark.asyncio
async def test_cross_tenant_and_cross_customer_token_rejected():
    """A token issued for one tenant/customer must not authorize another tenant/customer."""
    proj_a, proj_b = uuid4(), uuid4()
    cust_a, cust_b = uuid4(), uuid4()
    token = ConversationControlService.issue_ai_send_token(
        project_id=proj_a, customer_id=cust_a, channel="whatsapp", takeover_version=1
    )

    ok_proj, r_proj = await ConversationControlService.validate_and_consume_token(
        _make_mock_db(), token, proj_b, cust_a
    )
    ok_cust, r_cust = await ConversationControlService.validate_and_consume_token(
        _make_mock_db(), token, proj_a, cust_b
    )
    assert ok_proj is False and r_proj == "tenant_or_customer_mismatch"
    assert ok_cust is False and r_cust == "tenant_or_customer_mismatch"


@pytest.mark.asyncio
async def test_ai_outbound_send_and_media_abort_without_valid_token():
    """AI-generated text and media sends abort closed without a valid token or on takeover."""
    project_id, customer_id = uuid4(), uuid4()
    ctx = TenantContext(project_id=project_id, roles=["system"])
    mock_db = _make_mock_db()
    runtime = CanonicalAIRuntime(mock_db, context=ctx)
    runtime.bind_dispatch_lease(uuid4(), "lease-tok")
    mock_client = AsyncMock()
    runtime.integration_clients["whatsapp"] = mock_client

    with patch("app.domains.ai.service_live_runtime.tenant_database_session", side_effect=lambda _p: _cm(mock_db)):
        # AI text send without _active_send_token
        res_text = await runtime._send_message(
            customer_id=customer_id, message="AI reply", channel="whatsapp", project_id=project_id
        )
        assert res_text["status"] == "aborted"
        assert res_text["reason"] == "missing_send_token"
        mock_client.send_message.assert_not_called()

        # Media send aborted when _media_dispatch_aborted was flagged
        res_media = await runtime._send_whatsapp_media(
            customer_id=customer_id, media_url="https://example.com/a.jpg", media_type="image", project_id=project_id
        )
        assert res_media["status"] == "aborted"
        assert res_media["reason"] == "media_dispatch_previously_aborted"


@pytest.mark.asyncio
async def test_human_outbound_send_bypasses_ai_token_gate():
    """Human-generated messages (existing_message_id set) bypass the AI token gate."""
    project_id, customer_id = uuid4(), uuid4()
    mock_db = _make_mock_db(MagicMock())
    ctx = TenantContext(project_id=project_id, roles=["system"])
    runtime = CanonicalAIRuntime(mock_db, context=ctx)
    with patch("app.domains.ai.orchestrator.AIOrchestrator._send_message",
               new_callable=AsyncMock, return_value={"status": "success", "id": "human_msg_1"}) as send:
        res = await runtime._send_message(
            customer_id=customer_id, message="Operator reply", channel="whatsapp",
            project_id=project_id, existing_message_id=uuid4(),
            dispatch_id=f"disp:{project_id}:human-1", fencing_token=1,
        )
    assert res["status"] == "success"
    send.assert_awaited_once()
    assert send.await_args.kwargs["existing_message_id"] is not None


@pytest.mark.asyncio
async def test_system_control_reset_rejects_arbitrary_type_and_cross_tenant():
    """AUTH-008D: /reset system-control rejects non-allowlisted control_type and cross-tenant profiles."""
    proj_a, proj_b, customer_id = uuid4(), uuid4(), uuid4()
    ctx = TenantContext(project_id=proj_a, roles=["system"])
    runtime = CanonicalAIRuntime(_make_mock_db(), context=ctx)

    bad_ctrl = await runtime._send_system_control_message(
        customer_id=customer_id, control_type="arbitrary_prompt", channel="whatsapp", project_id=proj_a
    )
    assert bad_ctrl["status"] == "error"
    assert "Forbidden system control type" in bad_ctrl["message"]

    foreign_cust = CustomerProfile(id=customer_id, project_id=proj_b, ai_enabled=True, extra_data={"takeover_version": 1})
    with patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context",
               new_callable=AsyncMock, return_value=foreign_cust):
        cross_res = await runtime._send_system_control_message(
            customer_id=customer_id, control_type="reset_confirmation", channel="whatsapp", project_id=proj_a
        )
    assert cross_res["status"] == "error"
    assert "cross-tenant" in cross_res["message"]


@pytest.mark.asyncio
async def test_system_control_reset_respects_takeover_version_and_idempotency():
    """AUTH-008D: /reset enforces ai_enabled, expected_takeover_version, and external_id idempotency."""
    project_id, customer_id = uuid4(), uuid4()
    ctx = TenantContext(project_id=project_id, roles=["system"])

    # 1. Superseded takeover_version aborts
    cust_v2 = CustomerProfile(id=customer_id, project_id=project_id, ai_enabled=True, extra_data={"takeover_version": 2})
    runtime = CanonicalAIRuntime(_make_mock_db(), context=ctx)
    with patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context",
               new_callable=AsyncMock, return_value=cust_v2):
        res_ver = await runtime._send_system_control_message(
            customer_id=customer_id, control_type="reset_confirmation", channel="whatsapp",
            project_id=project_id, expected_takeover_version=1,
        )
    assert res_ver["status"] == "aborted"
    assert "takeover_version_superseded" in res_ver["message"]

    # 2. Duplicate external_id ignored
    existing_sys = Message(project_id=project_id, customer_id=customer_id, external_id="sys_1", content="reset")
    runtime_dup = CanonicalAIRuntime(_make_mock_db(existing_sys), context=ctx)
    with patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context",
               new_callable=AsyncMock, return_value=cust_v2):
        res_dup = await runtime_dup._send_system_control_message(
            customer_id=customer_id, control_type="reset_confirmation", channel="whatsapp",
            project_id=project_id, external_id="ext_123", expected_takeover_version=2,
        )
    assert res_dup["status"] == "duplicate_ignored"

    # 3. Valid /reset dispatches allowlisted template
    runtime_ok = CanonicalAIRuntime(_make_mock_db(None), context=ctx)
    mock_client = AsyncMock()
    mock_client.send_message.return_value = {"status": "success", "id": "reset_msg_1"}
    runtime_ok.integration_clients["telegram"] = mock_client
    cust_ok = CustomerProfile(
        id=customer_id, project_id=project_id, customer_id="tg_1", ai_enabled=True, extra_data={"takeover_version": 2}
    )
    with patch("app.domains.customers.repository.CustomerProfileRepository.get_profile_by_context",
               new_callable=AsyncMock, return_value=cust_ok), \
         patch("app.domains.integrations.repository.IntegrationRepository.get_by_provider",
               new_callable=AsyncMock, return_value=SimpleNamespace(project_id=project_id)):
        res_ok = await runtime_ok._send_system_control_message(
            customer_id=customer_id, control_type="reset_confirmation", channel="telegram",
            project_id=project_id, expected_takeover_version=2,
        )
    assert res_ok["status"] == "success"
    mock_client.send_message.assert_called_once_with(
        "tg_1", runtime_ok.SYSTEM_CONTROL_TEMPLATES["reset_confirmation"]
    )
