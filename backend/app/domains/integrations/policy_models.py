"""Database models for Centralized Integration Control Center policies and audit logs."""

from uuid import uuid4

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.core.database import Base


class IntegrationGlobalPolicy(Base):
    """Platform-wide availability policy for each supported integration provider."""

    __tablename__ = "integration_global_policies"

    provider = Column(String(50), primary_key=True)
    is_enabled = Column(Boolean, nullable=False, default=False)
    updated_by = Column(String(255), nullable=False, default="system")
    reason = Column(Text, nullable=True)
    version = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class IntegrationAccountPolicy(Base):
    """Per-account (project) availability policy for each integration provider."""

    __tablename__ = "integration_account_policies"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    provider = Column(String(50), nullable=False)
    is_enabled = Column(Boolean, nullable=False, default=False)
    updated_by = Column(String(255), nullable=False, default="system")
    reason = Column(Text, nullable=True)
    version = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("project_id", "provider", name="uq_integration_account_policy_proj_prov"),
        Index("idx_integration_account_policy_proj_prov", "project_id", "provider"),
    )


class IntegrationPolicyAuditLog(Base):
    """Immutable audit log of global, account, and bulk integration policy changes."""

    __tablename__ = "integration_policy_audit_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    admin_actor = Column(String(255), nullable=False)
    provider = Column(String(50), nullable=False, index=True)
    scope = Column(String(32), nullable=False)  # 'global' | 'account' | 'bulk_account'
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    previous_enabled = Column(Boolean, nullable=True)
    new_enabled = Column(Boolean, nullable=False)
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
