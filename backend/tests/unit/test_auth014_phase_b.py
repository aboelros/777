import os
import uuid
import pytest
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from fastapi import HTTPException

_MOCK_TEST_URL = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
os.environ.setdefault("TEST_DATABASE_URL", _MOCK_TEST_URL)
os.environ.setdefault("APPROVED_TEST_DATABASE_URL", _MOCK_TEST_URL)

from app.api.v1.integrations import connect_integration, get_tiktok_auth_url
from app.domains.integrations.schemas import IntegrationConnect
from app.domains.integrations.models import IntegrationProvider
from app.services.admin_telemetry_service import AdminTelemetryService
from app.domains.finance.cost_engine import CostEngine
from app.core.context import TenantContext


@pytest.mark.asyncio
async def test_tiktok_and_discord_blocked_as_coming_soon():
    ctx = TenantContext(project_id=uuid.uuid4(), user_id=uuid.uuid4(), roles=["owner"])
    db = AsyncMock()
    svc = AsyncMock()

    for prov in (IntegrationProvider.TIKTOK, IntegrationProvider.DISCORD):
        with pytest.raises(HTTPException) as exc:
            await connect_integration(
                project_id=ctx.project_id,
                integration_data=IntegrationConnect(provider=prov, config={"api_key": "fake"}),
                context=ctx,
                db=db,
                service=svc,
            )
        assert exc.value.status_code == 403
        assert exc.value.detail["error"] == "integration_coming_soon"

    with pytest.raises(HTTPException) as exc_tt:
        await get_tiktok_auth_url(project_id=ctx.project_id, redirect_uri="https://example.com/cb", context=ctx, db=db)
    assert exc_tt.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_telemetry_returns_real_zero_when_empty_not_fabricated():
    db = AsyncMock()
    train_res = MagicMock()
    train_res.all.return_value = []
    log_res = MagicMock()
    log_res.one.return_value = (0, None, 0, 0)
    db.execute.side_effect = [train_res, log_res]

    data = await AdminTelemetryService.get_ai_telemetry(db)
    assert data["estimated_token_usage_30d"] == 0
    assert data["avg_latency_ms"] is None
    assert data["success_rate"] is None
    assert data["telemetry_sample_count_30d"] == 0


def test_cost_engine_token_cost_calculation():
    cost = CostEngine.calculate_ai_token_cost(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cached_tokens=0,
        model_name="gemini-2.0-flash",
    )
    assert cost == Decimal("0.500000")
