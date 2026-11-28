"""Dispatch Domain Schemas.

Pydantic models for dispatch intent validation, lease claims,
delivery verification, reconciliation, and audit logs.
"""

from datetime import datetime
from typing import Any, Dict, Optional, Union
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domains.ai.dispatch.models import (
    DispatchAuditEventType,
    DispatchIntentStatus,
    OrphanReconciliationStatus,
)


class DispatchIntentBase(BaseModel):
    """Base schema for dispatch intent data."""

    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    customer_id: UUID
    channel: str = Field(..., max_length=32)
    takeover_version: int = Field(..., ge=0)
    payload_hash: str = Field(..., max_length=64)


class DispatchIntentCreate(DispatchIntentBase):
    """Schema for initializing a new outbound dispatch intent."""

    model_config = ConfigDict(extra="forbid")

    intent_id: str = Field(..., max_length=64)
    token_id: str = Field(..., max_length=64)
    idempotency_key: str = Field(..., max_length=128)
    max_attempts: int = Field(default=3, ge=1, le=10)


class DispatchIntentRead(DispatchIntentBase):
    """Schema for reading a persisted dispatch intent."""

    model_config = ConfigDict(from_attributes=True)

    intent_id: str
    token_id: str
    status: str
    delivery_status: Optional[str] = None
    dispatch_phase: Optional[str] = None
    last_invocation_id: Optional[str] = None
    dispatched_at: Optional[datetime] = None
    idempotency_key: str
    provider_message_id: Optional[str] = None
    worker_id: Optional[str] = None
    lease_expires_at: Optional[datetime] = None
    attempt_count: int
    max_attempts: int
    error_details: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class DispatchIntentStatusUpdate(BaseModel):
    """Schema for applying status transitions to a dispatch intent."""

    model_config = ConfigDict(extra="forbid")

    error_details: Optional[str] = None


class LeaseClaimRequest(BaseModel):
    """Schema for requesting a distributed lease to dispatch an intent."""

    model_config = ConfigDict(extra="forbid")

    worker_id: str = Field(..., min_length=1, max_length=64)
    lease_duration_seconds: int = Field(default=30, ge=5, le=300)


class LeaseClaimResponse(BaseModel):
    """Result of an atomic conditional lease claim attempt."""

    acquired: bool
    intent_id: str
    worker_id: Optional[str] = None
    invocation_id: Optional[str] = None
    lease_token: Optional[str] = None
    lease_expires_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None


class ProviderVerificationStatus(BaseModel):
    """External provider status result for an in-flight or uncertain intent."""

    is_confirmed_sent: Optional[bool] = None
    provider_message_id: Optional[str] = None
    is_unverifiable: bool = False
    delivery_receipt_received: bool = False
    raw_details: Optional[str] = None


class ReconciliationDecision(BaseModel):
    """Actionable decision produced by the eight-branch reconciliation engine."""

    intent_id: str
    branch: str
    action_taken: str
    new_status: str
    notes: Optional[str] = None


class TakeoverQuarantineCreate(BaseModel):
    """Schema for recording a quarantined customer profile extra_data."""

    customer_profile_id: UUID
    project_id: UUID
    migration_id: str = "2026_11_24_takeover_quarantine"
    original_extra_data: Optional[Dict[str, Any]] = None
    quarantine_reason: str = Field(..., max_length=64)


class OrphanAcknowledgementCreate(BaseModel):
    """Schema for capturing unlinked provider delivery webhook receipt."""

    orphan_id: str = Field(..., max_length=64)
    project_id: UUID
    intent_id: Optional[str] = Field(None, max_length=64)
    customer_id: Optional[UUID] = None
    channel: str = Field(..., max_length=32)
    provider_message_id: str = Field(..., max_length=128)
    last_invocation_id: Optional[str] = Field(None, max_length=64)
    reconciliation_status: OrphanReconciliationStatus = OrphanReconciliationStatus.PENDING
    raw_payload: Optional[Dict[str, Any]] = None


class OrphanAcknowledgementRead(BaseModel):
    """Schema for reading an orphaned acknowledgement record."""

    model_config = ConfigDict(from_attributes=True)

    orphan_id: str
    project_id: UUID
    intent_id: Optional[str] = None
    customer_id: Optional[UUID] = None
    channel: str
    provider_message_id: str
    last_invocation_id: Optional[str] = None
    reconciliation_status: str
    observed_at: datetime
    resolved_at: Optional[datetime] = None
    raw_payload: Optional[Dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime


class OrphanAcknowledgementUpdate(BaseModel):
    """Schema for updating reconciliation status on an orphaned acknowledgement."""

    reconciliation_status: OrphanReconciliationStatus
    intent_id: Optional[str] = None
    resolved_at: Optional[datetime] = None


class DispatchAuditLogCreate(BaseModel):
    """Schema for creating an immutable audit journal entry."""

    project_id: UUID
    intent_id: Optional[str] = None
    orphan_id: Optional[str] = None
    event_type: Union[DispatchAuditEventType, str]
    previous_state: Optional[str] = None
    new_state: str
    payload_hash: Optional[str] = None
    provider_message_id: Optional[str] = None
    event_metadata: Optional[Dict[str, Any]] = None


class DispatchAuditLogRead(BaseModel):
    """Schema for reading an audit log entry."""

    model_config = ConfigDict(from_attributes=True)

    audit_id: UUID
    project_id: UUID
    intent_id: Optional[str] = None
    orphan_id: Optional[str] = None
    event_type: str
    previous_state: Optional[str] = None
    new_state: str
    payload_hash: Optional[str] = None
    provider_message_id: Optional[str] = None
    event_metadata: Optional[Dict[str, Any]] = None
    created_at: datetime
