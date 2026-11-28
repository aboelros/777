"""Dispatch Domain Bridge Adapter.

Provides dual-write integration between the legacy ``ai_dispatch_outbox``
service and the AUTH-007 ``DispatchIntentRepository`` without disrupting
the primary legacy execution path.

Retry & Crash Semantics:
    - **Retryable failures** (transient network, provider 5xx, DB contention):
      ``fail_outbox_job(..., retryable=True)`` sets the legacy outbox row to
      ``RETRYABLE``. On the dispatch intent, ``bridge_fail_intent`` transitions
      ``DISPATCHING`` -> ``DELIVERY_FAILED`` (or leaves the lease to expire).
    - **Permanent failures** (validation errors, exhausted attempts):
      ``fail_outbox_job(..., retryable=False)`` sets the legacy outbox row to
      terminal ``FAILED``, and ``bridge_fail_intent`` transitions the intent to
      ``DispatchIntentStatus.FAILED``.
    - **Crash between claim and execution**:
      Both outbox (``lease_timeout``) and dispatch intent (``lease_expires_at``)
      hold bounded leases. If a worker crashes mid-turn, neither completion nor
      failure is recorded; once the lease expires, a subsequent worker reclaims
      the job with a new fencing/lease token, fencing out any zombie worker.
"""

from datetime import datetime, timedelta, timezone
import hashlib
from typing import Any, Dict, Optional
from uuid import UUID

import structlog
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant_session import tenant_database_session
from app.domains.ai.dispatch.models import AIDispatchIntent, DispatchIntentStatus, DispatchPhase
from app.domains.ai.dispatch.repository import DispatchIntentRepository
from app.domains.ai.dispatch.schemas import DispatchIntentCreate
from app.services.ai_outbox_service import fail_outbox_job
from app.services.dispatch_recovery import poll_and_dispatch_outbox_batch, sweep_stale_dispatch_intents

logger = structlog.get_logger(__name__)


def build_intent_id(message_id: Any) -> str:
    """Build deterministic intent_id (<= 64 chars) from a message UUID."""
    return f"msg:{message_id}"[:64]


def build_token_id(message_id: Any) -> str:
    """Build deterministic staged token_id (<= 64 chars) from a message UUID."""
    return f"tok:{message_id}"[:64]


def build_payload_hash(project_id: Any, message_id: Any, content: Optional[str]) -> str:
    """Build deterministic SHA-256 payload hash (64 hex chars)."""
    raw = f"{project_id}:{message_id}:{content or ''}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def extract_takeover_version(extra_data: Optional[Dict[str, Any]]) -> int:
    """Safely extract non-negative takeover_version from customer extra_data."""
    if not isinstance(extra_data, dict):
        return 1
    try:
        return max(0, int(extra_data.get("takeover_version", 1)))
    except (TypeError, ValueError):
        return 1


def is_takeover_active(ai_enabled: Optional[bool], extra_data: Optional[Dict[str, Any]]) -> bool:
    """Return True if AI is disabled or human_takeover is active."""
    return ai_enabled is False or (isinstance(extra_data, dict) and bool(extra_data.get("human_takeover")))


async def _ensure_staged_token(
    db: AsyncSession,
    token_id: str,
    project_id: UUID,
    customer_id: UUID,
    channel: str,
    takeover_version: int,
) -> None:
    """Ensure a staged ai_consumed_tokens row exists to satisfy FK constraints."""
    stmt = text("""
        INSERT INTO public.ai_consumed_tokens (
            token_id, project_id, customer_id, channel, takeover_version, expires_at
        ) VALUES (:tid, :pid, :cid, :ch, :ver, :exp)
        ON CONFLICT (token_id) DO NOTHING;
    """)
    await db.execute(stmt, {
        "tid": token_id,
        "pid": project_id,
        "cid": customer_id,
        "ch": (channel or "unknown")[:32],
        "ver": takeover_version,
        "exp": datetime.now(timezone.utc) + timedelta(hours=24),
    })


