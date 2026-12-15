"""Tests for AUTH-INVITE-013 Admin Manual Invitation Mode & Email Verification Semantics."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.core.database import get_auth_db, get_db
from app.core.security import create_access_token, get_password_hash
from app.domains.auth.invitation_models import InvitationStatus, UserInvitation
from app.domains.auth.models import UserRole
from app.main import app
from app.services.invitation_service import InvitationService


def _mock_db():
    db = AsyncMock()
    db.added = []
    db.add = lambda obj: db.added.append(obj)
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_manual_invitation_unauth_and_non_admin_rejected():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        unauth = await client.post("/api/v1/admin/invitations", json={"email": "m@example.com", "delivery_mode": "manual"})
        assert unauth.status_code == 401
        user_tok = create_access_token({"sub": str(uuid4()), "role": "user"})
        non_admin = await client.post(
            "/api/v1/admin/invitations",
            json={"email": "m@example.com", "delivery_mode": "manual"},
            headers={"Authorization": f"Bearer {user_tok}"},
        )
        assert non_admin.status_code == 403


@pytest.mark.asyncio
async def test_manual_invitation_returns_url_once_and_list_hides_token():
    db = _mock_db()
    inv_id = uuid4()
    now = datetime.now(timezone.utc)
    stored = UserInvitation(
        id=inv_id,
        email="manual@example.com",
        name="Manual User",
        role="user",
        delivery_mode="manual",
        token_hash="h" * 64,
        status=InvitationStatus.PENDING.value,
        expires_at=now + timedelta(hours=24),
        created_at=now,
    )
    db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: None),  # _user_exists_by_email
            SimpleNamespace(scalar_one_or_none=lambda: None),  # active_inv
            SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [stored])),  # list_invitations
        ]
    )

    def _refresh_side_effect(obj):
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now

    db.refresh = AsyncMock(side_effect=_refresh_side_effect)
    app.dependency_overrides[get_auth_db] = lambda: db
    admin_tok = create_access_token({"sub": str(uuid4()), "role": "admin"})
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            create_resp = await client.post(
                "/api/v1/admin/invitations",
                json={"email": "manual@example.com", "name": "Manual User", "delivery_mode": "manual"},
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            assert create_resp.status_code == 201
            body = create_resp.json()
            assert body["delivery_mode"] == "manual"
            assert body["email_sent"] is False
            assert body["accept_url"] and "token=" in body["accept_url"]
            raw_tok = body["accept_url"].split("token=")[1]
            assert db.added[0].token_hash != raw_tok

            list_resp = await client.get(
                "/api/v1/admin/invitations",
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            assert list_resp.status_code == 200
            list_body = list_resp.json()
            assert "accept_url" not in list_body[0]
            assert "token_hash" not in list_body[0]
            assert raw_tok not in str(list_body)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_manual_invitation_accept_keeps_account_unverified_and_login_restricted():
    raw_token = "manual-invitation-secret-token-123456"
    inv_id = uuid4()
    db = _mock_db()
    db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: (inv_id, "unverified@example.com", "Manual", "user", "manual")),
            SimpleNamespace(first=lambda: None),  # _user_exists_by_email
            SimpleNamespace(),  # set_config
            SimpleNamespace(),  # update consumed_user_id
            SimpleNamespace(scalar_one_or_none=lambda: None),  # ensure_beta_trial_subscription
        ]
    )
    svc = InvitationService(db)
    user = await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")
    assert user.is_active is False

    # Unverified manual account must be blocked from login
    login_db = _mock_db()
    login_db.execute = AsyncMock(
        return_value=SimpleNamespace(
            mappings=lambda: SimpleNamespace(
                first=lambda: {
                    "id": user.id,
                    "email": user.email,
                    "password_hash": get_password_hash("StrongPassword123"),
                    "role": UserRole.USER,
                    "is_active": False,
                }
            )
        )
    )
    app.dependency_overrides[get_db] = lambda: login_db
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/auth/login",
                json={"email": "unverified@example.com", "password": "StrongPassword123"},
            )
        assert resp.status_code == 400
        assert "inactive" in resp.json()["detail"].lower()
    finally:
        app.dependency_overrides.clear()
