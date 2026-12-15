"""Regression tests for MASTER-ADMIN-002 security and API contract fixes."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.admin import router as admin_router
from app.api.v1.admin_invitations import router as admin_invitations_router
from app.api.v1.admin_schemas import PlatformSettingsUpdate, UserListItem
from app.core.database import get_auth_db, get_db
from app.core.security import get_current_user_id, verify_token
from app.domains.auth.models import UserRole
from app.services.admin_service import AdminService
from app.services.admin_telemetry_service import _AUDIT_LOGS


def _make_app(actor_id: str, role: str = "admin"):
    app = FastAPI()
    app.include_router(admin_router, prefix="/api/v1/admin")
    app.include_router(admin_invitations_router, prefix="/api/v1/admin/invitations")

    async def _fake_verify():
        return {"sub": actor_id, "role": role}

    app.dependency_overrides[verify_token] = _fake_verify
    app.dependency_overrides[get_current_user_id] = lambda: actor_id
    return app


def test_non_admin_rejected_on_admin_and_invitations_routes():
    app = _make_app(str(uuid4()), role="user")
    client = TestClient(app)
    assert client.get("/api/v1/admin/settings").status_code == 403
    assert client.get("/api/v1/admin/system/audit-logs").status_code == 403
    assert client.get("/api/v1/admin/invitations").status_code == 403


def test_unauthenticated_rejected_on_admin_routes():
    app = FastAPI()
    app.include_router(admin_router, prefix="/api/v1/admin")
    client = TestClient(app)
    assert client.get("/api/v1/admin/settings").status_code in (401, 403)


def test_self_demotion_and_self_deactivation_blocked():
    admin_id = uuid4()
    app = _make_app(str(admin_id), role="admin")
    target_user = SimpleNamespace(
        id=admin_id,
        email="admin@automio.online",
        name="Admin",
        role=UserRole.ADMIN,
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )
    mock_db = AsyncMock()
    res_mock = MagicMock()
    res_mock.scalar_one_or_none.return_value = target_user
    mock_db.execute.return_value = res_mock

    app.dependency_overrides[get_auth_db] = lambda: mock_db
    client = TestClient(app)

    r1 = client.patch(f"/api/v1/admin/users/{admin_id}", json={"role": "user"})
    assert r1.status_code == 400
    assert "demote themselves" in r1.json()["detail"]

    r2 = client.patch(f"/api/v1/admin/users/{admin_id}", json={"is_active": False})
    assert r2.status_code == 400
    assert "deactivate themselves" in r2.json()["detail"]

    r3 = client.delete(f"/api/v1/admin/users/{admin_id}")
    assert r3.status_code == 400
    assert "deactivate themselves" in r3.json()["detail"]


def test_last_active_admin_cannot_be_demoted_or_deactivated():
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
    mock_db.execute.side_effect = [user_res, lock_res, user_res, lock_res]

    app.dependency_overrides[get_auth_db] = lambda: mock_db
    client = TestClient(app)

    r1 = client.patch(f"/api/v1/admin/users/{target_id}", json={"role": "user"})
    assert r1.status_code == 400
    assert "last active administrator" in r1.json()["detail"]

    r2 = client.delete(f"/api/v1/admin/users/{target_id}")
    assert r2.status_code == 400
    assert "last active administrator" in r2.json()["detail"]


def test_audit_actor_attribution_and_project_webhook_audit():
    actor_id = str(uuid4())
    proj_id = uuid4()
    delivery_id = uuid4()
    app = _make_app(actor_id, role="admin")
    mock_db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: mock_db
    client = TestClient(app)

    initial_len = len(_AUDIT_LOGS)
    with patch("app.api.v1.admin.AdminService.update_project_status", new=AsyncMock(return_value=True)):
        resp = client.patch(f"/api/v1/admin/projects/{proj_id}", json={"is_active": False})
        assert resp.status_code == 200

    assert len(_AUDIT_LOGS) > initial_len
    assert _AUDIT_LOGS[0]["action"] == "UPDATE_PROJECT_STATUS"
    assert _AUDIT_LOGS[0]["performed_by"] == actor_id

    with patch("app.api.v1.admin.AdminTelemetryService.retry_webhook_delivery", new=AsyncMock(return_value=True)):
        resp2 = client.post(f"/api/v1/admin/webhooks/logs/{delivery_id}/retry")
        assert resp2.status_code == 200

    assert _AUDIT_LOGS[0]["action"] == "RETRY_WEBHOOK_DELIVERY"
    assert _AUDIT_LOGS[0]["performed_by"] == actor_id


def test_update_settings_sanitizes_503_error():
    app = _make_app(str(uuid4()), role="admin")
    client = TestClient(app)
    with patch(
        "app.api.v1.admin.AdminTelemetryService.update_settings",
        new=AsyncMock(side_effect=RuntimeError("redis://secret-host:6379 connection refused")),
    ):
        resp = client.patch("/api/v1/admin/settings", json={"system_announcement": "Scheduled update"})
        assert resp.status_code == 503
        assert "secret-host" not in resp.json()["detail"]
        assert resp.json()["detail"] == "Failed to persist global platform settings"


def test_user_list_item_includes_email_verified():
    item = UserListItem.model_validate(
        {
            "id": uuid4(),
            "email": "merchant@example.com",
            "name": "Merchant",
            "role": UserRole.USER,
            "is_active": True,
            "created_at": datetime.now(timezone.utc),
        }
    )
    assert item.email_verified is None
    assert item.verification_status == "unknown"


@pytest.mark.asyncio
async def test_override_subscription_rejects_negative_or_excessive_quotas():
    from fastapi import HTTPException

    mock_db = AsyncMock()
    sub_res = MagicMock()
    sub_res.scalar_one_or_none.return_value = None
    mock_db.execute.return_value = sub_res

    with patch("app.api.dependencies.tenant.set_user_session_context", new=AsyncMock()):
        with pytest.raises(HTTPException) as exc_neg:
            await AdminService.override_subscription(mock_db, uuid4(), limits={"limit_messages": -10})
        assert exc_neg.value.status_code == 422

        with pytest.raises(HTTPException) as exc_max:
            await AdminService.override_subscription(mock_db, uuid4(), limits={"limit_projects": 999999999})
        assert exc_max.value.status_code == 422


def test_platform_settings_schema_validation():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        PlatformSettingsUpdate(ai_temperature=3.5)

    with pytest.raises(ValidationError):
        PlatformSettingsUpdate(default_free_messages=-1)

    with pytest.raises(ValidationError):
        PlatformSettingsUpdate(unknown_field=True)
