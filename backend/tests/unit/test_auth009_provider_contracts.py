"""Unit tests for AUTH-009 WhatsApp provider & delivery contract fixes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.services.integrations.whatsapp_baileys import WhatsAppBaileysService
from app.services.webhook_adapters import MetaAdapter
from app.services.webhook_domain import EventType, WebhookEvent
from app.services.webhook_gateway import WebhookGateway
from app.services.whatsapp_gateway_client import WhatsAppGatewayClient, WhatsAppGatewayError


def test_baileys_normalize_send_response_fails_closed_on_missing_id():
    with pytest.raises(WhatsAppGatewayError, match="missing message ID"):
        WhatsAppBaileysService._normalize_send_response({"status": "sent"})


def test_baileys_normalize_send_response_promotes_message_id():
    res = WhatsAppBaileysService._normalize_send_response({"status": "sent", "message_id": "wamid.123"})
    assert res["id"] == "wamid.123"


@pytest.mark.asyncio
async def test_gateway_client_send_message_fails_closed_on_missing_id():
    client = WhatsAppGatewayClient(base_url="http://localhost:3000", api_key="test-key")
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json = MagicMock(return_value={"status": "sent"})
    client._client.post = AsyncMock(return_value=mock_resp)
    try:
        with pytest.raises(WhatsAppGatewayError, match="missing message ID"):
            await client.send_message(session_id="sess-1", to="201000000000@s.whatsapp.net", message="hi")
    finally:
        await client.aclose()


def test_meta_adapter_normalize_events_handles_multi_status_array():
    adapter = MetaAdapter()
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "biz-1",
            "changes": [{
                "value": {
                    "metadata": {"phone_number_id": "pn-1"},
                    "statuses": [
                        {"id": "wamid.1", "status": "sent", "timestamp": "1730000001", "recipient_id": "2010"},
                        {"id": "wamid.2", "status": "delivered", "timestamp": "1730000002", "recipient_id": "2011"},
                        {"id": "wamid.3", "status": "read", "timestamp": "1730000003", "recipient_id": "2012"},
                    ],
                }
            }],
        }],
    }
    events = adapter.normalize_events(payload)
    assert len(events) == 3
    assert [e.payload["provider_message_id"] for e in events] == ["wamid.1", "wamid.2", "wamid.3"]
    assert [e.event_type for e in events] == [
        EventType.MESSAGE_STATUS_UPDATED,
        EventType.MESSAGE_DELIVERED,
        EventType.MESSAGE_READ,
    ]


@pytest.mark.asyncio
async def test_handle_status_event_safe_with_duplicate_external_ids():
    db = MagicMock()
    msg1 = SimpleNamespace(status="sent", is_read=False)
    msg2 = SimpleNamespace(status="read", is_read=True)
    scalars_mock = MagicMock()
    scalars_mock.all = MagicMock(return_value=[msg1, msg2])
    exec_result = MagicMock()
    exec_result.scalars = MagicMock(return_value=scalars_mock)
    db.execute = AsyncMock(return_value=exec_result)
    db.commit = AsyncMock()

    gw = WebhookGateway(db=db, background_tasks=MagicMock())
    event = WebhookEvent(
        event_id="status_wamid.1_delivered",
        event_type=EventType.MESSAGE_DELIVERED,
        timestamp="2026-11-26T00:00:00",
        platform="meta",
        channel="whatsapp",
        project_id=uuid4(),
        sender_id="2010",
        payload={"provider_message_id": "wamid.1", "status": "delivered"},
        raw_data={},
    )
    await gw._handle_status_event(event)
    assert msg1.status == "delivered"
    assert msg2.status == "read"
    db.commit.assert_awaited_once()
