"""Schemas for Developer Apps.

Ensures api_secret is never exposed in response models.
"""
from datetime import datetime
from typing import Optional
from uuid import UUID
from pydantic import BaseModel, Field


class DeveloperAppCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    description: Optional[str] = Field(None, max_length=1000)
    website_url: Optional[str] = Field(None, max_length=255)


class DeveloperAppUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=255)
    description: Optional[str] = Field(None, max_length=1000)
    website_url: Optional[str] = Field(None, max_length=255)
    is_active: Optional[bool] = None


class DeveloperAppResponse(BaseModel):
    id: UUID
    developer_id: UUID
    name: str
    description: Optional[str] = None
    website_url: Optional[str] = None
    api_key: str
    is_active: bool
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}
