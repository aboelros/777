"""Dispatch Intent Repository.

Persistent access, atomic leasing, orphan locking, CAS updates, and audit journaling under caller-owned transactions.
"""
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple
from uuid import UUID, uuid4
import structlog
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from app.domains.ai.dispatch.models import (
    AIDispatchAuditLog, AIDispatchIntent, AIDispatchOrphanedAcknowledgement,
    DispatchIntentStatus, DispatchPhase, OrphanReconciliationStatus, TakeoverQuarantine,
)
from app.domains.ai.dispatch.schemas import (
    DispatchAuditLogCreate, DispatchIntentCreate, OrphanAcknowledgementCreate, TakeoverQuarantineCreate,
)

logger = structlog.get_logger(__name__)


class CASPreconditionFailedError(Exception):
    """Raised when atomic Compare-And-Swap update rowcount is not exactly 1."""
    pass


class DispatchIntentRepository:
    """Repository for dispatch intents, orphan receipts, and audit journals."""

    ALLOWED_DISPATCHING_TRANSITIONS = {
        DispatchIntentStatus.PROVIDER_ACCEPTED, DispatchIntentStatus.DELIVERY_FAILED,
        DispatchIntentStatus.FAILED, DispatchIntentStatus.UNCERTAIN,
        DispatchIntentStatus.MANUAL_RECONCILIATION_REQUIRED,
        DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED, DispatchIntentStatus.SENT_POST_TAKEOVER_RACE,
    }

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_intent(self, data: DispatchIntentCreate) -> AIDispatchIntent:
        """Create and stage a new dispatch intent."""
        intent = AIDispatchIntent(
            intent_id=data.intent_id, token_id=data.token_id, project_id=data.project_id,
            customer_id=data.customer_id, channel=data.channel, takeover_version=data.takeover_version,
            payload_hash=data.payload_hash, status=DispatchIntentStatus.AUTHORIZED.value,
            idempotency_key=data.idempotency_key, delivery_status="PENDING", dispatch_phase=DispatchPhase.AUTHORIZED.value,
            last_invocation_id=None, lease_token=None, dispatched_at=None, provider_message_id=None,
            max_attempts=data.max_attempts, attempt_count=0,
        )
        self.session.add(intent)
        await self.session.flush()
        return intent

    async def get_by_intent_id(self, intent_id: str) -> Optional[AIDispatchIntent]:
        res = await self.session.execute(select(AIDispatchIntent).where(AIDispatchIntent.intent_id == intent_id))
        return res.scalar_one_or_none()

    async def get_intent_by_id_for_update(self, intent_id: str) -> Optional[AIDispatchIntent]:
        res = await self.session.execute(select(AIDispatchIntent).where(AIDispatchIntent.intent_id == intent_id).with_for_update())
        return res.scalar_one_or_none()

    async def get_orphan_by_id_for_update(self, orphan_id: str) -> Optional[AIDispatchOrphanedAcknowledgement]:
        res = await self.session.execute(select(AIDispatchOrphanedAcknowledgement).where(AIDispatchOrphanedAcknowledgement.orphan_id == orphan_id).with_for_update())
        return res.scalar_one_or_none()

    async def claim_lease(
        self, intent_id: str, customer_id: UUID, expected_version: int, worker_id: str, lease_duration_seconds: int = 30
    ) -> Tuple[bool, Optional[AIDispatchIntent]]:
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=lease_duration_seconds)
        new_inv_id, new_lease_token = str(uuid4()), str(uuid4())
        stmt = (
            update(AIDispatchIntent)
            .where(and_(
                AIDispatchIntent.intent_id == intent_id, AIDispatchIntent.customer_id == customer_id,
                AIDispatchIntent.takeover_version == expected_version, AIDispatchIntent.provider_message_id.is_(None),
                AIDispatchIntent.attempt_count < AIDispatchIntent.max_attempts,
                or_(
                    AIDispatchIntent.status.in_([
                        DispatchIntentStatus.AUTHORIZED.value,
                        DispatchIntentStatus.DELIVERY_FAILED.value,
                    ]),
                    and_(AIDispatchIntent.status == DispatchIntentStatus.DISPATCHING.value,
                         AIDispatchIntent.dispatch_phase == DispatchPhase.CLAIMING.value,
                         AIDispatchIntent.lease_expires_at.is_not(None), AIDispatchIntent.lease_expires_at <= now),
                ),
            ))
            .values(
                status=DispatchIntentStatus.DISPATCHING.value, delivery_status="CLAIMED", dispatch_phase=DispatchPhase.CLAIMING.value,
                last_invocation_id=new_inv_id, lease_token=new_lease_token, worker_id=worker_id,
                lease_expires_at=expires_at, attempt_count=AIDispatchIntent.attempt_count + 1, updated_at=now,
            )
            .execution_options(synchronize_session="fetch")
        )
        res = await self.session.execute(stmt)
        if res.rowcount == 0:
            return False, None
        await self.session.flush()
        return True, await self.get_by_intent_id(intent_id)

    async def execute_branch_7_cas(
        self, intent_id: str, project_id: UUID, invocation_id: Optional[str], provider_message_id: str,
        observed_at: datetime, expected_lease_token: Optional[str] = None
    ) -> AIDispatchIntent:
        valid_delivery, valid_phases = ["CLAIMED", "UNCERTAIN_OUTCOME"], [DispatchPhase.INVOKING.value, DispatchPhase.UNKNOWN.value]
        inv_clause = (AIDispatchIntent.last_invocation_id == invocation_id) if invocation_id is not None else AIDispatchIntent.last_invocation_id.is_(None)
        conds = [
            AIDispatchIntent.intent_id == intent_id, AIDispatchIntent.project_id == project_id, inv_clause,
            or_(AIDispatchIntent.delivery_status.in_(valid_delivery), and_(AIDispatchIntent.delivery_status.is_(None), AIDispatchIntent.status.in_(valid_delivery + ["DISPATCHING", "UNCERTAIN"]))),
            or_(AIDispatchIntent.dispatch_phase.in_(valid_phases), AIDispatchIntent.dispatch_phase.is_(None)),
            AIDispatchIntent.provider_message_id.is_(None),
        ]
        if expected_lease_token is not None:
            conds.append(AIDispatchIntent.lease_token == expected_lease_token)
        stmt = (
            update(AIDispatchIntent).where(and_(*conds)).values(
                delivery_status="DISPATCHED", dispatch_phase=DispatchPhase.COMPLETED.value,
                status=DispatchIntentStatus.DELIVERY_CONFIRMED.value, provider_message_id=provider_message_id,
                dispatched_at=observed_at, worker_id=None, lease_token=None, lease_expires_at=None, updated_at=datetime.now(timezone.utc),
            )
        )
        res = await self.session.execute(stmt)
        if res.rowcount != 1:
            raise CASPreconditionFailedError(f"CAS precondition failed on intent {intent_id}: rowcount was {res.rowcount}")
        await self.session.flush()
        intent = await self.get_by_intent_id(intent_id)
        assert intent is not None
        return intent

    async def create_audit_entry(self, data: DispatchAuditLogCreate) -> AIDispatchAuditLog:
        audit = AIDispatchAuditLog(
            project_id=data.project_id, intent_id=data.intent_id, orphan_id=data.orphan_id,
            event_type=data.event_type.value if hasattr(data.event_type, "value") else str(data.event_type),
            previous_state=data.previous_state, new_state=data.new_state, payload_hash=data.payload_hash,
            provider_message_id=data.provider_message_id, event_metadata=data.event_metadata,
        )
        self.session.add(audit)
        await self.session.flush()
        return audit

    async def create_orphan_acknowledgement(self, data: OrphanAcknowledgementCreate) -> AIDispatchOrphanedAcknowledgement:
        orphan = AIDispatchOrphanedAcknowledgement(
            orphan_id=data.orphan_id, project_id=data.project_id, intent_id=data.intent_id,
            customer_id=data.customer_id, channel=data.channel, provider_message_id=data.provider_message_id,
            last_invocation_id=data.last_invocation_id, reconciliation_status=data.reconciliation_status.value,
            raw_payload=data.raw_payload,
        )
        self.session.add(orphan)
        await self.session.flush()
        return orphan

    async def update_orphan_status(
        self, orphan_id: str, new_status: OrphanReconciliationStatus, resolved_at: Optional[datetime] = None
    ) -> Optional[AIDispatchOrphanedAcknowledgement]:
        orphan = await self.get_orphan_by_id_for_update(orphan_id)
        if not orphan:
            return None
        orphan.reconciliation_status = new_status.value
        orphan.resolved_at = resolved_at or datetime.now(timezone.utc)
        orphan.updated_at = datetime.now(timezone.utc)
        await self.session.flush()
        return orphan

    async def update_status(
        self, intent_id: str, expected_lease_token: str, new_status: DispatchIntentStatus, error_details: Optional[str] = None
    ) -> Optional[AIDispatchIntent]:
        if not expected_lease_token or not expected_lease_token.strip():
            raise ValueError("expected_lease_token must be a non-empty string for fenced update.")
        allowed_vals = {s.value for s in self.ALLOWED_DISPATCHING_TRANSITIONS}
        target_val = new_status.value if hasattr(new_status, "value") else str(new_status)
        if target_val not in allowed_vals:
            raise ValueError(f"Transition to '{target_val}' not allowed from DISPATCHING.")
        conds = [
            AIDispatchIntent.intent_id == intent_id,
            AIDispatchIntent.status == DispatchIntentStatus.DISPATCHING.value,
            AIDispatchIntent.lease_token == expected_lease_token,
        ]
        if target_val == DispatchIntentStatus.DELIVERY_FAILED.value:
            conds.append(
                or_(
                    AIDispatchIntent.dispatch_phase.is_(None),
                    AIDispatchIntent.dispatch_phase.notin_([
                        DispatchPhase.INVOKING.value,
                        DispatchPhase.COMPLETED.value,
                        DispatchPhase.UNKNOWN.value,
                    ]),
                )
            )
        stmt = (
            update(AIDispatchIntent).where(and_(*conds)).values(
                status=target_val, error_details=error_details, worker_id=None,
                lease_token=None, lease_expires_at=None, updated_at=datetime.now(timezone.utc),
            )
        )
        res = await self.session.execute(stmt)
        if res.rowcount != 1:
            raise CASPreconditionFailedError(f"Lease update failed for intent {intent_id}: rowcount was {res.rowcount}")
        await self.session.flush()
        return await self.get_by_intent_id(intent_id)

    async def mark_invoking(self, intent_id: str, expected_lease_token: str) -> bool:
        """Record the irreversible pre-HTTP INVOKING fence under an active lease; does not commit."""
        if not expected_lease_token or not expected_lease_token.strip():
            return False
        now = datetime.now(timezone.utc)
        stmt = update(AIDispatchIntent).where(and_(
            AIDispatchIntent.intent_id == intent_id, AIDispatchIntent.status == DispatchIntentStatus.DISPATCHING.value,
            AIDispatchIntent.dispatch_phase == DispatchPhase.CLAIMING.value, AIDispatchIntent.lease_token == expected_lease_token,
            AIDispatchIntent.lease_expires_at.is_not(None), AIDispatchIntent.lease_expires_at > now,
        )).values(dispatch_phase=DispatchPhase.INVOKING.value, updated_at=now)
        res = await self.session.execute(stmt)
        if res.rowcount == 1:
            await self.session.flush()
            return True
        return False

    async def complete_intent(
        self, intent_id: str, expected_lease_token: str,
        provider_message_id: Optional[str] = None, observed_at: Optional[datetime] = None,
        confirmed_delivery: bool = False,
    ) -> Optional[AIDispatchIntent]:
        """Mark a DISPATCHING intent as completed under lease-token fencing."""
        if not expected_lease_token or not expected_lease_token.strip():
            raise ValueError("expected_lease_token must be a non-empty string for fenced completion.")
        now = datetime.now(timezone.utc)
        target_status = DispatchIntentStatus.DELIVERY_CONFIRMED.value if confirmed_delivery else DispatchIntentStatus.PROVIDER_ACCEPTED.value
        stmt = (
            update(AIDispatchIntent).where(and_(
                AIDispatchIntent.intent_id == intent_id, AIDispatchIntent.status == DispatchIntentStatus.DISPATCHING.value,
                AIDispatchIntent.lease_token == expected_lease_token,
            )).values(
                status=target_status, delivery_status="DISPATCHED", dispatch_phase=DispatchPhase.COMPLETED.value,
                provider_message_id=provider_message_id, dispatched_at=observed_at or now,
                worker_id=None, lease_token=None, lease_expires_at=None, updated_at=now,
            )
        )
        res = await self.session.execute(stmt)
        if res.rowcount != 1:
            raise CASPreconditionFailedError(f"Lease completion failed for intent {intent_id}: rowcount was {res.rowcount}")
        await self.session.flush()
        return await self.get_by_intent_id(intent_id)

    async def get_stale_dispatching(self, current_time: datetime, limit: int = 50) -> List[AIDispatchIntent]:
        res = await self.session.execute(select(AIDispatchIntent).where(and_(AIDispatchIntent.status == DispatchIntentStatus.DISPATCHING.value, AIDispatchIntent.lease_expires_at < current_time)).order_by(AIDispatchIntent.lease_expires_at.asc()).limit(limit))
        return list(res.scalars().all())

    async def get_stale_pending(self, cutoff_time: datetime, limit: int = 50) -> List[AIDispatchIntent]:
        res = await self.session.execute(select(AIDispatchIntent).where(and_(AIDispatchIntent.status == DispatchIntentStatus.PENDING.value, AIDispatchIntent.created_at < cutoff_time)).order_by(AIDispatchIntent.created_at.asc()).limit(limit))
        return list(res.scalars().all())

    async def get_uncertain_intents(self, cutoff_time: datetime, limit: int = 50) -> List[AIDispatchIntent]:
        res = await self.session.execute(select(AIDispatchIntent).where(and_(AIDispatchIntent.status == DispatchIntentStatus.UNCERTAIN.value, AIDispatchIntent.updated_at < cutoff_time)).order_by(AIDispatchIntent.updated_at.asc()).limit(limit))
        return list(res.scalars().all())

    async def create_quarantine_record(self, data: TakeoverQuarantineCreate) -> TakeoverQuarantine:
        quarantine = TakeoverQuarantine(
            customer_profile_id=data.customer_profile_id, project_id=data.project_id,
            migration_id=data.migration_id, original_extra_data=data.original_extra_data,
            quarantine_reason=data.quarantine_reason,
        )
        self.session.add(quarantine)
        await self.session.flush()
        return quarantine
