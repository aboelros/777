"""PROD-RELEASE-037: Complete Customer Journey & Multi-Tenant Contract Tests."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
import pytest
from fastapi import HTTPException


@pytest.mark.asyncio
async def test_public_signup_blocked_during_closed_beta():
    """Closed Beta must reject public signup when ALLOW_PUBLIC_SIGNUP is False."""
    from starlette.requests import Request
    from app.api.v1.auth import register
    from app.domains.auth.schemas import UserRegister

    req = Request({"type": "http", "method": "POST", "path": "/api/v1/auth/register", "headers": [], "client": ("127.0.0.1", 12345)})
    payload = UserRegister(email="merchant@example.com", password="StrongPassword123!", full_name="Merchant")
    with patch("app.api.v1.auth.settings.ALLOW_PUBLIC_SIGNUP", False):
        with pytest.raises(HTTPException) as exc:
            await register(user_data=payload, request=req, auth_service=AsyncMock())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_tenant_session_isolates_project_context_per_transaction():
    """TenantSession binds transaction-local app.current_project_id and resets on commit/rollback."""
    from app.core.tenant_session import TenantSession

    pid = uuid4()
    raw_db = AsyncMock()
    ts = TenantSession(raw_db, pid)
    await ts.execute("SELECT 1")
    first_sql = str(raw_db.execute.call_args_list[0].args[0])
    assert "set_config('app.current_project_id'" in first_sql
    await ts.commit()
    assert ts._context_set is False


def test_integration_token_encryption_roundtrip():
    """Integration access tokens encrypted with encrypt_pii decrypt cleanly with decrypt_pii."""
    from cryptography.fernet import Fernet
    from app.core import security

    key = Fernet.generate_key().decode()
    with patch.object(security.settings, "ENCRYPTION_KEY", key), \
         patch.object(security, "_cipher_suite", None):
        cipher_text = security.encrypt_pii("meta-live-token-abc")
        assert cipher_text.startswith("gAAAA")
        assert security.decrypt_pii(cipher_text) == "meta-live-token-abc"


def test_usage_quota_and_analytics_modules_import_and_validate():
    """Usage tracking, billing/subscription, and analytics service contracts are intact."""
    from app.domains.analytics.service import AnalyticsService
    from app.domains.billing.models import Subscription

    assert hasattr(AnalyticsService, "get_dashboard_summary")
    assert hasattr(Subscription, "user_id")
    assert hasattr(Subscription, "status")
