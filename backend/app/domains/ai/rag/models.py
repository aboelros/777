"""
SQLAlchemy ORM models for tenant-isolated Knowledge Documents and Vector Chunks.
"""
from uuid import uuid4
from sqlalchemy import (
    Column, String, Text, Integer, Float, Boolean, DateTime,
    ForeignKey, Index, JSON, ARRAY
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.core.database import Base


class KnowledgeDocument(Base):
    """Normalized ingested knowledge document scoped to a project tenant."""
    __tablename__ = "knowledge_documents"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )
    title = Column(String(255), nullable=False)
    source_type = Column(String(50), nullable=False, default="document")  # document, catalog, faq, policy, web
    source_id = Column(String(255), nullable=True)  # External or domain entity ID
    raw_content = Column(Text, nullable=False)
    content_hash = Column(String(64), nullable=False, index=True)
    file_type = Column(String(20), nullable=True)  # txt, pdf, docx, json
    file_size_bytes = Column(Integer, nullable=True)
    metadata_info = Column(JSONB, default=dict)
    ingestion_status = Column(String(50), nullable=False, default="pending")  # pending, processing, indexed, failed
    error_message = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    chunks = relationship(
        "KnowledgeChunk",
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True
    )

    __table_args__ = (
        Index("idx_kdocs_project_status", "project_id", "ingestion_status"),
        Index("idx_kdocs_project_hash", "project_id", "content_hash"),
    )

    def __repr__(self) -> str:
        return f"<KnowledgeDocument {self.id} title={self.title} status={self.ingestion_status}>"


class KnowledgeChunk(Base):
    """Semantic text chunk with vector embeddings scoped to a project tenant."""
    __tablename__ = "knowledge_chunks"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )
    document_id = Column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )
    chunk_index = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    token_count = Column(Integer, nullable=False, default=0)
    embedding = Column(ARRAY(Float), nullable=True)
    embedding_model = Column(String(100), nullable=True)
    embedding_version = Column(String(50), nullable=True)
    metadata_info = Column(JSONB, default=dict)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    # Relationships
    document = relationship("KnowledgeDocument", back_populates="chunks")

    __table_args__ = (
        Index("idx_kchunks_project_doc", "project_id", "document_id"),
        Index("idx_kchunks_project_idx", "project_id", "chunk_index"),
    )

    def __repr__(self) -> str:
        return f"<KnowledgeChunk {self.id} doc={self.document_id} idx={self.chunk_index}>"
