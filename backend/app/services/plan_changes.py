"""Account-scoped plan requests. No provider charges or payment receipts are created."""

from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from app.core.subscription_plans import get_tier_info
from app.domains.admin.models import AdminAuditLog
from app.domains.auth.models import User, UserRole
from app.domains.billing.models import Subscription, SubscriptionStatus, SubscriptionTier
from app.services.beta_quota import RESOURCES, counts


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tier: SubscriptionTier
    billing_cycle: Literal["monthly", "annually"]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "decline"]
    reference: str | None = Field(default=None, min_length=5, max_length=80, pattern=r"^[a-zA-Z0-9_.:/-]+$")


async def _account(db, uid, *, admin=False):
    await db.execute(text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(uid)})
    user = await db.scalar(select(User).where(User.id == uid, User.is_active.is_(True)))
    if not user or (admin and user.role != UserRole.ADMIN):
        raise HTTPException(403, "Active account with the required role is unavailable")
    return user


async def latest(db, uid):
    await _account(db, uid)
    row = (await db.execute(text("""
        SELECT id,tier,billing_cycle,price_usd,status,created_at,resolved_at
        FROM public.plan_change_requests WHERE user_id=:uid
        ORDER BY created_at DESC LIMIT 1
    """), {"uid": uid})).mappings().first()
    return {"request": dict(row) if row else None}


def _price(tier, cycle):
    return get_tier_info(tier)["annual_price" if cycle == "annually" else "monthly_price"]


async def submit(db, uid, change):
    user = await _account(db, uid)
    free = change.tier == SubscriptionTier.FREE
    cycle = "monthly" if free else change.billing_cycle
    sub = await db.scalar(select(Subscription).where(Subscription.user_id == uid))
    now = await db.scalar(text("SELECT clock_timestamp()"))
    active = sub and sub.status == SubscriptionStatus.ACTIVE and (not sub.expires_at or sub.expires_at > now)
    if (free and not active) or (active and sub.tier == change.tier and (free or sub.billing_cycle == cycle)):
        raise HTTPException(409, "Already on this plan")
    row = (await db.execute(text("""
        INSERT INTO public.plan_change_requests (id,user_id,email,tier,billing_cycle,price_usd)
        VALUES (:id,:uid,:email,:tier,:cycle,:price)
        ON CONFLICT (user_id) WHERE status='pending' DO NOTHING
        RETURNING id,tier,billing_cycle,price_usd,status,created_at
    """), {"id": uuid4(), "uid": uid, "email": user.email, "tier": change.tier.value,
           "cycle": cycle, "price": _price(change.tier, cycle)})).mappings().first()
    if not row:
        raise HTTPException(409, "Change request already pending")
    await db.commit()
    return {"request": dict(row)}


async def cancel(db, uid, request_id):
    await _account(db, uid)
    updated = await db.scalar(text("""
        UPDATE public.plan_change_requests SET status='cancelled', resolved_at=clock_timestamp()
        WHERE id=:id AND user_id=:uid AND status='pending' RETURNING id
    """), {"id": request_id, "uid": uid})
    if not updated:
        raise HTTPException(404, "Pending request not found")
    await db.commit()
    return {"status": "cancelled"}


async def pending(db, actor):
    await _account(db, actor, admin=True)
    rows = (await db.execute(text("""
        SELECT id,user_id,email,tier,billing_cycle,price_usd,created_at
        FROM public.plan_change_requests WHERE status='pending'
        ORDER BY created_at LIMIT 100
    """))).mappings()
    return {"items": [dict(row) for row in rows]}


async def _activate(db, row):
    # Only a locked, previously submitted request supplies the target and terms.
    uid, cycle, tier = row["user_id"], row["billing_cycle"], SubscriptionTier(row["tier"])
    if row["price_usd"] != _price(tier, cycle):
        raise HTTPException(409, "Catalog price changed. Ask the account to submit a new request.")
    user = await _account(db, uid)
    if user.email != row["email"]:
        raise HTTPException(409, "Account details changed. Request a fresh confirmation.")
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"team:{uid}"})
    plan = get_tier_info(tier)
    limits = plan["limits"]
    if await db.scalar(text("SELECT count(*) FROM public.owner_team_seats")) > limits["team_members"]:
        raise HTTPException(409, "Reduce team seats before switching to this plan")
    sub = await db.scalar(select(Subscription).where(Subscription.user_id == uid).with_for_update())
    now = await db.scalar(text("SELECT clock_timestamp()"))
    if not sub:
        sub = Subscription(user_id=uid)
        db.add(sub)
    elif sub.stripe_subscription_id or sub.billing_cycle == "internal_owner_test":
        raise HTTPException(409, "Manage this account through its existing billing channel")
    elif sub.tier != SubscriptionTier.FREE and sub.status == SubscriptionStatus.ACTIVE and (
        not sub.expires_at or sub.expires_at > now
    ):
        raise HTTPException(409, "Reconcile the current paid period before replacing access")
    extra = dict(sub.extra_data or {})
    if extra.get("plan") == "beta_trial":
        for resource in RESOURCES:
            usage = counts(extra, resource)
            if usage["reserved"] or usage["uncertain"]:
                raise HTTPException(409, "Resolve outstanding trial usage first")
        # Preserve the trial ledger and retire only the active trial marker.
        extra["plan"] = "manual"
        sub.extra_data = extra
    sub.tier, sub.status, sub.billing_cycle = tier, SubscriptionStatus.ACTIVE, cycle
    sub.price_monthly, sub.price_annually = plan["monthly_price"], plan["annual_price"]
    sub.currency, sub.started_at = "USD", now
    sub.trial_ends_at = sub.cancelled_at = sub.next_billing_date = None
    # An approved manual term has a finite expiry, never an automatic renewal.
    sub.expires_at = None if tier == SubscriptionTier.FREE else await db.scalar(text("""
        SELECT CAST(:start AS timestamptz) + make_interval(months => :months)
    """), {"start": now, "months": 12 if cycle == "annually" else 1})
    for key in ("messages", "orders", "ai_requests", "projects", "integrations", "storage_gb", "team_members"):
        setattr(sub, "limit_" + key, limits[key])
    sub.features = {k: v for k, v in limits.items() if isinstance(v, bool)}
    await db.flush()


async def review(db, actor, request_id, decision):
    await _account(db, actor, admin=True)
    row = (await db.execute(text("""
        SELECT * FROM public.plan_change_requests WHERE id=:id AND status='pending' FOR UPDATE
    """), {"id": request_id})).mappings().first()
    if not row:
        raise HTTPException(409, "Request is no longer pending")
    if row["user_id"] == actor:
        raise HTTPException(409, "A different administrator must review this request")
    status = "declined"
    if decision.decision == "approve":
        if not decision.reference:
            raise HTTPException(422, "Verified settlement or authorization reference required")
        await _activate(db, row)
        await _account(db, actor, admin=True)
        status = "completed"
    resolved = await db.scalar(text("""
        UPDATE public.plan_change_requests SET status=:status,resolved_at=clock_timestamp()
        WHERE id=:id AND status='pending' RETURNING id
    """), {"status": status, "id": request_id})
    if not resolved:
        raise HTTPException(409, "Request is no longer pending")
    db.add(AdminAuditLog(
        action="PLAN_REQUEST_" + status.upper(), actor_id=str(actor), target=str(row["user_id"]),
        safe_metadata={"request": str(request_id), "tier": row["tier"], "cycle": row["billing_cycle"],
                       "price_usd": str(row["price_usd"]), "reference": decision.reference},
    ))
    await db.commit()
    return {"status": status}
