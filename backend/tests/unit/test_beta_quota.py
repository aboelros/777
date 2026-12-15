from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services.beta_quota import eligible, snapshot, mutate, QuotaDenied
from app.services.invitation_service import BETA_TRIAL_DURATION_DAYS


def test_seven_days_across_month_end():
    start = datetime(2026, 12, 29, tzinfo=timezone.utc)
    end = start + timedelta(days=14)
    row = dict(started_at=start, status="TRIAL", trial_ends_at=end, expires_at=end)
    assert BETA_TRIAL_DURATION_DAYS == 7
    assert eligible(row, start + timedelta(days=6))
    assert not eligible(row, start + timedelta(days=7))
    assert not eligible(row, start - timedelta(seconds=1))
    assert not eligible(dict(row, status="EXPIRED"), start)


def test_capacity_includes_unknown_outcomes():
    data = {"quota_v1": {"messages": {"one": {"state": "uncertain"},
                                      "two": {"state": "confirmed"}}}}
    assert snapshot(data) == {"messages": 2, "ai_requests": 0}


@pytest.mark.asyncio
async def test_missing_owner_and_db_failure():
    from sqlalchemy.ext.asyncio import AsyncSession
    db = AsyncMock(spec=AsyncSession)
    db.scalar.return_value = None
    with pytest.raises(QuotaDenied, match="missing_owner"):
        await mutate(db, uuid4(), "ai_requests", "turn")
    db.execute.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError, match="offline"):
        await mutate(db, uuid4(), "ai_requests", "turn")


@pytest.mark.asyncio
@pytest.mark.parametrize("beta", [True, False])
async def test_daily_trial_limit_is_only_for_other_trials(beta):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from app.services.subscription_service import SubscriptionService
    db = AsyncMock()
    service = SubscriptionService(db)
    service._get_user_with_rls = AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    service.check_all_limits = AsyncMock(return_value={"messages": {"allowed": True}})
    service._get_daily_message_count = AsyncMock(return_value=100)
    sub = SimpleNamespace(extra_data={"plan": "beta_trial"} if beta else {},
                          status="trial", trial_ends_at=datetime.now(timezone.utc) + timedelta(days=1))
    db.execute.return_value = MagicMock(scalar_one_or_none=lambda: sub)
    result = await service.check_and_enforce_limit(uuid4(), "messages")
    assert result["allowed"] is beta
    assert service._get_daily_message_count.await_count == int(not beta)


@pytest.mark.asyncio
async def test_quota_denial_is_terminal_without_fake_delivery():
    from unittest.mock import patch
    from app.services.dispatch_recovery import finalize_runtime_dispatch
    complete = AsyncMock()
    with patch("app.services.dispatch_recovery.fail_outbox_job", AsyncMock()) as fail:
        result = await finalize_runtime_dispatch(
            AsyncMock(), uuid4(), "key", 1, None,
            {"status": "quota_denied", "reason": "quota_exhausted"}, complete,
        )
        assert result == "quota_denied"
        assert fail.await_args.kwargs["retryable"] is False
        complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_takeover_stops_before_quota_or_provider():
    from unittest.mock import patch
    from app.core.context import TenantContext
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime, ConversationControlService
    ctx = TenantContext(project_id=uuid4(), roles=["system"])
    runtime = object.__new__(CanonicalAIRuntime)
    runtime.db, runtime.context = AsyncMock(), ctx
    runtime.clear_turn_context()
    with patch.object(ConversationControlService, "get_control_state",
                      AsyncMock(return_value={"ai_enabled": False})), patch(
            "app.services.subscription_service.SubscriptionService.meter") as meter:
        result = await runtime.process_customer_message(uuid4(), "hi", "whatsapp", ctx.project_id)
        assert result["status"] == "ai_disabled"
        meter.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["instagram", "whatsapp"])
async def test_webhook_persists_before_dispatch_and_suppresses_duplicate(channel):
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    from app.services import webhook_processor as mod
    from app.core.tenant_session import TenantSession
    ctx = SimpleNamespace(project_id=uuid4())
    data = SimpleNamespace(external_id="event", provider=channel, is_from_me=False)
    proc = mod.WebhookProcessor(TenantSession(AsyncMock(), ctx.project_id), MagicMock())
    customer = SimpleNamespace(id=uuid4(), name="merchant", ai_enabled=True, extra_data={})
    msg = SimpleNamespace(id=uuid4(), content="hi", direction="INBOUND", platform=channel, created_at=None)
    proc._get_or_create_customer = AsyncMock(return_value=customer)
    proc._save_message = AsyncMock(return_value=msg)
    def trigger(mid, pid):
        proc._save_message.assert_awaited_once()
        assert mid == msg.id and pid == ctx.project_id
    proc._trigger_ai_processing = MagicMock(side_effect=trigger)
    with patch.object(mod, "_is_duplicate", AsyncMock(side_effect=[False, False, True])), patch.object(
            mod.ws_manager, "broadcast_to_project", AsyncMock()):
        assert (await proc.process_message(ctx, data))["status"] == "processed"
        assert (await proc.process_message(ctx, data))["status"] == "skipped"
        proc._trigger_ai_processing.assert_called_once()