async def bridge_create_intent(
    db: AsyncSession,
    project_id: UUID,
    customer_id: UUID,
    channel: str,
    message_id: UUID,
    dedup_key: str,
    takeover_version: int = 1,
    content: Optional[str] = None,
) -> Optional[str]:
    """Dual-write a staged AIDispatchIntent alongside the legacy outbox.

    Runs inside a nested savepoint so any failure is isolated and never aborts
    the primary legacy outbox transaction.
    """
    intent_id = build_intent_id(message_id)
    token_id = build_token_id(message_id)
    clean_key = str(dedup_key).strip()[:128]
    try:
        async with db.begin_nested():
            repo = DispatchIntentRepository(db)
            existing = await repo.get_by_intent_id(intent_id)
            if existing is not None:
                return existing.intent_id
            await _ensure_staged_token(db, token_id, project_id, customer_id, channel, takeover_version)
            schema = DispatchIntentCreate(
                intent_id=intent_id,
                token_id=token_id,
                project_id=project_id,
                customer_id=customer_id,
                channel=(channel or "unknown")[:32],
                takeover_version=max(0, int(takeover_version)),
                payload_hash=build_payload_hash(project_id, message_id, content),
                idempotency_key=clean_key,
            )
            await repo.create_intent(schema)
            return intent_id
    except Exception as exc:
        logger.warning("Dispatch bridge create_intent skipped", intent_id=intent_id, error=str(exc))
        return None


async def bridge_claim_lease(
    db: AsyncSession,
    message_id: Any,
    customer_id: UUID,
    worker_id: str = "webhook_processor",
    lease_duration_seconds: int = 60,
) -> Optional[str]:
    """Claim a dispatch lease in parallel with legacy outbox claim.

    Returns the acquired ``lease_token`` or ``None`` if unavailable/skipped.
    """
    intent_id = build_intent_id(message_id)
    try:
        async with db.begin_nested():
            repo = DispatchIntentRepository(db)
            intent = await repo.get_by_intent_id(intent_id)
            if intent is None:
                return None
            acquired, claimed = await repo.claim_lease(
                intent_id=intent_id,
                customer_id=customer_id,
                expected_version=intent.takeover_version,
                worker_id=worker_id,
                lease_duration_seconds=lease_duration_seconds,
            )
            if not acquired or claimed is None:
                return None
            return claimed.lease_token
    except Exception as exc:
        logger.warning("Dispatch bridge claim_lease skipped", intent_id=intent_id, error=str(exc))
        return None


async def bridge_complete_intent(
    db: AsyncSession,
    message_id: Any,
    lease_token: Optional[str],
    provider_message_id: Optional[str] = None,
) -> bool:
    """Mark the corresponding dispatch intent completed under lease fencing."""
    if not lease_token:
        return False
    intent_id = build_intent_id(message_id)
    try:
        async with db.begin_nested():
            repo = DispatchIntentRepository(db)
            await repo.complete_intent(
                intent_id=intent_id,
                expected_lease_token=lease_token,
                provider_message_id=provider_message_id,
            )
            return True
    except Exception as exc:
        logger.warning("Dispatch bridge complete_intent skipped", intent_id=intent_id, error=str(exc))
        return False


