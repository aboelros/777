"""Beta slot reporting honors stored allowances without changing FREE pricing."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.domains.billing.models import SubscriptionTier
from app.services.subscription_service import SubscriptionService
from app.services.usage_tracker import UsageTracker


@pytest.mark.asyncio
@pytest.mark.parametrize("plan,slots,used,expired,expected,remaining", [
    ("beta_trial", 3, 0, False, 3, 3),
    ("beta_trial", 3, 1, False, 3, 2),
    ("beta_trial", 3, 2, False, 3, 1),
    ("beta_trial", 3, 3, False, 3, 0),
    ("beta_trial", 2, 2, False, 2, 0),
    ("beta_trial", 1, 2, False, 1, 0),
    ("beta_trial", 0, 0, False, 0, 0),
    ("beta_trial", 3, 0, True, 3, 0),
    ("free", 3, 2, False, 2, 0),
])
async def test_slot_reporting(monkeypatch, plan, slots, used, expired, expected, remaining):
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=8 if expired else 1)
    row = SimpleNamespace(tier=SubscriptionTier.FREE, extra_data={"plan": plan},
                          limit_integrations=slots, started_at=start, status="TRIAL",
                          trial_ends_at=start + timedelta(days=14), expires_at=start + timedelta(days=14))
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    result.mappings.return_value.one_or_none.return_value = {
        **vars(row), "beta": plan == "beta_trial", "slots": slots, "used": used, "observed": now,
    }
    tracker = UsageTracker(SimpleNamespace(execute=AsyncMock(return_value=result)))
    tracker.get_project_usage = AsyncMock(return_value=dict(
        integrations=used, orders=0, messages=0, ai_requests=0, storage_gb=0))
    monkeypatch.setattr(SubscriptionService, "beta_usage", AsyncMock(return_value={}))
    monkeypatch.setattr(SubscriptionService, "check_all_limits",
                        AsyncMock(return_value={"messages": {}, "ai_requests": {}}))
    project, owner = uuid4(), uuid4()
    info = (await tracker.check_usage_limits(project, owner))["limits"]["integrations"]
    assert (info["limit"], info["current"], info["remaining"]) == (expected, used, remaining)
    assert await tracker.can_create_resource(project, owner, "integrations") is bool(remaining)


@pytest.mark.asyncio
@pytest.mark.parametrize("case,code", [
    ("wrong_actor", 403), ("disabled", 403), ("offline", 503),
    ("missing", 403), ("exhausted", 409), ("legacy", None), ("reconnect", None),
])
async def test_domain_slot_decisions(monkeypatch, case, code):
    from fastapi import HTTPException
    from sqlalchemy.exc import SQLAlchemyError
    from app.domains.integrations import admission
    context = SimpleNamespace(user_id=uuid4(), project_id=uuid4())
    db = AsyncMock()
    db.scalar.return_value = case != "wrong_actor"
    result = MagicMock()
    existing = object() if case == "reconnect" else None
    result.scalar_one_or_none.return_value = existing
    db.execute.return_value = result
    if case == "offline":
        db.scalar.side_effect = SQLAlchemyError("offline")
    policy = AsyncMock(return_value={"effective_enabled": case != "disabled", "blocked_by": None})
    monkeypatch.setattr(admission, "resolve_effective_policy", policy)
    cap = AsyncMock(return_value=None if case == "legacy" else {
        "can_connect": False,
        "reason": "subscription_required" if case == "missing" else "integration_limit_reached",
    })
    monkeypatch.setattr(admission, "capacity", cap)
    if code:
        with pytest.raises(HTTPException) as error:
            await admission.admit_connection(db, context, "instagram")
        assert error.value.status_code == code
    else:
        assert await admission.admit_connection(db, context, "instagram") is existing
    if case in ("wrong_actor", "disabled", "offline"):
        cap.assert_not_awaited()
    db.commit.assert_not_awaited()
