"""
Tenant RAG Metadata ORM model for tracking retrieval generations.
"""
from uuid import uuid4
from sqlalchemy import Column, BigInteger, DateTime, ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func
from app.core.database import Base


class TenantRAGMetadata(Base):
    """Tracks monotonically increasing retrieval generation per tenant."""
    __tablename__ = "tenant_rag_metadata"

    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        primary_key=True
    )
    retrieval_generation = Column(BigInteger, nullable=False, default=1)
    last_invalidation_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False
    )
