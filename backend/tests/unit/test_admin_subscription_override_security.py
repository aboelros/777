"""Security and validation tests for Admin subscription entitlement overrides."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.admin import router as admin_router
from app.core.database import get_db
from app.core.security import create_access_token


def _make_test_app():
    app = FastAPI()
    app.include_router(admin_router, prefix="/api/v1/admin")

    async def _fake_db():
        db = AsyncMock()
        res = MagicMock()
        res.scalar_one_or_none.return_value = None
        db.execute = AsyncMock(return_value=res)
        db.add = MagicMock()
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        yield db

    app.dependency_overrides[get_db] = _fake_db
    return app


def test_override_requires_admin_auth():
    app = _make_test_app()
    client = TestClient(app)
    target_id = uuid4()

    # Unauthenticated -> 401
    r_unauth = client.patch(
        f"/api/v1/admin/billing/subscriptions/{target_id}",
        json={"tier": "enterprise", "billing_cycle": "internal_owner_test"},
    )
    assert r_unauth.status_code == 401

    # Non-admin USER -> 403
    user_token = create_access_token({"sub": str(uuid4()), "role": "USER"})
    r_user = client.patch(
        f"/api/v1/admin/billing/subscriptions/{target_id}",
        headers={"Authorization": f"Bearer {user_token}"},
        json={"tier": "enterprise", "billing_cycle": "internal_owner_test"},
    )
    assert r_user.status_code == 403


def test_override_rejects_invalid_billing_cycle_and_stripe_fields():
    app = _make_test_app()
    client = TestClient(app)
    admin_token = create_access_token({"sub": str(uuid4()), "role": "ADMIN"})
    target_id = uuid4()

    # Invalid billing_cycle -> 422
    r_cycle = client.patch(
        f"/api/v1/admin/billing/subscriptions/{target_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"tier": "enterprise", "billing_cycle": "free_forever_hack"},
    )
    assert r_cycle.status_code == 422

    # Attempted Stripe / payment field manipulation -> 422 (extra="forbid")
    r_stripe = client.patch(
        f"/api/v1/admin/billing/subscriptions/{target_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"tier": "enterprise", "stripe_subscription_id": "sub_fake_123"},
    )
    assert r_stripe.status_code == 422


def test_override_rejects_invalid_tier_and_audits_valid_enterprise_grant():
    app = _make_test_app()
    client = TestClient(app)
    admin_id = str(uuid4())
    admin_token = create_access_token({"sub": admin_id, "role": "ADMIN"})
    target_id = uuid4()

    # Invalid tier -> 422
    r_tier = client.patch(
        f"/api/v1/admin/billing/subscriptions/{target_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"tier": "godmode"},
    )
    assert r_tier.status_code == 422

    # Valid admin Enterprise internal_owner_test grant -> 200 + full audit log
    with patch("app.api.v1.admin.AdminTelemetryService.record_audit_action") as mock_audit:
        r_ok = client.patch(
            f"/api/v1/admin/billing/subscriptions/{target_id}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={
                "tier": "enterprise",
                "billing_cycle": "internal_owner_test",
                "reason": "OWNER_TEST provisioning",
            },
        )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["tier"] == "enterprise"
    assert body["status"] == "active"
    assert body["billing_cycle"] == "internal_owner_test"
    assert body["previous_tier"] == "none"
    assert body["limit_messages"] == 999999999
    assert body["limit_orders"] == 999999999
    assert body["limit_ai_requests"] == 999999999
    assert body["limit_projects"] == 999999999
    assert body["limit_integrations"] == 999999999
    assert body["limit_storage_gb"] == 100.0
    assert body["limit_team_members"] == 999999
    assert body["features"]["custom_ai"] is True
    assert body["features"]["white_label"] is True
    assert body["features"]["api_access"] is True
    mock_audit.assert_called_once()
    action, actor, details = mock_audit.call_args[0]
    assert action == "OVERRIDE_SUBSCRIPTION"
    assert actor == admin_id
    assert str(target_id) in details
    assert "prev_tier=none" in details
    assert "new_tier=enterprise" in details
    assert "OWNER_TEST provisioning" in details
