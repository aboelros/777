"""Tests for AUTH-INVITE-014 Email Verification Challenge & Closure Audit."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from fastapi import HTTPException
import httpx
import pytest

from app.core.database import get_db
from app.core.security import get_password_hash
from app.domains.auth.invitation_models import InvitationStatus, UserEmailVerification
from app.domains.auth.models import UserRole
from app.main import app
from app.services.email_delivery import EmailDeliveryError
from app.services.email_verification_service import EmailVerificationService
from app.services.invitation_service import hash_invitation_token


def _mock_db():
    db = AsyncMock()
    db.added = []
    db.add = lambda obj: db.added.append(obj)
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_request_verification_fails_closed_without_smtp():
    db = _mock_db()
    provider = MagicMock()
    provider.validate_configured = MagicMock(side_effect=EmailDeliveryError("SMTP missing"))
    svc = EmailVerificationService(db, email_provider=provider)
    with pytest.raises(HTTPException) as exc:
        await svc.request_verification("pending@example.com")
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_request_verification_enumeration_resistance_and_resend():
    provider = MagicMock()
    provider.validate_configured = MagicMock()
    provider.send_verification_email = AsyncMock()

    # Unknown email -> generic response, no email sent
    db1 = _mock_db()
    db1.execute = AsyncMock(return_value=SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: None)))
    res_unknown = await EmailVerificationService(db1, email_provider=provider).request_verification("none@example.com")
    assert res_unknown["status"] == "accepted"
    provider.send_verification_email.assert_not_called()

    # Pending invited user -> creates hashed challenge and sends email
    uid = uuid4()
    db2 = _mock_db()
    db2.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: {"id": uid, "email": "u@example.com", "is_active": False})),
            SimpleNamespace(first=lambda: (uuid4(),)),  # consumed invitation exists
            SimpleNamespace(),  # revoke prior pending challenges
        ]
    )
    res_ok = await EmailVerificationService(db2, email_provider=provider).request_verification("u@example.com")
    assert res_ok == res_unknown
    provider.send_verification_email.assert_awaited_once()
    sent_url = provider.send_verification_email.call_args.kwargs["verify_url"]
    raw_tok = sent_url.split("token=")[1]
    assert db2.added[0].token_hash == hash_invitation_token(raw_tok)
    assert db2.added[0].token_hash != raw_tok


@pytest.mark.asyncio
async def test_verify_email_atomic_activation_replay_expiry_and_login():
    uid = uuid4()
    verif_id = uuid4()
    raw_tok = "verify-email-secret-token-123456789"
    db = _mock_db()
    consumed = UserEmailVerification(
        id=verif_id,
        user_id=uid,
        email="u@example.com",
        token_hash=hash_invitation_token(raw_tok),
        status=InvitationStatus.CONSUMED.value,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: (verif_id, uid, "u@example.com")),  # UPDATE challenge RETURNING
            SimpleNamespace(),  # set_config
            SimpleNamespace(first=lambda: (uid, "u@example.com")),  # UPDATE users SET is_active=True RETURNING
            SimpleNamespace(scalar_one_or_none=lambda: None),  # ensure_beta_trial_subscription
            SimpleNamespace(first=lambda: None),  # Replay UPDATE challenge -> None
            SimpleNamespace(scalar_one_or_none=lambda: consumed),  # Replay lookup -> CONSUMED
        ]
    )
    svc = EmailVerificationService(db)
    res = await svc.verify_email(raw_tok)
    assert res["status"] == "verified"
    assert res["email"] == "u@example.com"

    with pytest.raises(HTTPException) as replay_exc:
        await svc.verify_email(raw_tok)
    assert replay_exc.value.status_code == 400

    # Expired token rejected
    exp_db = _mock_db()
    exp_verif = UserEmailVerification(
        id=uuid4(),
        user_id=uid,
        email="u@example.com",
        token_hash=hash_invitation_token(raw_tok),
        status=InvitationStatus.PENDING.value,
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    exp_db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: None),
            SimpleNamespace(scalar_one_or_none=lambda: exp_verif),
        ]
    )
    with pytest.raises(HTTPException) as exp_exc:
        await EmailVerificationService(exp_db).verify_email(raw_tok)
    assert exp_exc.value.status_code == 400
    assert "expired" in exp_exc.value.detail.lower()

    # Verified account can now log in
    login_db = _mock_db()
    login_db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: {
                "id": uid,
                "email": "u@example.com",
                "password_hash": get_password_hash("StrongPassword123"),
                "role": UserRole.USER,
                "is_active": True,
            })),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
        ]
    )
    app.dependency_overrides[get_db] = lambda: login_db
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            login_resp = await client.post("/api/v1/auth/login", json={"email": "u@example.com", "password": "StrongPassword123"})
        assert login_resp.status_code == 200
        assert "access_token" in login_resp.json()
    finally:
        app.dependency_overrides.clear()
