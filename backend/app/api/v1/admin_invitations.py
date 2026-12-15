"""Admin-only endpoints for creating, listing, resending, and revoking invitations."""

from datetime import datetime
from typing import List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_auth_db
from app.core.rate_limit import limiter
from app.core.security import get_current_user_id, require_role
from app.domains.auth.models import UserRole
from app.services.invitation_service import InvitationService

router = APIRouter(dependencies=[Depends(require_role("admin"))])


class InvitationCreateRequest(BaseModel):
    email: EmailStr
    name: Optional[str] = Field(default=None, max_length=255)
    role: UserRole = UserRole.USER
    expires_hours: Optional[int] = Field(default=24, ge=1, le=168)
    delivery_mode: Literal["email", "manual"] = "email"


class InvitationResponse(BaseModel):
    id: UUID
    email: str
    name: Optional[str]
    role: str
    delivery_mode: str = "email"
    status: str
    expires_at: datetime
    consumed_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    created_at: datetime

    class Config:
        from_attributes = True


class InvitationCreateResponse(InvitationResponse):
    accept_url: Optional[str] = None
    email_sent: bool = False


@router.post("", response_model=InvitationCreateResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def create_invitation(
    request: Request,
    payload: InvitationCreateRequest,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_auth_db),
) -> InvitationCreateResponse:
    """Issue a single-use hashed invitation via email or one-time manual link."""
    svc = InvitationService(db)
    inv = await svc.create_invitation(
        email=str(payload.email),
        name=payload.name,
        role=payload.role.value,
        created_by_user_id=UUID(current_user_id),
        expires_hours=payload.expires_hours,
        delivery_mode=payload.delivery_mode,
    )
    return InvitationCreateResponse(
        id=inv.id,
        email=inv.email,
        name=inv.name,
        role=inv.role,
        delivery_mode=inv.delivery_mode,
        status=inv.status,
        expires_at=inv.expires_at,
        consumed_at=inv.consumed_at,
        revoked_at=inv.revoked_at,
        created_at=inv.created_at,
        accept_url=getattr(inv, "_one_time_accept_url", None),
        email_sent=(inv.delivery_mode == "email"),
    )


@router.get("", response_model=List[InvitationResponse])
async def list_invitations(
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_auth_db),
) -> List[InvitationResponse]:
    """List recent invitations."""
    svc = InvitationService(db)
    return await svc.list_invitations(limit=limit)


@router.post("/{invitation_id}/resend", response_model=InvitationResponse)
@limiter.limit("5/minute")
async def resend_invitation(
    request: Request,
    invitation_id: UUID,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_auth_db),
) -> InvitationResponse:
    """Rotate token and resend a pending invitation."""
    svc = InvitationService(db)
    return await svc.resend_invitation(invitation_id, UUID(current_user_id))


@router.post("/{invitation_id}/revoke", response_model=InvitationResponse)
async def revoke_invitation(
    invitation_id: UUID,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_auth_db),
) -> InvitationResponse:
    """Revoke a pending invitation."""
    svc = InvitationService(db)
    return await svc.revoke_invitation(invitation_id, UUID(current_user_id))
