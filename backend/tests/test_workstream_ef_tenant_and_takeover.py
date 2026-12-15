"""Tests for Workstream E (takeover /reset bypass) and Workstream F (tenant isolation & resolver)."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid
import pytest

import app.db.models  # noqa: F401
from app.domains.ai.service_live_runtime import CanonicalAIRuntime
from app.domains.integrations.models import IntegrationStatus
from app.services.webhook_domain import WebhookEvent
from app.services.webhook_resolver import WebhookProjectResolver
from app.workers.tasks import core as core_tasks


@pytest.mark.asyncio
async def test_reset_command_bypasses_takeover_token_validation():
    """AUTH-008D closure: /reset no longer calls _send_whatsapp_message directly; routes via scoped _send_system_control_message."""
    project_id = uuid.uuid4()
    customer_id = uuid.uuid4()
    db = AsyncMock()
    db.project_id = project_id
    runtime = CanonicalAIRuntime(db=db)

    profile = SimpleNamespace(id=customer_id, project_id=project_id, ai_enabled=True)
    mock_profile_repo = MagicMock()
    mock_profile_repo.get_profile_by_context = AsyncMock(return_value=profile)

    with (
        patch("app.domains.ai.service_live_runtime.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "takeover_version": 1})),
        patch("app.domains.ai.service_live_runtime.ConversationControlService.issue_ai_send_token", return_value="tok-1"),
        patch("app.domains.ai.service_live_runtime.PersonaService.get_active_persona", AsyncMock(return_value=None)),
        patch("app.domains.customers.repository.CustomerProfileRepository", return_value=mock_profile_repo),
        patch.object(runtime, "_send_whatsapp_message", AsyncMock(return_value={"status": "success"})) as mock_wa_send,
        patch.object(runtime, "_send_system_control_message", AsyncMock(return_value={"status": "success"})) as mock_sys_send,
    ):
        result = await runtime.process_customer_message(
            customer_id=customer_id,
            message_content="/reset",
            channel="whatsapp",
            project_id=project_id,
        )

    assert result["status"] == "success"
    assert result["action"] == "reset"
    mock_wa_send.assert_not_awaited()
    mock_sys_send.assert_awaited_once()
    assert mock_sys_send.call_args.kwargs["control_type"] == "reset_confirmation"
    assert mock_sys_send.call_args.kwargs["expected_takeover_version"] == 1


def test_process_message_queue_uses_discovery_db_and_id_columns_only():
    """Verifies Task F1: process_message_queue uses discovery_db() with (Message.id, Message.project_id) only."""
    msg_id = uuid.uuid4()
    proj_id = uuid.uuid4()

    executed_statements = []
    mock_sdb = AsyncMock()

    async def fake_execute(stmt):
        executed_statements.append(stmt)
        res = MagicMock()
        res.all.return_value = [(msg_id, proj_id)] if len(executed_statements) == 1 else []
        return res

    mock_sdb.execute = fake_execute

    @asynccontextmanager
    async def fake_discovery_db():
        yield mock_sdb

    mock_global_db = MagicMock()
    mock_global_db.execute = AsyncMock(side_effect=AssertionError("global self.db must not be used"))

    task = core_tasks.process_message_queue
    with (
        patch.object(task, "_db", mock_global_db),
        patch.object(task, "discovery_db", fake_discovery_db),
        patch.object(core_tasks.send_message_task, "delay") as mock_delay,
    ):
        result = task.run()

    assert result == {"status": "completed", "processed": 1}
    mock_delay.assert_called_once_with(str(proj_id), str(msg_id))
    assert len(executed_statements) == 2
    assert "lease_expires_at" in str(executed_statements[1])
    col_names = [col.key for col in executed_statements[0].selected_columns]
    assert col_names == ["id", "project_id"]


@pytest.mark.asyncio
async def test_resolve_wa_gateway_is_read_only_and_post_hook_updates_status():
    """Verifies Task F2: read-only WA Gateway resolution does not mutate status; mark_wa_gateway_connected handles writes."""
    proj_id = uuid.uuid4()
    integ = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=proj_id,
        provider="whatsapp",
        status=IntegrationStatus.PENDING,
        extra_data={"provider": "wa_gateway", "session_id": "sess-123", "qr_url": "https://qr"},
        config={},
    )
    res_mock = MagicMock()
    res_mock.scalars.return_value.all.return_value = [integ]

    lookup_pid = None

    async def fake_execute(stmt, *args, **kwargs):
        if "resolve_webhook_project_id" in str(stmt):
            fn_res = MagicMock()
            fn_res.scalar_one_or_none.return_value = lookup_pid
            return fn_res
        return res_mock

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=fake_execute)
    db.commit = AsyncMock()

    pending_event = WebhookEvent(
        platform="wa_gateway",
        channel="whatsapp",
        event_id="evt-0",
        event_type="connection.updated",
        timestamp="2026-11-25T19:00:00Z",
        sender_id="system",
        payload={"session_id": "sess-123", "status": "connecting"},
        raw_data={},
    )
    connected_event = WebhookEvent(
        platform="wa_gateway",
        channel="whatsapp",
        event_id="evt-1",
        event_type="connection.updated",
        timestamp="2026-11-25T19:00:00Z",
        sender_id="system",
        payload={"session_id": "sess-123", "status": "connected"},
        raw_data={},
    )
    resolver = WebhookProjectResolver(db=db)

    # 1. Read-only resolution (explicit binding for non-connected event) must NOT mutate status or commit
    resolved = await resolver.resolve_project(pending_event, explicit_project_id=proj_id)
    assert resolved == str(proj_id)
    assert integ.status == IntegrationStatus.PENDING
    assert integ.extra_data["qr_url"] == "https://qr"
    db.commit.assert_not_awaited()

    # 2. Full resolve_project for connected event delegates write to mark_wa_gateway_connected
    lookup_pid = proj_id
    final_pid = await resolver.resolve_project(connected_event)
    assert final_pid == str(proj_id)
    assert integ.status == IntegrationStatus.CONNECTED
    assert integ.extra_data["qr_url"] is None
    assert integ.extra_data["last_status"] == "connected"
    db.commit.assert_awaited_once()
