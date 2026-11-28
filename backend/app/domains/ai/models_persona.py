"""
Business Persona and Persona Version database models.
Strictly tenant-partitioned with immutable versioning.
"""

from datetime import datetime
from uuid import uuid4
from sqlalchemy import (
    Column, String, Text, Integer, Boolean, DateTime,
    ForeignKey, Index, UniqueConstraint
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.core.database import Base


class BusinessPersona(Base):
    """
    Tenant-scoped Dynamic AI Persona configuration.
    Maintains active configuration and working draft state.
    """
    __tablename__ = "business_personas"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True
    )

    # Identity Fields
    name = Column(String(100), default="Alex", nullable=False)
    role_title = Column(String(100), default="مستشار مبيعات", nullable=False)
    brand_name = Column(String(255), nullable=True)
    brand_bio = Column(Text, nullable=True)
    industry = Column(String(100), default="general", nullable=False)

    # Linguistic and Dialect Controls
    primary_language = Column(String(10), default="ar", nullable=False)
    preferred_dialect = Column(String(50), default="egyptian_arabic", nullable=False)
    formality_level = Column(Integer, default=3, nullable=False)  # 1 (Casual) to 5 (Formal)

    # Bounded Personality Traits (1 to 5)
    personality_traits = Column(
        JSONB,
        default=lambda: {
            "friendliness": 4,
            "enthusiasm": 4,
            "conciseness": 3,
            "humor": 2,
            "premium": 3
        },
        nullable=False
    )

    # Configurable Sales Strategy Objectives
    sales_objectives = Column(
        JSONB,
        default=lambda: {
            "lead_qualification": True,
            "product_discovery": True,
            "conversion": True,
            "upselling": True,
            "cross_selling": True,
            "cart_recovery": True,
            "customer_support": True,
            "retention": True
        },
        nullable=False
    )

    # Communication Guidelines
    objection_guidelines = Column(Text, nullable=True)
    system_instructions = Column(Text, nullable=True)

    # Draft / Work-in-Progress Storage (Unpublished edits)
    draft_config = Column(JSONB, default=dict, nullable=False)

    # Active Immutable Version Pointer
    active_version_id = Column(
        UUID(as_uuid=True),
        ForeignKey("persona_versions.id", ondelete="SET NULL", use_alter=True, name="fk_persona_active_version"),
        nullable=True
    )

    # Concurrency and Lifecycle
    version_lock = Column(Integer, default=1, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    project = relationship("Project", backref="business_persona")
    versions = relationship(
        "PersonaVersion",
        back_populates="persona",
        cascade="all, delete-orphan",
        order_by="desc(PersonaVersion.version_number)",
        foreign_keys="PersonaVersion.persona_id"
    )

    __table_args__ = (
        Index("idx_persona_project", "project_id"),
        Index("idx_persona_active", "is_active"),
    )

    def __repr__(self) -> str:
        return f"<BusinessPersona {self.name} (project={self.project_id})>"


class PersonaVersion(Base):
    """
    Immutable historical snapshot of a BusinessPersona configuration.
    Enforces auditability, rollback, and concurrency safety.
    """
    __tablename__ = "persona_versions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    persona_id = Column(
        UUID(as_uuid=True),
        ForeignKey("business_personas.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    version_number = Column(Integer, nullable=False)
    snapshot = Column(JSONB, nullable=False)
    change_summary = Column(Text, nullable=True)

    created_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    # Relationships
    persona = relationship("BusinessPersona", back_populates="versions", foreign_keys=[persona_id])
    author = relationship("User", backref="created_persona_versions")

    __table_args__ = (
        UniqueConstraint("persona_id", "version_number", name="uq_persona_version_number"),
        Index("idx_persona_version_project", "project_id"),
        Index("idx_persona_version_created", "created_at"),
    )

    def __repr__(self) -> str:
        return f"<PersonaVersion v{self.version_number} (persona={self.persona_id})>"
