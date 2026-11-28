"""AI Consumed Token Model.

Durable single-use outbound token guarantees for distributed dispatch idempotency.
"""

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.core.database import Base


class AIConsumedToken(Base):
    """Durable single-use outbound token guarantee model."""

    __tablename__ = "ai_consumed_tokens"

    token_id = Column(String(64), primary_key=True)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    customer_id = Column(UUID(as_uuid=True), ForeignKey("customer_profiles.id", ondelete="CASCADE"), nullable=False)
    channel = Column(String(32), nullable=False)
    takeover_version = Column(Integer, nullable=False)
    consumed_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("idx_ai_consumed_tokens_proj", "project_id"),
        Index("idx_ai_consumed_tokens_exp", "expires_at"),
    )