@pytest.mark.asyncio
async def test_orm_trial_entitlement_and_seven_day_cutoff():
    from unittest.mock import MagicMock
    from app.services.subscription_service import SubscriptionService
    from app.domains.billing.models import Subscription, SubscriptionStatus, SubscriptionTier
    db = AsyncMock()
    now = datetime.now(timezone.utc)
    sub = Subscription(user_id=uuid4(), status=SubscriptionStatus.TRIAL, tier=SubscriptionTier.FREE,
                       started_at=now - timedelta(days=2), trial_ends_at=now + timedelta(days=12),
                       expires_at=now + timedelta(days=12), limit_messages=1000, limit_ai_requests=1000,
                       extra_data={"plan": "beta_trial"})
    service = SubscriptionService(db)
    service._get_user_with_rls = AsyncMock(return_value=MagicMock(id=sub.user_id))
    service._get_user_tier = AsyncMock(return_value=SubscriptionTier.FREE)
    service.get_current_usage = AsyncMock(return_value={
        "messages": 102, "ai_requests": 1000, "storage_gb": 0, "orders": 0, "projects": 1,
    })
    db.execute.return_value = MagicMock(scalar_one_or_none=lambda: sub)
    limits = await service.check_all_limits(sub.user_id)
    assert limits["messages"]["allowed"] and limits["messages"]["remaining"] == 898
    assert not limits["ai_requests"]["allowed"]
    sub.started_at = now - timedelta(days=8)
    assert not (await service.check_all_limits(sub.user_id))["messages"]["allowed"]


def test_storage_bound_covers_two_thousand_outstanding_operations():
    from app.services.beta_quota import MAX_LEDGER_BYTES, ledger_body, operation_key
    project = uuid4()
    ledger = {resource: {
        operation_key(project, f"{n:04d}" + "x" * 124): {
            "state": "uncertain", "token": str(uuid4()), "at": datetime.now(timezone.utc).isoformat()
        } for n in range(1000)
    } for resource in ("ai_requests", "messages")}
    assert len(ledger_body(ledger)) < MAX_LEDGER_BYTES
    assert len(operation_key(project, "a" * 3000)) < 128
    with pytest.raises(QuotaDenied, match="ledger_storage_limit"):
        ledger_body({"oversize": "x" * MAX_LEDGER_BYTES})


def test_review_age_boundary_and_immediate_uncertainty():
    from app.services.beta_quota_review import _cases
    now = datetime.now(timezone.utc)
    project = uuid4()
    entries = {
        f"{project}:{name}": {"state": state, "at": (now - timedelta(seconds=age)).isoformat(),
                              "token": "internal"}
        for name, state, age in [("fresh", "reserved", 899), ("due", "reserved", 900),
                                 ("unknown", "uncertain", 0), ("done", "confirmed", 901)]
    }
    cases = list(_cases(uuid4(), {"ai_requests": entries}, now))
    assert [item[2] for item in cases] == ["due", "unknown"]


@pytest.mark.parametrize("value", [-1, 1001, True, "1"])
def test_review_rejects_invalid_amounts(value):
    from pydantic import ValidationError
    from app.api.v1.admin_beta_quota import OpeningDecision
    with pytest.raises(ValidationError):
        OpeningDecision(revision="a" * 64, messages=value, ai_requests=0, evidence_ref="OPS-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["gemini", "openrouter"])
async def test_sentiment_does_not_convert_transport_failure_to_neutral(provider):
    from types import SimpleNamespace
    from app.domains.ai.providers.gemini import GeminiClient
    from app.domains.ai.providers.openrouter import OpenRouterClient
    from app.services.beta_quota import generation_outcome
    client = GeminiClient if provider == "gemini" else OpenRouterClient
    stub = SimpleNamespace(generate_response=AsyncMock(return_value={"text": "", "error": ""}))
    result = await client.analyze_sentiment(stub, "hello")
    assert "sentiment" not in result
    assert generation_outcome(result) == "uncertain"
