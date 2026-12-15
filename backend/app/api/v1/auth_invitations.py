"""Public invitation validation and acceptance endpoints."""

from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, EmailStr, Field, validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_auth_db
from app.core.rate_limit import limiter
from app.services.email_verification_service import EmailVerificationService
from app.services.invitation_service import InvitationService

router = APIRouter()


class ValidateInvitationRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=256)


class AcceptInvitationRequest(BaseModel):
    token: str = Field(..., min_length=16, max_length=256)
    password: str = Field(..., min_length=8, max_length=100)
    name: Optional[str] = Field(default=None, max_length=255)

    @validator("password")
    def validate_password(cls, v: str) -> str:
        if v != v.strip():
            raise ValueError("Password cannot start or end with whitespace")
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not any(c.islower() for c in v):
            raise ValueError("Password must contain at least one lowercase letter")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit")
        return v


class AcceptInvitationResponse(BaseModel):
    status: str
    user_id: UUID
    email: str
    email_verified: bool = True


@router.post("/validate")
@limiter.limit("20/minute")
async def validate_invitation(
    request: Request,
    payload: ValidateInvitationRequest,
    db: AsyncSession = Depends(get_auth_db),
) -> dict:
    """Check whether an invitation token is valid without exposing it in query strings."""
    svc = InvitationService(db)
    return await svc.validate_token(payload.token)


@router.post("/accept", response_model=AcceptInvitationResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute")
async def accept_invitation(
    request: Request,
    payload: AcceptInvitationRequest,
    db: AsyncSession = Depends(get_auth_db),
) -> AcceptInvitationResponse:
    """Atomically consume a valid invitation and create the verified user account."""
    svc = InvitationService(db)
    user = await svc.accept_invitation(
        raw_token=payload.token,
        password=payload.password,
        name=payload.name,
    )
    is_verified = bool(user.is_active)
    return AcceptInvitationResponse(
        status="verified" if is_verified else "pending_email_verification",
        user_id=user.id,
        email=user.email,
        email_verified=is_verified,
    )


class RequestEmailVerificationBody(BaseModel):
    email: EmailStr


@router.post("/request-verification", status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("3/minute")
async def request_email_verification(
    request: Request,
    payload: RequestEmailVerificationBody,
    db: AsyncSession = Depends(get_auth_db),
) -> dict:
    """Send a single-use verification link to an unverified invited account without enumeration."""
    svc = EmailVerificationService(db)
    return await svc.request_verification(str(payload.email))


@router.post("/verify-email/validate")
@limiter.limit("20/minute")
async def validate_email_verification(
    request: Request,
    payload: ValidateInvitationRequest,
    db: AsyncSession = Depends(get_auth_db),
) -> dict:
    """Validate an email verification token without consuming it."""
    svc = EmailVerificationService(db)
    return await svc.validate_token(payload.token)


@router.post("/verify-email", response_model=AcceptInvitationResponse)
@limiter.limit("5/minute")
async def complete_email_verification(
    request: Request,
    payload: ValidateInvitationRequest,
    db: AsyncSession = Depends(get_auth_db),
) -> AcceptInvitationResponse:
    """Atomically consume an email verification token and activate the bound account."""
    svc = EmailVerificationService(db)
    res = await svc.verify_email(payload.token)
    return AcceptInvitationResponse(
        status="verified",
        user_id=res["user_id"],
        email=res["email"],
        email_verified=True,
    )
