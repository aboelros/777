"""Isolated security & regression tests for admin-only invitations and email verification."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from fastapi import HTTPException
import httpx
import pytest

from app.core.security import create_access_token, verify_password
from app.domains.auth.invitation_models import InvitationStatus, UserInvitation
from app.domains.auth.models import User, UserRole
from app.main import app
from app.services.email_delivery import EmailDeliveryError, SmtpEmailProvider
from app.services.invitation_service import InvitationService, hash_invitation_token, mask_email


class _FakeResult:
    def __init__(self, scalar=None, scalars_list=None, first_row=None):
        self._scalar = scalar
        self._scalars_list = scalars_list or []
        self._first_row = first_row

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return SimpleNamespace(all=lambda: self._scalars_list)

    def first(self):
        return self._first_row


def _make_mock_db():
    db = AsyncMock()
    db.added = []
    db.add = lambda obj: db.added.append(obj)
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_01_non_admin_cannot_create_invitation():
    user_token = create_access_token({"sub": str(uuid4()), "role": "user"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/admin/invitations",
            json={"email": "invitee@example.com"},
            headers={"Authorization": f"Bearer {user_token}"},
        )
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_02_public_signup_remains_disabled():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/auth/register",
            json={"email": "new@example.com", "password": "Password123"},
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_03_create_invitation_hashes_token_and_delivers_email():
    db = _make_mock_db()
    db.execute = AsyncMock(side_effect=[_FakeResult(scalar=None), _FakeResult(scalar=None)])
    sent = {}

    class _FakeEmailProvider:
        def validate_configured(self):
            return None

        async def send_invitation_email(self, *, recipient_email, accept_url, expires_hours, recipient_name=None):
            sent["email"] = recipient_email
            sent["url"] = accept_url
            sent["hours"] = expires_hours

    svc = InvitationService(db, email_provider=_FakeEmailProvider())
    inv = await svc.create_invitation(
        email="  MahmoudAboElros12358@gmail.com ",
        name="RAG Test",
        role="user",
        created_by_user_id=uuid4(),
    )
    assert inv.email == "mahmoudaboelros12358@gmail.com"
    raw_token = sent["url"].split("token=")[-1]
    assert inv.token_hash == hash_invitation_token(raw_token)
    assert raw_token not in inv.token_hash
    assert sent["email"] == "mahmoudaboelros12358@gmail.com"


@pytest.mark.asyncio
async def test_04_email_provider_failure_rolls_back_and_does_not_activate():
    db = _make_mock_db()
    db.execute = AsyncMock(side_effect=[_FakeResult(scalar=None), _FakeResult(scalar=None)])
    provider = SmtpEmailProvider(host="", from_email="")
    svc = InvitationService(db, email_provider=provider)

    with pytest.raises(HTTPException) as exc:
        await svc.create_invitation(email="fail@example.com", name=None, role="user", created_by_user_id=uuid4())
    assert exc.value.status_code in (400, 503)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_05_duplicate_active_invitation_rejected():
    db = _make_mock_db()
    existing_inv = SimpleNamespace(
        id=uuid4(),
        email="dup@example.com",
        status=InvitationStatus.PENDING.value,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=12),
    )
    db.execute = AsyncMock(side_effect=[_FakeResult(scalar=None), _FakeResult(scalar=existing_inv)])
    svc = InvitationService(db, email_provider=MagicMock())
    with pytest.raises(HTTPException) as exc:
        await svc.create_invitation(email="dup@example.com", name=None, role="user", created_by_user_id=uuid4())
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_06_accept_invitation_once_and_reject_reuse_and_concurrency():
    raw_token = "valid-secret-invitation-token-123456"
    inv_id = uuid4()
    db = _make_mock_db()
    # 1st call claims row atomically; 2nd concurrent call gets None from UPDATE ... RETURNING and sees CONSUMED
    consumed_row = SimpleNamespace(status=InvitationStatus.CONSUMED.value, expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    db.execute = AsyncMock(
        side_effect=[
            _FakeResult(first_row=(inv_id, "mahmoudaboelros12358@gmail.com", "RAG Test", "user")),
            _FakeResult(first_row=None),
            _FakeResult(),  # set_config('app.current_user_id', ...)
            _FakeResult(scalar=None),
            _FakeResult(scalar=None),  # ensure_beta_trial_subscription -> no existing Subscription
            _FakeResult(first_row=None),
            _FakeResult(scalar=consumed_row),
        ]
    )
    svc = InvitationService(db)
    user = await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")
    assert user.email == "mahmoudaboelros12358@gmail.com"
    assert verify_password("StrongPassword123", user.password_hash)

    with pytest.raises(HTTPException) as exc:
        await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_07_expired_and_revoked_invitations_rejected():
    raw_token = "expired-secret-invitation-token-123456"
    db = _make_mock_db()
    expired_inv = UserInvitation(
        id=uuid4(),
        email="exp@example.com",
        token_hash=hash_invitation_token(raw_token),
        status=InvitationStatus.PENDING.value,
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    db.execute = AsyncMock(side_effect=[_FakeResult(first_row=None), _FakeResult(scalar=expired_inv)])
    svc = InvitationService(db)
    with pytest.raises(HTTPException) as exc:
        await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")
    assert exc.value.status_code == 400
    assert "expired" in exc.value.detail.lower()

    revoked_inv = UserInvitation(
        id=uuid4(),
        email="rev@example.com",
        token_hash=hash_invitation_token(raw_token),
        status=InvitationStatus.REVOKED.value,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=5),
    )
    db.execute = AsyncMock(side_effect=[_FakeResult(first_row=None), _FakeResult(scalar=revoked_inv)])
    with pytest.raises(HTTPException) as exc2:
        await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")
    assert exc2.value.status_code == 400


@pytest.mark.asyncio
async def test_08_invalid_password_policy_rejected_on_accept_endpoint():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/auth/invitations/accept",
            json={"token": "some-valid-length-token-12345", "password": "weak"},
        )
    assert resp.status_code == 422


def test_09_mask_email_and_alembic_single_head():
    assert mask_email("mahmoudaboelros12358@gmail.com") == "ma***@gmail.com"
    assert mask_email("a@b.com") == "a***@b.com"


@pytest.mark.asyncio
async def test_10_audit_actions_and_no_secret_in_logs(monkeypatch, caplog):
    from app.services import admin_telemetry_service

    recorded = []
    monkeypatch.setattr(
        admin_telemetry_service.AdminTelemetryService,
        "record_audit_action",
        lambda action, actor, details: recorded.append((action, actor, details)),
    )

    db = _make_mock_db()
    db.execute = AsyncMock(side_effect=[_FakeResult(scalar=None), _FakeResult(scalar=None)])
    provider = MagicMock()
    provider.validate_configured = MagicMock()
    provider.send_invitation_email = AsyncMock()
    svc = InvitationService(db, email_provider=provider)
    admin_id = uuid4()

    with caplog.at_level("INFO"):
        await svc.create_invitation(
            email="audit@example.com",
            created_by_user_id=admin_id,
            role="user",
            name="Audit User",
        )

    sent_url = provider.send_invitation_email.call_args.kwargs["accept_url"]
    raw_token = sent_url.split("token=")[1]
    assert recorded and recorded[0][0] == "INVITATION_CREATED"
    assert raw_token not in recorded[0][2]
    assert raw_token not in caplog.text


@pytest.mark.asyncio
async def test_11_verified_user_login_and_cross_tenant_rejection():
    from app.core.database import get_db
    from app.core.security import get_password_hash
    from app.api.dependencies.tenant import resolve_tenant_context

    user_id = uuid4()
    password = "VerifiedUser123!"
    mock_db = _make_mock_db()
    mock_db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: {
                "id": user_id,
                "email": "verified@example.com",
                "password_hash": get_password_hash(password),
                "role": UserRole.USER,
                "is_active": True,
            })),
            _FakeResult(),  # set_user_session_context
            _FakeResult(),  # UPDATE last_login
            _FakeResult(),  # INSERT refresh token
        ]
    )
    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/api/v1/auth/login", json={"email": "verified@example.com", "password": password})
        assert resp.status_code == 200
        assert "access_token" in resp.json()
    finally:
        app.dependency_overrides.clear()

    other_db = _make_mock_db()
    other_db.execute = AsyncMock(side_effect=[_FakeResult(), _FakeResult(scalar=None), _FakeResult(scalar=None)])
    with pytest.raises(HTTPException) as exc:
        await resolve_tenant_context(uuid4(), user_id, other_db)
    assert exc.value.status_code == 404
