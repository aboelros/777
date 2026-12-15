"""Persistent append-only administrative audit log model."""

from uuid import uuid4
from sqlalchemy import Column, DateTime, Index, JSON, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.core.database import Base


class AdminAuditLog(Base):
    """Append-only audit trail for administrative mutations."""

    __tablename__ = "admin_audit_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    actor_id = Column(String(255), nullable=False, index=True)
    action = Column(String(100), nullable=False, index=True)
    target = Column(String(255), nullable=True)
    outcome = Column(String(32), nullable=False, default="success")
    details = Column(Text, nullable=True)
    safe_metadata = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)

    __table_args__ = (
        Index("idx_admin_audit_logs_created_at_id", "created_at", "id"),
    )
