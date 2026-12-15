import os
import uuid
import pytest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

_MOCK_TEST_URL = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
os.environ.setdefault("TEST_DATABASE_URL", _MOCK_TEST_URL)
os.environ.setdefault("APPROVED_TEST_DATABASE_URL", _MOCK_TEST_URL)

from app.domains.customers.models import CustomerProfile
from app.domains.ai.conversation.service_control import ConversationControlService
from app.services.ai_outbox_service import build_ai_outbox_dedup_key
from app.services.webhook_adapters import MetaAdapter
from app.services.subscription_service import SubscriptionService
from app.domains.billing.models import Subscription, SubscriptionTier, SubscriptionStatus
from app.api.v1.messages import _sanitize_name


def test_dedup_key_respects_128_char_db_limit():
    proj_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    long_ext = "x" * 200
    key = build_ai_outbox_dedup_key(proj_id, "whatsapp", long_ext, msg_id)
    assert len(key) <= 128


def test_sanitize_name_strips_whatsapp_and_social_placeholders():
    for placeholder in ["WhatsApp User", "Instagram User", "Facebook User", "Unknown", "User", "  ", None]:
        assert _sanitize_name(placeholder) is None
    assert _sanitize_name("  Jane Doe  ") == "Jane Doe"


def test_meta_adapter_normalize_events_preserves_batches():
    adapter = MetaAdapter()
    ig_payload = {
        "object": "instagram",
        "entry": [
            {
                "id": "ig_page_1",
                "messaging": [
                    {"sender": {"id": "u1"}, "recipient": {"id": "ig_page_1"}, "timestamp": 1700000001, "message": {"mid": "m1", "text": "hi"}},
                    {"sender": {"id": "u2"}, "recipient": {"id": "ig_page_1"}, "timestamp": 1700000002, "message": {"mid": "m2", "text": "hello"}},
                ],
            }
        ],
    }
    events = adapter.normalize_events(ig_payload)
    assert len(events) == 2
    assert [e.event_id for e in events] == ["m1", "m2"]


@pytest.mark.asyncio
async def test_takeover_state_transitions_and_return_to_ai():
    proj_id = uuid.uuid4()
    cust_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    prof = CustomerProfile(id=cust_id, project_id=proj_id, customer_id="wa_123", ai_enabled=True)

    session = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = prof
    session.execute.return_value = res

    v2 = await ConversationControlService.record_human_takeover(
        session=session,
        project_id=proj_id,
        customer_id=cust_id,
        disable_ai=True,
        reason="Operator stepped in",
        actor_user_id=actor_id,
        actor_name="Alice Agent",
        target_state="HUMAN_ACTIVE",
    )
    assert v2 == 2
    assert prof.ai_enabled is False
    assert prof.extra_data["ownership_state"] == "HUMAN_ACTIVE"
    assert prof.extra_data["human_takeover"] is True
    assert prof.extra_data["assigned_agent_name"] == "Alice Agent"
    assert len(prof.extra_data["takeover_audit"]) == 1

    state_during = await ConversationControlService.get_control_state(session, proj_id, cust_id)
    assert state_during["is_takeover"] is True
    assert state_during["ai_enabled"] is False
    assert state_during["ownership_state"] == "HUMAN_ACTIVE"

    v3 = await ConversationControlService.record_human_takeover(
        session=session,
        project_id=proj_id,
        customer_id=cust_id,
        preserve_ownership=True,
    )
    assert v3 == 3
    assert prof.ai_enabled is False
    assert prof.extra_data["human_takeover"] is True
    assert prof.extra_data["ownership_state"] == "HUMAN_ACTIVE"
    assert prof.extra_data["assigned_agent_name"] == "Alice Agent"

    v4 = await ConversationControlService.record_human_takeover(
        session=session,
        project_id=proj_id,
        customer_id=cust_id,
        disable_ai=False,
        reason="Resolved",
        actor_user_id=actor_id,
        actor_name="Alice Agent",
        target_state="AI_ACTIVE",
    )
    assert v4 == 4
    assert prof.ai_enabled is True
    assert prof.extra_data["human_takeover"] is False
    assert prof.extra_data["ownership_state"] == "AI_ACTIVE"
    assert "assigned_agent_id" not in prof.extra_data
    assert len(prof.extra_data["takeover_audit"]) == 2


@pytest.mark.asyncio
async def test_subscription_service_blocks_null_date_trial():
    db = AsyncMock()
    svc = SubscriptionService(db)
    user = MagicMock(id=uuid.uuid4())
    null_trial = Subscription(
        user_id=user.id,
        tier=SubscriptionTier.STARTER,
        status=SubscriptionStatus.TRIAL,
        trial_ends_at=None,
        expires_at=None,
    )
    res = MagicMock()
    res.scalar_one_or_none.return_value = null_trial
    db.execute.return_value = res
    assert await svc._get_user_tier(user) == SubscriptionTier.FREE


@pytest.mark.asyncio
async def test_legacy_chatbot_suppresses_when_human_takeover_active(monkeypatch):
    from fastapi import HTTPException
    from app.api.v1 import chat_bot as cb_mod

    monkeypatch.setattr(cb_mod, "verify_project_access", AsyncMock(return_value=MagicMock()))
    db = AsyncMock()
    cust = CustomerProfile(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        customer_id="wa_takeover_1",
        ai_enabled=False,
        extra_data={"takeover_version": 2, "human_takeover": True},
    )
    res = MagicMock()
    res.scalar_one_or_none.return_value = cust
    db.execute.return_value = res

    msg = cb_mod.IncomingMessage(customer_message="hi", customer_id="wa_takeover_1", channel="whatsapp")
    with pytest.raises(HTTPException) as exc:
        await cb_mod.process_message(project_id=cust.project_id, message=msg, user_id=str(uuid.uuid4()), db=db)
    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "human_takeover_active"


@pytest.mark.asyncio
async def test_order_inquiry_suppresses_when_human_takeover_active(monkeypatch):
    from fastapi import HTTPException
    from app.api.v1 import chat_bot as cb_mod

    monkeypatch.setattr(cb_mod, "verify_project_access", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(cb_mod, "require_integration_enabled", AsyncMock())
    bot_factory = MagicMock()
    monkeypatch.setattr(cb_mod, "get_chat_bot", bot_factory)
    db = AsyncMock()
    project_id = uuid.uuid4()
    customer = CustomerProfile(
        id=uuid.uuid4(), project_id=project_id, customer_id="wa_takeover_order",
        ai_enabled=False, extra_data={"human_takeover": True},
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = customer
    db.execute.return_value = result

    inquiry = cb_mod.OrderInquiry(
        customer_id="wa_takeover_order", order_number="ORDER-1", channel="whatsapp",
    )
    with pytest.raises(HTTPException) as exc:
        await cb_mod.handle_order_inquiry(project_id, inquiry, str(uuid.uuid4()), db)
    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "human_takeover_active"
    bot_factory.assert_not_called()


@pytest.mark.asyncio
async def test_subscription_service_blocks_expired_trial_and_respects_float_storage():
    db = AsyncMock()
    svc = SubscriptionService(db)
    user = MagicMock(id=uuid.uuid4())

    expired_trial = Subscription(
        user_id=user.id,
        tier=SubscriptionTier.STARTER,
        status=SubscriptionStatus.TRIAL,
        trial_ends_at=datetime.utcnow() - timedelta(hours=1),
    )
    res = MagicMock()
    res.scalar_one_or_none.return_value = expired_trial
    db.execute.return_value = res

    effective_tier = await svc._get_user_tier(user)
    assert effective_tier == SubscriptionTier.FREE
