"""Authoritative human takeover guard for AI dispatch pipelines."""

from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from uuid import UUID

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.ai.dispatch.models import AIDispatchIntent, DispatchIntentStatus, DispatchPhase
from app.domains.ai.dispatch.repository import CASPreconditionFailedError, DispatchIntentRepository
from app.domains.customers.models import CustomerProfile
from app.services.ai_outbox_service import complete_outbox_job, fail_outbox_job

logger = structlog.get_logger(__name__)

_CANCELLABLE_INTENT_STATUSES = (
    DispatchIntentStatus.PENDING.value,
    DispatchIntentStatus.AUTHORIZED.value,
    DispatchIntentStatus.DELIVERY_FAILED.value,
    DispatchIntentStatus.DISPATCHING.value,
)


def is_takeover_active(
    ai_enabled: Optional[bool],
    extra_data: Optional[Dict[str, Any]],
) -> bool:
    """Return True when AI is disabled or human_takeover is active."""
    return ai_enabled is False or bool((extra_data or {}).get("human_takeover"))


async def abort_if_takeover_active(
    db: AsyncSession,
    project_id: UUID,
    customer_id: UUID,
    message_id: UUID,
    dedup_key: str,
) -> bool:
    """Lock customer profile; if takeover is active, fail outbox and cancel intent."""
    stmt = (
        select(CustomerProfile)
        .where(
            CustomerProfile.id == customer_id,
            CustomerProfile.project_id == project_id,
        )
        .with_for_update()
    )
    cust = (await db.execute(stmt)).scalar_one_or_none()
    if cust is None:
        reason = "customer_not_found_or_tenant_mismatch"
        target_status = DispatchIntentStatus.FAILED
    elif is_takeover_active(getattr(cust, "ai_enabled", True), getattr(cust, "extra_data", {})):
        reason = "human_takeover_active"
        target_status = DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED
    else:
        return False

    try:
        await fail_outbox_job(db, dedup_key, reason, retryable=False, auto_commit=False)

        repo = DispatchIntentRepository(db)
        intent_id = f"msg:{message_id}"[:64]
        intent = await repo.get_by_intent_id(intent_id)
        if intent is not None and intent.status in _CANCELLABLE_INTENT_STATUSES:
            if hasattr(repo, "transition_status"):
                await repo.transition_status(
                    intent.intent_id,
                    target_status,
                    reason=reason,
                )
            elif intent.status == DispatchIntentStatus.DISPATCHING.value and intent.lease_token:
                await repo.update_status(
                    intent_id=intent.intent_id,
                    expected_lease_token=intent.lease_token,
                    new_status=target_status,
                    error_details=reason,
                )
            else:
                await db.execute(
                    update(AIDispatchIntent)
                    .where(AIDispatchIntent.intent_id == intent.intent_id)
                    .values(
                        status=target_status.value,
                        error_details=reason,
                        worker_id=None,
                        lease_token=None,
                        lease_expires_at=None,
                        updated_at=datetime.now(timezone.utc),
                    )
                )

        await db.commit()
    except Exception as exc:
        logger.error(
            "Atomic takeover suppression failed",
            dedup_key=dedup_key,
            message_id=str(message_id),
            error=str(exc),
        )
        await db.rollback()
        raise
    return True


async def authorize_ai_dispatch(
    db: AsyncSession,
    project_id: UUID,
    customer_id: UUID,
    message_id: UUID,
    dedup_key: str,
    worker_id: str = "webhook_processor",
) -> Tuple[bool, Optional[str]]:
    """Fail-closed takeover check followed by dispatch lease claim and lock release."""
    if await abort_if_takeover_active(db, project_id, customer_id, message_id, dedup_key):
        return False, None

    repo = DispatchIntentRepository(db)
    intent = await repo.get_by_intent_id(f"msg:{message_id}"[:64])
    if intent is None:
        await fail_outbox_job(db, dedup_key, "missing_dispatch_intent", retryable=False, auto_commit=False)
        await db.commit()
        return False, None

    intent_status = getattr(intent, "status", None)
    if intent_status in ("PROVIDER_ACCEPTED", "SENT", "DELIVERY_CONFIRMED"):
        await complete_outbox_job(db, dedup_key)
        return False, None
    if intent_status in (
        "UNCERTAIN",
        "MANUAL_RECONCILIATION_REQUIRED",
        "CANCELLED_TAKEOVER_SUPERSEDED",
        "FAILED",
        "SENT_POST_TAKEOVER_RACE",
    ):
        await fail_outbox_job(
            db, dedup_key, f"intent_fenced:{intent_status}", retryable=False, auto_commit=False
        )
        await db.commit()
        return False, None
    is_active_lease = intent.is_lease_active() if hasattr(intent, "is_lease_active") else False
    if intent_status == "DISPATCHING" and is_active_lease:
        await fail_outbox_job(db, dedup_key, "dispatch_lease_active", retryable=True, auto_commit=False)
        await db.commit()
        return False, None
    if (
        intent_status == "DISPATCHING"
        and getattr(intent, "dispatch_phase", None) == DispatchPhase.INVOKING.value
        and not is_active_lease
    ):
        reason = "intent_fenced:stale_invoking"
        if intent.lease_token:
            try:
                await repo.update_status(
                    intent.intent_id, intent.lease_token, DispatchIntentStatus.UNCERTAIN, error_details=reason
                )
            except CASPreconditionFailedError:
                await db.rollback()
                return False, None
        else:
            await db.execute(
                update(AIDispatchIntent)
                .where(AIDispatchIntent.intent_id == intent.intent_id)
                .values(
                    status=DispatchIntentStatus.UNCERTAIN.value,
                    error_details=reason,
                    worker_id=None,
                    lease_token=None,
                    lease_expires_at=None,
                    updated_at=datetime.now(timezone.utc),
                )
            )
        await fail_outbox_job(db, dedup_key, reason, retryable=False, auto_commit=False)
        await db.commit()
        return False, None

    from app.services.dispatch_bridge import bridge_claim_lease

    lease_token = await bridge_claim_lease(db, message_id, customer_id, worker_id=worker_id)
    if lease_token is None:
        if getattr(intent, "attempt_count", 0) >= getattr(intent, "max_attempts", 3):
            await fail_outbox_job(db, dedup_key, "max_attempts_exhausted", retryable=False, auto_commit=False)
        else:
            await fail_outbox_job(db, dedup_key, "dispatch_lease_unavailable", retryable=True, auto_commit=False)
        await db.commit()
        return False, None
    await db.commit()
    return True, lease_token
