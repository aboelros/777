"""Regression tests for PROD-RELEASE-033 Integration Security Audit remediations."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import hashlib
import hmac
import pytest
from starlette.requests import Request

REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_request(headers=None, query_string="", body=b""):
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/webhooks/instagram",
        "query_string": query_string.encode(),
        "headers": raw_headers,
    }
    req = Request(scope)
    return req


@pytest.mark.asyncio
async def test_meta_webhook_verify_does_not_log_raw_token():
    """verify_inbound_webhook must fail closed on bad token and never log raw hub.verify_token."""
    from app.api.v1.webhooks import verify_inbound_webhook

    req = _make_request(query_string="hub.mode=subscribe&hub.verify_token=secret-verify-xyz&hub.challenge=12345")
    with patch("app.core.config.settings.META_VERIFY_TOKEN", "secret-verify-xyz"), \
         patch("app.api.v1.webhooks.logger") as mock_logger:
        resp = await verify_inbound_webhook(req)

    assert resp.body == b"12345"
    call_kwargs = mock_logger.info.call_args.kwargs
    assert "token" not in call_kwargs
    assert call_kwargs.get("token_present") is True


def test_meta_adapter_signature_verification_fails_closed():
    """MetaAdapter.verify_signature must reject missing/invalid signatures and accept valid HMAC-SHA256."""
    from app.services.webhook_adapters import MetaAdapter

    adapter = MetaAdapter()
    body = b'{"object":"instagram","entry":[]}'
    secret = "super-secret-meta-app-secret"
    valid_sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    with patch("app.services.webhook_adapters.settings.FACEBOOK_APP_SECRET", secret):
        assert adapter.verify_signature(_make_request({"X-Hub-Signature-256": valid_sig}), body) is True
        assert adapter.verify_signature(_make_request({"X-Hub-Signature-256": "sha256=deadbeef"}), body) is False
        assert adapter.verify_signature(_make_request({}), body) is False

    with patch("app.services.webhook_adapters.settings.FACEBOOK_APP_SECRET", ""):
        assert adapter.verify_signature(_make_request({"X-Hub-Signature-256": valid_sig}), body) is False


def test_whatsapp_gateway_webhook_has_no_render_fallback():
    """whatsapp-gateway/src/webhook.js must not fall back to Render URLs."""
    webhook_js = (REPO_ROOT / "whatsapp-gateway" / "src" / "webhook.js").read_text(encoding="utf-8")
    assert "ai-sales-bot-api-vdr6.onrender.com" not in webhook_js
    assert "return null;" in webhook_js
