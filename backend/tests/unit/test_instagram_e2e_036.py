"""PROD-RELEASE-036: Automated Instagram End-to-End Pipeline Tests."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import hashlib
import hmac
import json
import pytest
from starlette.requests import Request


def _signed_ig_request(payload: dict, secret: str) -> tuple[Request, bytes]:
    body = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/webhooks/instagram",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-hub-signature-256", sig.encode()),
        ],
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive), body


def test_instagram_webhook_normalization_and_attribution_fields():
    """MetaAdapter normalizes Instagram DM messaging events with ig_account_id for tenant attribution."""
    from app.services.webhook_adapters import MetaAdapter

    adapter = MetaAdapter()
    payload = {
        "object": "instagram",
        "entry": [{
            "id": "17841400000000001",
            "time": 1733090000000,
            "messaging": [{
                "sender": {"id": "ig-user-99"},
                "recipient": {"id": "17841400000000001"},
                "timestamp": 1733090000000,
                "message": {"mid": "ig-mid-001", "text": "Is this available?"},
            }],
        }],
    }
    events = adapter.normalize_events(payload)
    assert len(events) == 1
    ev = events[0]
    assert ev.channel == "instagram"
    assert ev.event_id == "ig-mid-001"
    assert ev.sender_id == "ig-user-99"
    assert ev.payload["text"] == "Is this available?"


@pytest.mark.asyncio
async def test_instagram_inbound_rejected_when_integration_disabled():
    """WebhookGateway rejects Instagram events when integration policy is disabled."""
    from app.services.webhook_gateway import WebhookGateway

    secret = "meta-app-secret-1234567890"
    payload = {
        "object": "instagram",
        "entry": [{
            "id": "17841400000000001",
            "time": 1733090000000,
            "messaging": [{
                "sender": {"id": "ig-user-99"},
                "recipient": {"id": "17841400000000001"},
                "timestamp": 1733090000000,
                "message": {"mid": "ig-mid-002", "text": "Hi"},
            }],
        }],
    }
    req, _ = _signed_ig_request(payload, secret)
    db = AsyncMock()
    bg = MagicMock()
    gw = WebhookGateway(db, bg)
    pid = uuid4()

    with patch("app.services.webhook_adapters.settings.FACEBOOK_APP_SECRET", secret), \
         patch.object(gw.resolver, "resolve_project", AsyncMock(return_value=pid)), \
         patch("app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=False)):
        with pytest.raises(Exception) as exc:
            await gw.handle_inbound(req)

    assert exc.value.status_code == 403
    assert "disabled" in str(exc.value.detail).lower()


@pytest.mark.asyncio
async def test_instagram_outbound_emergency_stop_token_expiry_and_rate_limit():
    """InstagramClient halts under Emergency Stop and handles 401 token expiry / 429 rate limits safely."""
    from app.services.integrations.instagram import InstagramClient

    client = InstagramClient({"page_id": "17841400000000001", "access_token": "ig-tok-xyz"})

    # 1. Emergency Stop
    with patch("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=True)):
        res_stop = await client.send_message("ig-user-99", "Hello")
    assert res_stop == {"status": "error", "message": "global_emergency_stop_active"}

    # 2. Token expiration (401) / Rate limit (429) handled without unhandled exception
    for status_code, body_txt in [(401, '{"error":{"code":190,"message":"Session has expired"}}'), (429, '{"error":{"code":4,"message":"Rate limit"}}')]:
        mock_resp = AsyncMock()
        mock_resp.status = status_code
        mock_resp.text = AsyncMock(return_value=body_txt)
        mock_cm = AsyncMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.post = MagicMock(return_value=mock_cm)
        mock_sess_cm = AsyncMock()
        mock_sess_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_sess_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=False)), \
             patch("aiohttp.ClientSession", return_value=mock_sess_cm):
            res = await client.send_message("ig-user-99", "Hello")
        assert res["status"] == "error"
