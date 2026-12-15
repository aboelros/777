"""Additional isolated security tests for AUTH-INVITE-002 review."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from app.core.security import create_access_token
from app.domains.auth.invitation_models import InvitationStatus, UserInvitation
from app.main import app
from app.services.invitation_service import InvitationService, hash_invitation_token


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/api/v1/admin/invitations", None),
        ("POST", f"/api/v1/admin/invitations/{uuid4()}/resend", None),
        ("POST", f"/api/v1/admin/invitations/{uuid4()}/revoke", None),
    ],
)
async def test_all_admin_invitation_endpoints_reject_non_admin(method, path, body):
    token = create_access_token({"sub": str(uuid4()), "role": "user"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.request(
            method,
            path,
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_validate_endpoint_never_leaks_full_email_or_token():
    raw_token = "very-secret-invitation-token-987654321"
    inv = UserInvitation(
        id=uuid4(),
        email="private.merchant@example.com",
        name="Merchant",
        role="user",
        token_hash=hash_invitation_token(raw_token),
        status=InvitationStatus.PENDING.value,
        expires_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc)
        + __import__("datetime").timedelta(hours=2),
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: inv))
    svc = InvitationService(db, email_provider=MagicMock())

    res = await svc.validate_token(raw_token)
    assert res["valid"] is True
    assert res["masked_email"] == "pr***@example.com"
    assert "private.merchant@example.com" not in str(res)
    assert raw_token not in str(res)


@pytest.mark.asyncio
async def test_validate_uses_post_and_accept_rejects_password_whitespace():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        get_resp = await client.get("/api/v1/auth/invitations/validate?token=some-token-123456789")
        assert get_resp.status_code == 405

        ws_resp = await client.post(
            "/api/v1/auth/invitations/accept",
            json={"token": "some-valid-length-token-12345", "password": " StrongPass123"},
        )
        assert ws_resp.status_code == 422