async def bridge_fail_intent(
    db: AsyncSession,
    message_id: Any,
    lease_token: Optional[str],
    error: str,
    retryable: bool = True,
) -> bool:
    """Transition a leased dispatch intent to DELIVERY_FAILED, FAILED, or UNCERTAIN (if INVOKING)."""
    if not lease_token:
        return False
    intent_id = build_intent_id(message_id)
    try:
        async with db.begin_nested():
            repo = DispatchIntentRepository(db)
            row = (await db.execute(
                select(AIDispatchIntent.status, AIDispatchIntent.dispatch_phase)
                .where(AIDispatchIntent.intent_id == intent_id)
                .with_for_update()
            )).fetchone()
            if row is None:
                return False
            cur_status, cur_phase = row[0], row[1]
            if cur_status == DispatchIntentStatus.UNCERTAIN.value or cur_phase in (
                DispatchPhase.INVOKING.value,
                DispatchPhase.COMPLETED.value,
                DispatchPhase.UNKNOWN.value,
            ):
                target = DispatchIntentStatus.UNCERTAIN
            else:
                target = DispatchIntentStatus.DELIVERY_FAILED if retryable else DispatchIntentStatus.FAILED
            await repo.update_status(
                intent_id=intent_id,
                expected_lease_token=lease_token,
                new_status=target,
                error_details=str(error)[:500],
            )
            return True
    except Exception as exc:
        logger.warning("Dispatch bridge fail_intent skipped", intent_id=intent_id, error=str(exc))
        return False


async def record_ai_failure_safely(
    proj_id: str,
    dedup_key: Optional[str],
    fencing_token: Optional[int],
    message_id: Any,
    lease_token: Optional[str],
    error: Exception,
    retryable: bool = True,
) -> bool:
    """Record outbox & dispatch intent failure using a fresh tenant DB session.

    Authoritatively reads the persisted ``dispatch_phase`` before deciding retryability:
    once an intent has reached ``INVOKING`` (or if phase lookup fails), ``retryable=True``
    is overridden to non-retryable ``UNCERTAIN`` / ``FAILED`` so ambiguous attempts can
    never be automatically retried. Returns ``True`` if fenced as ``UNCERTAIN``.
    """
    if dedup_key is None:
        return False
    intent_id = build_intent_id(message_id)
    fenced_uncertain = False
    try:
        async with tenant_database_session(proj_id) as fail_db:
            effective_retryable = False
            try:
                row = (await fail_db.execute(
                    select(AIDispatchIntent.status, AIDispatchIntent.dispatch_phase)
                    .where(AIDispatchIntent.intent_id == intent_id)
                    .with_for_update()
                )).fetchone()
                if row is None:
                    effective_retryable = False
                elif row[0] == DispatchIntentStatus.UNCERTAIN.value or row[1] in (
                    DispatchPhase.INVOKING.value,
                    DispatchPhase.UNKNOWN.value,
                    DispatchPhase.COMPLETED.value,
                ):
                    effective_retryable = False
                    fenced_uncertain = True
                else:
                    effective_retryable = bool(retryable)
            except Exception as lookup_exc:
                logger.error(
                    "Authoritative phase lookup failed; failing closed as non-retryable",
                    intent_id=intent_id,
                    error=str(lookup_exc),
                )
                effective_retryable = False
                fenced_uncertain = True

            await fail_outbox_job(
                fail_db, dedup_key, str(error), retryable=effective_retryable, fencing_token=fencing_token
            )
            if fenced_uncertain:
                if lease_token:
                    await bridge_fail_intent(fail_db, message_id, lease_token, str(error), retryable=False)
                else:
                    await fail_db.execute(
                        update(AIDispatchIntent)
                        .where(
                            AIDispatchIntent.intent_id == intent_id,
                            AIDispatchIntent.status == DispatchIntentStatus.DISPATCHING.value,
                        )
                        .values(
                            status=DispatchIntentStatus.UNCERTAIN.value,
                            error_details=str(error)[:500],
                            worker_id=None,
                            lease_token=None,
                            lease_expires_at=None,
                            updated_at=datetime.now(timezone.utc),
                        )
                    )
            else:
                await bridge_fail_intent(
                    fail_db, message_id, lease_token, str(error), retryable=effective_retryable
                )
            await fail_db.commit()
    except Exception as fail_exc:
        logger.warning("Failed recording AI outbox failure", dedup_key=dedup_key, error=str(fail_exc))
    return fenced_uncertain
