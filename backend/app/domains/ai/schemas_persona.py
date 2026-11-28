"""
Pydantic validation schemas for Dynamic Persona Engine.
Enforces bounded personality dimensions, dialect validation, and draft/version lifecycles.
"""

from typing import Dict, Any, Optional, List
from uuid import UUID
from datetime import datetime
from enum import Enum
from pydantic import BaseModel, Field, conint


class SupportedDialect(str, Enum):
    """Supported linguistic dialects for conversational intelligence."""
    EGYPTIAN_ARABIC = "egyptian_arabic"
    GULF_ARABIC = "gulf_arabic"
    LEVANTINE_ARABIC = "levantine_arabic"
    MODERN_STANDARD_ARABIC = "modern_standard_arabic"
    ENGLISH_US = "english_us"
    ENGLISH_UK = "english_uk"


class PersonalityTraits(BaseModel):
    """Bounded personality dimensions on a 1-5 discrete Likert scale."""
    friendliness: conint(ge=1, le=5) = Field(4, description="Warmth and approachability (1=detached, 5=exceptionally warm)")
    enthusiasm: conint(ge=1, le=5) = Field(4, description="Energy level and passion (1=calm/subdued, 5=high energy)")
    conciseness: conint(ge=1, le=5) = Field(3, description="Brevity of explanations (1=elaborate/verbose, 5=bulleted/brief)")
    humor: conint(ge=1, le=5) = Field(2, description="Playfulness and wit (1=strictly serious, 5=witty/humorous)")
    premium: conint(ge=1, le=5) = Field(3, description="Exclusivity and sophistication (1=budget/accessible, 5=luxury/curated)")


class SalesObjectives(BaseModel):
    """Configurable strategic goals for business representation."""
    lead_qualification: bool = True
    product_discovery: bool = True
    conversion: bool = True
    upselling: bool = True
    cross_selling: bool = True
    cart_recovery: bool = True
    customer_support: bool = True
    retention: bool = True


class PersonaDraftUpdate(BaseModel):
    """Payload to update the uncommitted draft state of a persona."""
    name: Optional[str] = Field(None, max_length=100)
    role_title: Optional[str] = Field(None, max_length=100)
    brand_name: Optional[str] = Field(None, max_length=255)
    brand_bio: Optional[str] = Field(None, max_length=2000)
    industry: Optional[str] = Field(None, max_length=100)
    primary_language: Optional[str] = Field(None, max_length=10)
    preferred_dialect: Optional[SupportedDialect] = None
    formality_level: Optional[conint(ge=1, le=5)] = None
    personality_traits: Optional[PersonalityTraits] = None
    sales_objectives: Optional[SalesObjectives] = None
    objection_guidelines: Optional[str] = Field(None, max_length=4000)
    system_instructions: Optional[str] = Field(None, max_length=4000)


class PersonaPublishRequest(BaseModel):
    """Request to publish working draft into an immutable new version."""
    change_summary: Optional[str] = Field(None, max_length=500, description="Reason or summary of changes")
    expected_version_lock: Optional[int] = Field(None, description="Current version_lock for optimistic concurrency")


class PersonaRollbackRequest(BaseModel):
    """Request to roll back active persona to a historical version."""
    target_version_number: int = Field(..., ge=1, description="Version number to restore")


class PersonaPreviewRequest(BaseModel):
    """Request to simulate conversation with given persona settings."""
    message: str = Field(..., min_length=1, max_length=1000)
    dialect: Optional[SupportedDialect] = None
    formality_level: Optional[conint(ge=1, le=5)] = None
    personality_traits: Optional[PersonalityTraits] = None
    sales_objectives: Optional[SalesObjectives] = None
    custom_system_prompt: Optional[str] = None


class PersonaPreviewResponse(BaseModel):
    """Result of simulation preview."""
    reply: str
    dialect_used: str
    traits_applied: Dict[str, int]
    objectives_enabled: List[str]
    latency_ms: float


class PersonaVersionResponse(BaseModel):
    """Representation of an immutable persona version."""
    id: UUID
    version_number: int
    snapshot: Dict[str, Any]
    change_summary: Optional[str]
    created_by: Optional[UUID]
    created_at: datetime


class PersonaResponse(BaseModel):
    """Full persona state including active configuration and draft."""
    id: UUID
    project_id: UUID
    name: str
    role_title: str
    brand_name: Optional[str]
    brand_bio: Optional[str]
    industry: str
    primary_language: str
    preferred_dialect: str
    formality_level: int
    personality_traits: Dict[str, int]
    sales_objectives: Dict[str, bool]
    objection_guidelines: Optional[str]
    system_instructions: Optional[str]
    draft_config: Dict[str, Any]
    active_version_id: Optional[UUID]
    active_version_number: Optional[int]
    version_lock: int
    is_active: bool
    created_at: datetime
    updated_at: Optional[datetime]
