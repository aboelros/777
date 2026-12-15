"""
Pydantic schemas and data validation models for administrative API endpoints.
"""

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Union
from uuid import UUID
from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator

from app.domains.auth.models import UserRole


class AdminUserCreate(BaseModel):
    """Payload for administrative user creation."""
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: str = Field(..., min_length=8, max_length=100)
    name: Optional[str] = Field(default=None, max_length=255)
    role: UserRole = UserRole.USER
    is_active: bool = True


class AdminUserUpdate(BaseModel):
    """Payload for updating an existing user account."""
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, max_length=255)
    role: Optional[UserRole] = None
    is_active: Optional[bool] = None


class ResetPasswordRequest(BaseModel):
    """Payload for resetting a user account password."""
    model_config = ConfigDict(extra="forbid")

    new_password: str = Field(..., min_length=8, max_length=100)


class UserListItem(BaseModel):
    """Response model for user listing."""
    id: UUID
    email: str
    name: Optional[str] = None
    role: UserRole
    is_active: bool
    email_verified: Optional[bool] = None
    verification_status: Literal["verified", "unverified", "unknown"] = "unknown"
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class SubscriptionOverrideRequest(BaseModel):
    """Payload for overriding a user's subscription tier and resource quotas."""
    model_config = ConfigDict(extra="forbid")

    tier: Optional[str] = None
    limits: Optional[Dict[str, Union[int, float]]] = None
    billing_cycle: Optional[Literal["monthly", "annually", "internal_owner_test"]] = None
    reason: Optional[str] = Field(default=None, max_length=255)


class PlatformSettingsUpdate(BaseModel):
    """Payload for updating non-emergency platform settings."""
    model_config = ConfigDict(extra="forbid")

    user_registration_enabled: Optional[bool] = None
    default_free_messages: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    default_free_orders: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    ai_primary_model: Optional[str] = Field(default=None, max_length=100)
    ai_temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    system_announcement: Optional[str] = Field(default=None, max_length=1000)


class EmergencyStopUpdateRequest(BaseModel):
    """Restricted payload for dedicated emergency-stop mutation."""
    model_config = ConfigDict(extra="forbid")

    halted: bool
    confirm_phrase: Literal["CONFIRM_EMERGENCY_STOP_CHANGE"]
    reason: str = Field(..., min_length=5, max_length=500)


class ProjectStatusUpdate(BaseModel):
    """Payload for toggling project active status."""
    model_config = ConfigDict(extra="forbid")

    is_active: bool
