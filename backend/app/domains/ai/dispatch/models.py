"""Dispatch Domain Models.

Declares SQLAlchemy declarative models for durable AI dispatch intents,
takeover migration quarantine, orphaned acknowledgements, and audit logging.
"""

from datetime import datetime
from enum import Enum
from typing import Optional
from uuid import uuid4

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.sql import func

from app.core.database import Base
from app.domains.ai.models_tokens import AIConsumedToken  # noqa: F401


class DispatchPhase(str, Enum):
    """Execution phases for durable AI dispatch intents matching chk_dispatch_phase."""

    PREPARING = "PREPARING"
    CLAIMING = "CLAIMING"
    INVOKING = "INVOKING"
    COMPLETED = "COMPLETED"
    UNKNOWN = "UNKNOWN"
    FAILED = "FAILED"
    AUTHORIZED = "AUTHORIZED"


class DispatchIntentStatus(str, Enum):
    """Lifecycle states for durable outbound AI dispatch intents."""

    PENDING = "PENDING"
    AUTHORIZED = "AUTHORIZED"
    DISPATCHING = "DISPATCHING"
    PROVIDER_ACCEPTED = "PROVIDER_ACCEPTED"
    SENT = "SENT"  # Backward-compatible alias for PROVIDER_ACCEPTED
    DELIVERY_CONFIRMED = "DELIVERY_CONFIRMED"
    DELIVERY_FAILED = "DELIVERY_FAILED"
    SENT_POST_TAKEOVER_RACE = "SENT_POST_TAKEOVER_RACE"
    FAILED = "FAILED"
    CANCELLED_TAKEOVER_SUPERSEDED = "CANCELLED_TAKEOVER_SUPERSEDED"
    UNCERTAIN = "UNCERTAIN"
    MANUAL_RECONCILIATION_REQUIRED = "MANUAL_RECONCILIATION_REQUIRED"


class OrphanReconciliationStatus(str, Enum):
    """Status outcomes for reconciled orphaned external provider receipts."""

    PENDING = "PENDING"
    RECONCILED = "RECONCILED"
    UNMATCHED_INTENT_NOT_FOUND = "UNMATCHED_INTENT_NOT_FOUND"
    MANUAL_CONFLICT = "MANUAL_CONFLICT"
    STALE_SUPERSEDED = "STALE_SUPERSEDED"
    DUPLICATE_DIFFERENT_PMID = "DUPLICATE_DIFFERENT_PMID"
    TERMINAL_CONFLICT = "TERMINAL_CONFLICT"
    UNEXPECTED_STATE_CONFLICT = "UNEXPECTED_STATE_CONFLICT"


class DispatchAuditEventType(str, Enum):
    """Event classifications for state transitions and delivery reconciliation."""

    INTENT_CREATED = "INTENT_CREATED"
    LEASE_CLAIMED = "LEASE_CLAIMED"
    DISPATCH_SENT = "DISPATCH_SENT"
    DELIVERY_CONFIRMED = "DELIVERY_CONFIRMED"
    DISPATCH_FAILED = "DISPATCH_FAILED"
    ORPHAN_OBSERVED = "ORPHAN_OBSERVED"
    ORPHAN_RECONCILED = "ORPHAN_RECONCILED"
    TAKEOVER_SUPERSEDED = "TAKEOVER_SUPERSEDED"


class AIDispatchIntent(Base):
    """Durable intent for outbound message/media dispatch with distributed leasing."""

    __tablename__ = "ai_dispatch_intents"

    intent_id = Column(String(64), primary_key=True)
    token_id = Column(String(64), ForeignKey("ai_consumed_tokens.token_id", ondelete="RESTRICT"), nullable=False, unique=True)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False, index=True)
    customer_id = Column(UUID(as_uuid=True), ForeignKey("customer_profiles.id", ondelete="RESTRICT"), nullable=False, index=True)
    channel = Column(String(32), nullable=False)
    takeover_version = Column(Integer, nullable=False)
    payload_hash = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False, default=DispatchIntentStatus.AUTHORIZED.value, index=True)
    delivery_status = Column(String(32), nullable=True, default="PENDING")
    dispatch_phase = Column(String(32), nullable=True, default=DispatchPhase.AUTHORIZED.value)
    last_invocation_id = Column(String(64), nullable=True)
    lease_token = Column(String(64), nullable=True)
    dispatched_at = Column(DateTime(timezone=True), nullable=True)
    idempotency_key = Column(String(128), nullable=False, unique=True, index=True)
    provider_message_id = Column(String(128), nullable=True)
    worker_id = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    attempt_count = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=3)
    error_details = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        Index("idx_dispatch_intents_cust_status", "customer_id", "status"),
        Index("idx_dispatch_intents_lease", "status", "lease_expires_at"),
    )

    def is_lease_active(self, current_time: Optional[datetime] = None) -> bool:
        if self.status != DispatchIntentStatus.DISPATCHING.value or not self.lease_expires_at:
            return False
        now = current_time or datetime.now(self.lease_expires_at.tzinfo)
        return self.lease_expires_at > now


class TakeoverQuarantine(Base):
    """Quarantine ledger for malformed extra_data and takeover collision safety."""

    __tablename__ = "customer_profiles_migration_quarantine"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    customer_profile_id = Column(
        UUID(as_uuid=True),
        ForeignKey("customer_profiles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    migration_id = Column(String(64), nullable=False, default="2026_11_24_takeover_quarantine")
    original_extra_data = Column(JSONB, nullable=True)
    quarantine_reason = Column(String(64), nullable=False)
    quarantined_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("idx_quarantine_cust_mig", "customer_profile_id", "migration_id", unique=True),
    )


class AIDispatchOrphanedAcknowledgement(Base):
    """Persisted store for unmatched or unlinked provider webhook acknowledgements."""

    __tablename__ = "ai_dispatch_orphaned_acknowledgements"

    orphan_id = Column(String(64), primary_key=True)
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    intent_id = Column(
        String(64),
        ForeignKey("ai_dispatch_intents.intent_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    customer_id = Column(
        UUID(as_uuid=True),
        ForeignKey("customer_profiles.id", ondelete="RESTRICT"),
        nullable=True,
    )
    channel = Column(String(32), nullable=False)
    provider_message_id = Column(String(128), nullable=False, index=True)
    last_invocation_id = Column(String(64), nullable=True)
    reconciliation_status = Column(
        String(32),
        nullable=False,
        default=OrphanReconciliationStatus.PENDING.value,
        index=True,
    )
    observed_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    raw_payload = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        Index("idx_orphaned_ack_intent_status", "intent_id", "reconciliation_status"),
        Index("idx_orphaned_ack_proj_pmid", "project_id", "provider_message_id"),
    )


class AIDispatchAuditLog(Base):
    """Immutable audit journal tracking dispatch state transitions and races."""

    __tablename__ = "ai_dispatch_audit_log"

    audit_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    intent_id = Column(
        String(64),
        ForeignKey("ai_dispatch_intents.intent_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    orphan_id = Column(
        String(64),
        ForeignKey("ai_dispatch_orphaned_acknowledgements.orphan_id", ondelete="SET NULL"),
        nullable=True,
    )
    event_type = Column(String(64), nullable=False)
    previous_state = Column(String(64), nullable=True)
    new_state = Column(String(64), nullable=False)
    payload_hash = Column(String(64), nullable=True)
    provider_message_id = Column(String(128), nullable=True)
    event_metadata = Column("metadata", JSONB, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        index=True,
    )

    __table_args__ = (
        Index("idx_audit_log_intent_created", "intent_id", "created_at"),
    )
