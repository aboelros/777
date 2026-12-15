"""Exercise real Meta clients against local HTTP doubles only."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.domains.ai.service_live_runtime import CanonicalAIRuntime
from app.services.integrations.facebook import FacebookClient
from app.services.integrations.instagram import InstagramClient


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [FacebookClient, InstagramClient])
@pytest.mark.parametrize("operation", ["send_message", "reply_to_comment"])
@pytest.mark.parametrize("code,body,expected", [
    (200, {"message_id": "receipt"}, "accepted"),
    (200, {}, "unknown"),
    (200, {"id": "  "}, "unknown"),
    (401, {}, "rejected"),
    (408, {}, "unknown"),
    (503, {}, "unknown"),
    (None, {}, "unknown"),
])
async def test_delivery_evidence(monkeypatch, factory, operation, code, body, expected):
    monkeypatch.setattr("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=False))
    response = MagicMock(status=code, json=AsyncMock(return_value=body))
    attempt = AsyncMock()
    attempt.__aenter__.return_value = response
    if code is None:
        attempt.__aenter__.side_effect = TimeoutError()
    session = MagicMock()
    session.post.return_value = attempt
    wrapper = AsyncMock()
    wrapper.__aenter__.return_value = session
    monkeypatch.setattr("aiohttp.ClientSession", MagicMock(return_value=wrapper))
    client = factory({"page_id":"page", "access_token":"fixture"})
    result = await getattr(client, operation)("recipient", "test")
    session.post.assert_called_once()
    assert result["delivery"] == expected
    runtime = CanonicalAIRuntime.__new__(CanonicalAIRuntime)
    outcome = runtime._classify_send_result(result)
    assert outcome["status"] == {"accepted":"success", "rejected":"error", "unknown":"uncertain"}[expected]
    if expected == "accepted":
        assert outcome["id"] == "receipt"
