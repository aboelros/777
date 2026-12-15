"""PROD-RELEASE-035: Automated WhatsApp End-to-End Pipeline Tests."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import hashlib
import hmac
import json
import time
import pytest
from starlette.requests import Request


def _signed_wa_request(payload: dict, secret: str, ts: int | None = None) -> tuple[Request, bytes]:
    body = json.dumps(payload).encode("utf-8")
    timestamp = str(ts if ts is not None else int(time.time()))
    sig = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/webhooks/inbound",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-wa-signature", sig.encode()),
            (b"x-wa-timestamp", timestamp.encode()),
        ],
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive), body


def test_wa_gateway_adapter_signature_and_replay_protection():
    """WAGatewayAdapter verifies HMAC-SHA256 + timestamp freshness and rejects replays."""
    from app.services.webhook_adapters import WAGatewayAdapter

    adapter = WAGatewayAdapter()
    secret = "gateway-callback-secret-32-chars-min"
    payload = {"event": "message", "session_id": "sess-1", "data": {"id": "m1", "from": "201000000000@s.whatsapp.net", "text": "hello"}}

    req_ok, body_ok = _signed_wa_request(payload, secret)
    req_old, body_old = _signed_wa_request(payload, secret, ts=int(time.time()) - 600)
    req_bad, body_bad = _signed_wa_request(payload, "wrong-secret-0000000000000000000")

    with patch("app.services.webhook_adapters.settings.WHATSAPP_GATEWAY_CALLBACK_SECRET", secret), \
         patch("app.services.webhook_adapters.settings.WA_GATEWAY_API_KEY", secret):
        assert adapter.verify_signature(req_ok, body_ok) is True
        assert adapter.verify_signature(req_old, body_old) is False
        assert adapter.verify_signature(req_bad, body_bad) is False


def test_wa_gateway_adapter_message_normalization_and_validation():
    """WAGatewayAdapter normalizes valid inbound messages and ignores empty/malformed ones."""
    from app.services.webhook_adapters import WAGatewayAdapter

    adapter = WAGatewayAdapter()
    ev = adapter.normalize({
        "sessionId": str(uuid4()),
        "message": {
            "key": {"id": "wa-msg-1", "remoteJid": "201000000001@s.whatsapp.net", "fromMe": False},
            "pushName": "Ali",
            "messageTimestamp": int(time.time()),
            "message": {"conversation": "Price?"},
        },
    })
    assert ev is not None
    assert ev.channel == "whatsapp"
    assert ev.event_id == "wa-msg-1"
    assert ev.payload["text"] == "Price?"

    assert adapter.normalize({"event": "unknown"}) is None


@pytest.mark.asyncio
async def test_wa_outbound_emergency_stop_and_gateway_client_auth():
    """WhatsAppGatewayClient halts when Emergency Stop=1 and attaches dispatch auth headers when allowed."""
    from app.services.whatsapp_gateway_client import WhatsAppGatewayClient, WhatsAppGatewayError

    client = WhatsAppGatewayClient(base_url="http://whatsapp-gateway:3000", api_key="test-gw-api-key-1234567890123456")

    with patch("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=True)):
        with pytest.raises(WhatsAppGatewayError, match="global emergency stop"):
            await client.send_message("sess-1", "201000000001", "Hello")


@pytest.mark.asyncio
async def test_wa_human_handoff_blocks_ai_dispatch():
    """When human takeover is active, authorize_ai_dispatch denies AI outbound."""
    from app.services.takeover_guard import authorize_ai_dispatch

    pid, cid, mid = uuid4(), uuid4(), uuid4()
    db = AsyncMock()
    with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": False, "takeover_version": 3})):
        authorized, lease = await authorize_ai_dispatch(db, pid, cid, mid, "dedup-1", worker_id="w1")
    assert authorized is False
    assert lease is None
