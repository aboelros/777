"""Adversarial unit & static-contract tests for MASTER-ADMIN-004."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.admin import router as admin_router
from app.core.database import get_auth_db
from app.core.security import get_current_user_id, verify_token
from app.domains.auth.invitation_models import InvitationStatus
from app.domains.auth.models import UserRole
from app.services.admin_telemetry_service import AdminTelemetryService, _redact_metadata, _redact_text
from app.services.admin_user_verification import resolve_users_email_verification


@pytest.mark.asyncio
async def test_email_verification_edge_cases_inconsistent_and_multiple():
    now = datetime.now(timezone.utc)
    u_missing_inv_ts = SimpleNamespace(id=uuid4(), is_active=True)
    u_missing_verif_ts = SimpleNamespace(id=uuid4(), is_active=True)
    u_inconsistent_status = SimpleNamespace(id=uuid4(), is_active=True)
    u_multi_then_verified = SimpleNamespace(id=uuid4(), is_active=False)
    u_revoked = SimpleNamespace(id=uuid4(), is_active=True)

    users = [u_missing_inv_ts, u_missing_verif_ts, u_inconsistent_status, u_multi_then_verified, u_revoked]

    verif_rows = [
        (u_missing_verif_ts.id, InvitationStatus.CONSUMED.value, None),
        (u_inconsistent_status.id, InvitationStatus.PENDING.value, now),
        (u_multi_then_verified.id, InvitationStatus.EXPIRED.value, None),
        (u_multi_then_verified.id, InvitationStatus.CONSUMED.value, now),
        (u_revoked.id, InvitationStatus.REVOKED.value, None),
    ]
    inv_rows = [
        (u_missing_inv_ts.id, "email", InvitationStatus.CONSUMED.value, None),
    ]

    mock_db = AsyncMock()
    r1 = MagicMock()
    r1.all.return_value = verif_rows
    r2 = MagicMock()
    r2.all.return_value = inv_rows
    mock_db.execute.side_effect = [r1, r2]

    res = await resolve_users_email_verification(mock_db, users)
    assert res[u_missing_inv_ts.id] == ("unknown", None)
    assert res[u_missing_verif_ts.id] == ("unknown", None)
    assert res[u_inconsistent_status.id] == ("unknown", None)
    assert res[u_multi_then_verified.id] == ("verified", True)
    assert res[u_revoked.id] == ("unverified", False)
    mock_db.commit.assert_not_called()


def test_secret_redaction_nested_and_common_formats_preserving_diagnostics():
    text = (
        "target=proj-1 prev_tier=free new_tier=enterprise "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig "
        "Cookie: session=abc123 "
        "dsn=postgresql://admin:supersecret@db.internal:5432/prod "
        "key=AIzaSyDummyKeyValue12345"
    )
    redacted = _redact_text(text)
    assert "target=proj-1" in redacted
    assert "prev_tier=free" in redacted
    assert "new_tier=enterprise" in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "supersecret" not in redacted
    assert "AIzaSyDummyKeyValue12345" not in redacted
    assert "abc123" not in redacted

    meta = {
        "reason": "Controlled beta upgrade",
        "nested": [{"api_key": "sk-12345", "safe_note": "ok"}],
        "password": "p@ss",
    }
    cleaned = _redact_metadata(meta)
    assert cleaned["reason"] == "Controlled beta upgrade"
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["nested"][0]["api_key"] == "[REDACTED]"
    assert cleaned["nested"][0]["safe_note"] == "ok"


def test_mutation_aborts_if_audit_insert_fails():
    actor_id = str(uuid4())
    target_id = uuid4()
    app = FastAPI()
    app.include_router(admin_router, prefix="/api/v1/admin")
    app.dependency_overrides[verify_token] = lambda: {"sub": actor_id, "role": "admin"}
    app.dependency_overrides[get_current_user_id] = lambda: actor_id

    target_user = SimpleNamespace(
        id=target_id,
        email="merchant@example.com",
        name="Merchant",
        role=UserRole.USER,
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )
    mock_db = AsyncMock()
    res_mock = MagicMock()
    res_mock.scalar_one_or_none.return_value = target_user
    mock_db.execute.return_value = res_mock
    app.dependency_overrides[get_auth_db] = lambda: mock_db

    client = TestClient(app, raise_server_exceptions=False)
    with patch.object(
        AdminTelemetryService,
        "record_audit_action_db",
        new=AsyncMock(side_effect=RuntimeError("audit write failed")),
    ):
        resp = client.delete(f"/api/v1/admin/users/{target_id}")
        assert resp.status_code == 500
    mock_db.commit.assert_not_called()


def test_migration_defines_immutability_trigger_and_least_privilege_grants():
    mig = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "2026_12_03_admin_audit_logs.py"
    ).read_text(encoding="utf-8")
    assert "BEFORE UPDATE OR DELETE ON public.admin_audit_logs" in mig
    assert "REVOKE ALL ON TABLE public.admin_audit_logs FROM automio_app;" in mig
    assert "GRANT SELECT, INSERT ON TABLE public.admin_audit_logs TO automio_app;" in mig
    assert "ENABLE ROW LEVEL SECURITY;" in mig
    assert "ON DELETE CASCADE" not in mig


def test_last_admin_lock_uses_deterministic_order_without_aggregates():
    actor_id = uuid4()
    target_id = uuid4()
    app = FastAPI()
    app.include_router(admin_router, prefix="/api/v1/admin")
    app.dependency_overrides[verify_token] = lambda: {"sub": str(actor_id), "role": "admin"}
    app.dependency_overrides[get_current_user_id] = lambda: str(actor_id)

    target_user = SimpleNamespace(
        id=target_id,
        email="only-admin@automio.online",
        name="Only Admin",
        role=UserRole.ADMIN,
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )
    mock_db = AsyncMock()
    u_res = MagicMock()
    u_res.scalar_one_or_none.return_value = target_user
    l_res = MagicMock()
    l_res.scalars.return_value.all.return_value = [target_id]
    mock_db.execute.side_effect = [u_res, l_res]
    app.dependency_overrides[get_auth_db] = lambda: mock_db

    client = TestClient(app)
    r = client.patch(f"/api/v1/admin/users/{target_id}", json={"role": "user"})
    assert r.status_code == 400
    lock_stmt = mock_db.execute.call_args_list[1][0][0]
    sql_str = str(lock_stmt)
    assert "ORDER BY users.id ASC" in sql_str
    assert "count(" not in sql_str.lower()
    assert lock_stmt._for_update_arg is not None
