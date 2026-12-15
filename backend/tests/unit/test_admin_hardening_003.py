"""Regression tests for MASTER-ADMIN-003: email verification, emergency-stop isolation, persistent audit, and last-admin locking."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.admin import router as admin_router
from app.core.database import get_auth_db, get_db
from app.core.security import get_current_user_id, verify_token
from app.domains.admin.models import AdminAuditLog
from app.domains.auth.invitation_models import InvitationStatus
from app.domains.auth.models import UserRole
from app.services.admin_telemetry_service import AdminTelemetryService
from app.services.admin_user_verification import resolve_users_email_verification


def _make_app(actor_id: str, role: str = "admin"):
    app = FastAPI()
    app.include_router(admin_router, prefix="/api/v1/admin")

    async def _fake_verify():
        return {"sub": actor_id, "role": role}

    app.dependency_overrides[verify_token] = _fake_verify
    app.dependency_overrides[get_current_user_id] = lambda: actor_id
    return app


@pytest.mark.asyncio
async def test_email_verification_all_eight_cases_without_mutation():
    u_active_verified = SimpleNamespace(id=uuid4(), is_active=True)
    u_active_unverified = SimpleNamespace(id=uuid4(), is_active=True)
    u_inactive_verified = SimpleNamespace(id=uuid4(), is_active=False)
    u_inactive_unverified = SimpleNamespace(id=uuid4(), is_active=False)
    u_legacy_unknown = SimpleNamespace(id=uuid4(), is_active=True)
    u_invited_unaccepted = SimpleNamespace(id=uuid4(), is_active=False)
    u_manual_invite_unverified = SimpleNamespace(id=uuid4(), is_active=False)
    u_email_invite_verified = SimpleNamespace(id=uuid4(), is_active=True)

    users = [
        u_active_verified,
        u_active_unverified,
        u_inactive_verified,
        u_inactive_unverified,
        u_legacy_unknown,
        u_invited_unaccepted,
        u_manual_invite_unverified,
        u_email_invite_verified,
    ]

    now = datetime.now(timezone.utc)
    verif_rows = [
        (u_active_verified.id, InvitationStatus.CONSUMED.value, now),
        (u_active_unverified.id, InvitationStatus.PENDING.value, None),
        (u_inactive_verified.id, InvitationStatus.CONSUMED.value, now),
        (u_inactive_unverified.id, InvitationStatus.EXPIRED.value, None),
    ]
    inv_rows = [
        # u_invited_unaccepted has no consumed_user_id row (invite still pending)
        (u_manual_invite_unverified.id, "manual", InvitationStatus.CONSUMED.value, now),
        (u_email_invite_verified.id, "email", InvitationStatus.CONSUMED.value, now),
    ]

    mock_db = AsyncMock()
    res_verif = MagicMock()
    res_verif.all.return_value = verif_rows
    res_inv = MagicMock()
    res_inv.all.return_value = inv_rows
    mock_db.execute.side_effect = [res_verif, res_inv]

    resolved = await resolve_users_email_verification(mock_db, users)

    assert resolved[u_active_verified.id] == ("verified", True)
    assert resolved[u_active_unverified.id] == ("unverified", False)
    assert resolved[u_inactive_verified.id] == ("verified", True)
    assert resolved[u_inactive_unverified.id] == ("unverified", False)
    assert resolved[u_legacy_unknown.id] == ("unknown", None)
    assert resolved[u_invited_unaccepted.id] == ("unknown", None)
    assert resolved[u_manual_invite_unverified.id] == ("unverified", False)
    assert resolved[u_email_invite_verified.id] == ("verified", True)
    mock_db.commit.assert_not_called()


def test_patch_settings_cannot_mutate_emergency_stop():
    app = _make_app(str(uuid4()), role="admin")
    mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    client = TestClient(app)

    with patch("app.services.emergency_stop.set_emergency_stop", new=AsyncMock()) as mock_set_es:
        resp = client.patch("/api/v1/admin/settings", json={"maintenance_mode": False})
        assert resp.status_code == 422
        mock_set_es.assert_not_called()


def test_dedicated_emergency_stop_requires_confirmation_and_respects_env_override(monkeypatch):
    actor_id = str(uuid4())
    app = _make_app(actor_id, role="admin")
    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    client = TestClient(app)

    # Missing confirm_phrase -> 422
    r_bad = client.put("/api/v1/admin/emergency-stop", json={"halted": False, "reason": "test reason"})
    assert r_bad.status_code == 422

    # Env override active -> 409 Conflict when attempting halted=False
    monkeypatch.setenv("GLOBAL_EMERGENCY_STOP", "1")
    with patch("app.services.emergency_stop.is_emergency_stop_active", new=AsyncMock(return_value=True)):
        r_conflict = client.put(
            "/api/v1/admin/emergency-stop",
            json={
                "halted": False,
                "confirm_phrase": "CONFIRM_EMERGENCY_STOP_CHANGE",
                "reason": "Controlled maintenance window",
            },
        )
        assert r_conflict.status_code == 409
        assert "GLOBAL_EMERGENCY_STOP=1" in r_conflict.json()["detail"]

    # Env override cleared -> succeeds and records persistent audit log
    monkeypatch.delenv("GLOBAL_EMERGENCY_STOP", raising=False)
    with (
        patch("app.services.emergency_stop.is_emergency_stop_active", new=AsyncMock(side_effect=[True, False])),
        patch("app.services.emergency_stop.set_emergency_stop", new=AsyncMock(return_value=True)),
    ):
        r_ok = client.put(
            "/api/v1/admin/emergency-stop",
            json={
                "halted": False,
                "confirm_phrase": "CONFIRM_EMERGENCY_STOP_CHANGE",
                "reason": "Authorized beta launch",
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["emergency_stop_active"] is False
        assert mock_db.add.called


@pytest.mark.asyncio
async def test_persistent_audit_redacts_secrets_and_queries_db():
    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    actor_id = str(uuid4())

    await AdminTelemetryService.record_audit_action_db(
        db=mock_db,
        actor_id=actor_id,
        action="TEST_ACTION",
        target="user-1",
        outcome="success",
        details="Attempted with Bearer secret_jwt_token_123",
        safe_metadata={"password": "my-secret-password", "safe_key": "ok"},
    )

    added_row = mock_db.add.call_args[0][0]
    assert isinstance(added_row, AdminAuditLog)
    assert added_row.actor_id == actor_id
    assert "secret_jwt_token_123" not in added_row.details
    assert "[REDACTED]" in added_row.details
    assert added_row.safe_metadata["password"] == "[REDACTED]"
    assert added_row.safe_metadata["safe_key"] == "ok"


def test_last_admin_protection_uses_row_lock():
    actor_id = uuid4()
    target_id = uuid4()
    app = _make_app(str(actor_id), role="admin")
    target_user = SimpleNamespace(
        id=target_id,
        email="only-admin@automio.online",
        name="Only Admin",
        role=UserRole.ADMIN,
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )

    mock_db = AsyncMock()
    user_res = MagicMock()
    user_res.scalar_one_or_none.return_value = target_user
    lock_res = MagicMock()
    lock_res.scalars.return_value.all.return_value = [target_id]
    mock_db.execute.side_effect = [user_res, lock_res]

    app.dependency_overrides[get_auth_db] = lambda: mock_db
    client = TestClient(app)

    r1 = client.patch(f"/api/v1/admin/users/{target_id}", json={"role": "user"})
    assert r1.status_code == 400
    assert "last active administrator" in r1.json()["detail"]
    # Verify FOR UPDATE was compiled into the second SQL statement
    lock_stmt = mock_db.execute.call_args_list[1][0][0]
    assert lock_stmt._for_update_arg is not None
