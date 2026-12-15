"""Regression tests for BETA-P0-1: idempotent beta trial subscription provisioning."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.domains.auth.invitation_models import InvitationStatus, UserInvitation
from app.domains.billing.models import Subscription, SubscriptionStatus, SubscriptionTier
from app.services.email_verification_service import EmailVerificationService
from app.services.invitation_service import (
    BETA_TRIAL_AI_REQUEST_LIMIT,
    BETA_TRIAL_DURATION_DAYS,
    BETA_TRIAL_MESSAGE_LIMIT,
    BETA_TRIAL_PLAN,
    InvitationService,
    ensure_beta_trial_subscription,
    hash_invitation_token,
)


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
async def test_email_invitation_acceptance_creates_bounded_beta_trial_subscription():
    raw_token = "email-invite-beta-trial-token-123456"
    inv_id = uuid4()
    db = _make_mock_db()
    db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: (inv_id, "merchant@example.com", "Merchant", "user", "email")),
            SimpleNamespace(first=lambda: None),  # _user_exists_by_email
            SimpleNamespace(),  # set_config
            SimpleNamespace(),  # update consumed_user_id
            SimpleNamespace(scalar_one_or_none=lambda: None),  # ensure_beta_trial_subscription
        ]
    )

    svc = InvitationService(db)
    user = await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")

    assert user.is_active is True
    subs = [obj for obj in db.added if isinstance(obj, Subscription)]
    assert len(subs) == 1
    sub = subs[0]
    assert sub.user_id == user.id
    assert sub.tier == SubscriptionTier.FREE
    assert sub.status == SubscriptionStatus.TRIAL
    assert sub.limit_messages == BETA_TRIAL_MESSAGE_LIMIT == 1000
    assert sub.limit_ai_requests == BETA_TRIAL_AI_REQUEST_LIMIT == 1000
    assert sub.started_at is not None
    assert sub.trial_ends_at == sub.started_at + timedelta(days=BETA_TRIAL_DURATION_DAYS)
    assert sub.expires_at == sub.started_at + timedelta(days=BETA_TRIAL_DURATION_DAYS)
    assert sub.extra_data == {"plan": BETA_TRIAL_PLAN, "overage_enabled": False}
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_invitation_does_not_duplicate_when_subscription_already_exists():
    raw_token = "manual-invite-no-dup-token-123456"
    inv_id = uuid4()
    existing_sub = Subscription(
        user_id=uuid4(),
        tier=SubscriptionTier.FREE,
        status=SubscriptionStatus.TRIAL,
        limit_messages=1000,
        limit_ai_requests=1000,
    )
    db = _make_mock_db()
    db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: (inv_id, "manual@example.com", "Manual", "user", "manual")),
            SimpleNamespace(first=lambda: None),
            SimpleNamespace(),  # set_config
            SimpleNamespace(),  # update consumed_user_id
            SimpleNamespace(scalar_one_or_none=lambda: existing_sub),  # existing sub found
        ]
    )

    svc = InvitationService(db)
    user = await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")

    assert user.is_active is False
    subs = [obj for obj in db.added if isinstance(obj, Subscription)]
    assert subs == []
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_verify_email_does_not_duplicate_existing_trial_subscription():
    uid = uuid4()
    verif_id = uuid4()
    raw_tok = "verify-email-existing-sub-token-123456"
    existing_sub = Subscription(
        user_id=uid,
        tier=SubscriptionTier.FREE,
        status=SubscriptionStatus.TRIAL,
        limit_messages=1000,
        limit_ai_requests=1000,
    )
    db = _make_mock_db()
    db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: (verif_id, uid, "manual@example.com")),
            SimpleNamespace(),  # set_config
            SimpleNamespace(first=lambda: (uid, "manual@example.com")),
            SimpleNamespace(scalar_one_or_none=lambda: existing_sub),
        ]
    )

    res = await EmailVerificationService(db).verify_email(raw_tok)
    assert res["status"] == "verified"
    assert [obj for obj in db.added if isinstance(obj, Subscription)] == []
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_repeated_invitation_acceptance_rejected_without_duplicate_subscription():
    raw_token = "replay-invite-token-1234567890"
    inv_id = uuid4()
    consumed_row = UserInvitation(
        id=inv_id,
        email="repeat@example.com",
        token_hash=hash_invitation_token(raw_token),
        status=InvitationStatus.CONSUMED.value,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db = _make_mock_db()
    db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: (inv_id, "repeat@example.com", "Repeat", "user", "email")),
            SimpleNamespace(first=lambda: None),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(scalar_one_or_none=lambda: None),
            SimpleNamespace(first=lambda: None),  # 2nd call: UPDATE ... RETURNING -> None
            SimpleNamespace(scalar_one_or_none=lambda: consumed_row),
        ]
    )

    svc = InvitationService(db)
    await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")
    with pytest.raises(HTTPException) as exc:
        await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")
    assert exc.value.status_code == 400
    assert len([obj for obj in db.added if isinstance(obj, Subscription)]) == 1


@pytest.mark.asyncio
async def test_subscription_creation_failure_rolls_back_acceptance_transaction():
    raw_token = "rollback-on-sub-failure-token-123456"
    inv_id = uuid4()
    db = _make_mock_db()
    db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: (inv_id, "rollback@example.com", "Rollback", "user", "email")),
            SimpleNamespace(first=lambda: None),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(scalar_one_or_none=lambda: None),
        ]
    )
    # 1st flush is for User, 2nd flush is inside ensure_beta_trial_subscription
    db.flush = AsyncMock(side_effect=[None, RuntimeError("db subscription failure")])

    svc = InvitationService(db)
    with pytest.raises(HTTPException) as exc:
        await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")

    assert exc.value.status_code == 500
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_integrity_error_rolls_back_with_409():
    raw_token = "integrity-error-sub-token-123456"
    inv_id = uuid4()
    db = _make_mock_db()
    db.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: (inv_id, "conflict@example.com", "Conflict", "user", "email")),
            SimpleNamespace(first=lambda: None),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(scalar_one_or_none=lambda: None),
        ]
    )
    db.flush = AsyncMock(side_effect=[None, IntegrityError("insert", {}, Exception("dup"))])

    svc = InvitationService(db)
    with pytest.raises(HTTPException) as exc:
        await svc.accept_invitation(raw_token=raw_token, password="StrongPassword123")

    assert exc.value.status_code == 409
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_beta_cohort_rejects_invitation_without_consuming_it():
    class CohortFull(Exception):
        sqlstate = "P4001"

    db = _make_mock_db()
    db.execute = AsyncMock(side_effect=[
        SimpleNamespace(first=lambda: (uuid4(), "full@example.com", "Full", "user", "email")),
        SimpleNamespace(first=lambda: None),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(scalar_one_or_none=lambda: None),
    ])
    db.flush = AsyncMock(side_effect=[None, DBAPIError("insert", {}, CohortFull())])

    with pytest.raises(HTTPException) as exc:
        await InvitationService(db).accept_invitation(
            raw_token="cohort-full-invitation-token-123456", password="StrongPassword123"
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Closed Beta merchant capacity reached"
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_active_paid_subscription_is_never_overwritten():
    uid = uuid4()
    active_sub = Subscription(
        user_id=uid,
        tier=SubscriptionTier.STARTER,
        status=SubscriptionStatus.ACTIVE,
        price_monthly=29.0,
        limit_messages=5000,
        limit_ai_requests=10000,
        extra_data={"plan": "starter"},
    )
    db = _make_mock_db()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: active_sub))

    result = await ensure_beta_trial_subscription(db, uid)
    assert result is active_sub
    assert result.tier == SubscriptionTier.STARTER
    assert result.status == SubscriptionStatus.ACTIVE
    assert result.limit_messages == 5000
    assert result.limit_ai_requests == 10000
    assert db.added == []
    db.flush.assert_not_awaited()
