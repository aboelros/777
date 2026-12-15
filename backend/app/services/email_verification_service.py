"""Email ownership verification challenge service for pending manual-invitation accounts."""

from datetime import datetime, timedelta, timezone
import secrets
from typing import Any, Dict, Optional
from urllib.parse import quote
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from app.core.config import settings
from app.domains.auth.invitation_models import InvitationStatus, UserEmailVerification, UserInvitation
from app.domains.auth.models import User
from app.services.admin_telemetry_service import AdminTelemetryService
from app.services.email_delivery import EmailDeliveryError, SmtpEmailProvider
from app.services.invitation_service import hash_invitation_token, mask_email, normalize_email

logger = structlog.get_logger(__name__)

_GENERIC_VERIF_MSG = "If an unverified invited account exists for this email, a verification link has been sent."


def _build_verify_url(raw_token: str) -> str:
    base = (getattr(settings, "FRONTEND_URL", "") or "https://app.automio.online").rstrip("/")
    return f"{base}/verify-email?token={quote(raw_token, safe='')}"


class EmailVerificationService:
    """Service managing single-use hashed email verification challenges."""

    def __init__(self, db: AsyncSession, email_provider: Optional[SmtpEmailProvider] = None) -> None:
        self.db = db
        self.email_provider = email_provider or SmtpEmailProvider()

    async def _lookup_user(self, norm_email: str) -> Optional[Dict[str, Any]]:
        try:
            row = (
                await self.db.execute(
                    text("SELECT id, email, is_active FROM public.auth_lookup_user_by_email(:email)"),
                    {"email": norm_email},
                )
            ).mappings().first()
            return dict(row) if row else None
        except Exception:
            u = (await self.db.execute(select(User).where(func.lower(User.email) == norm_email))).scalar_one_or_none()
            return {"id": u.id, "email": u.email, "is_active": u.is_active} if u else None

    async def request_verification(self, email: str) -> Dict[str, str]:
        """Issue and email a single-use verification link for an unverified invited user."""
        try:
            self.email_provider.validate_configured()
        except EmailDeliveryError as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

        norm_email = normalize_email(email)
        user_row = await self._lookup_user(norm_email)
        if not user_row or bool(user_row.get("is_active")):
            return {"status": "accepted", "message": _GENERIC_VERIF_MSG}

        user_id = user_row["id"]
        invited = (
            await self.db.execute(
                select(UserInvitation.id).where(
                    UserInvitation.consumed_user_id == user_id,
                    func.lower(UserInvitation.email) == norm_email,
                    UserInvitation.status == InvitationStatus.CONSUMED.value,
                )
            )
        ).first()
        if invited is None:
            return {"status": "accepted", "message": _GENERIC_VERIF_MSG}

        await self.db.execute(
            update(UserEmailVerification)
            .where(
                UserEmailVerification.user_id == user_id,
                UserEmailVerification.status == InvitationStatus.PENDING.value,
            )
            .values(status=InvitationStatus.REVOKED.value)
        )

        ttl_hours = int(getattr(settings, "INVITATION_EXPIRE_HOURS", 24) or 24)
        raw_token = secrets.token_urlsafe(32)
        verif = UserEmailVerification(
            id=uuid4(),
            user_id=user_id,
            email=norm_email,
            token_hash=hash_invitation_token(raw_token),
            status=InvitationStatus.PENDING.value,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=ttl_hours),
        )
        self.db.add(verif)
        await self.db.flush()

        try:
            await self.email_provider.send_verification_email(
                recipient_email=norm_email,
                verify_url=_build_verify_url(raw_token),
                expires_hours=ttl_hours,
            )
        except EmailDeliveryError as exc:
            await self.db.rollback()
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

        await self.db.commit()
        AdminTelemetryService.record_audit_action("EMAIL_VERIFICATION_SENT", str(user_id), f"Challenge {verif.id}")
        return {"status": "accepted", "message": _GENERIC_VERIF_MSG}

    async def validate_token(self, raw_token: str) -> Dict[str, Any]:
        """Validate a verification token without consuming it."""
        cleaned = str(raw_token or "").strip()
        if len(cleaned) < 16:
            return {"valid": False, "status": "invalid"}

        verif = (
            await self.db.execute(
                select(UserEmailVerification).where(
                    UserEmailVerification.token_hash == hash_invitation_token(cleaned)
                )
            )
        ).scalar_one_or_none()
        if verif is None:
            return {"valid": False, "status": "invalid"}

        now = datetime.now(timezone.utc)
        if verif.status == InvitationStatus.PENDING.value and verif.expires_at <= now:
            return {"valid": False, "status": InvitationStatus.EXPIRED.value}
        if verif.status != InvitationStatus.PENDING.value:
            return {"valid": False, "status": verif.status}

        return {"valid": True, "status": InvitationStatus.PENDING.value, "masked_email": mask_email(verif.email)}

    async def verify_email(self, raw_token: str) -> Dict[str, Any]:
        """Atomically consume a verification token and activate the bound user account."""
        cleaned = str(raw_token or "").strip()
        if len(cleaned) < 16:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid verification token")

        token_hash = hash_invitation_token(cleaned)
        now = datetime.now(timezone.utc)

        claimed = (
            await self.db.execute(
                update(UserEmailVerification)
                .where(
                    UserEmailVerification.token_hash == token_hash,
                    UserEmailVerification.status == InvitationStatus.PENDING.value,
                    UserEmailVerification.expires_at > now,
                )
                .values(status=InvitationStatus.CONSUMED.value, consumed_at=now)
                .returning(UserEmailVerification.id, UserEmailVerification.user_id, UserEmailVerification.email)
            )
        ).first()

        if claimed is None:
            existing = (
                await self.db.execute(
                    select(UserEmailVerification).where(UserEmailVerification.token_hash == token_hash)
                )
            ).scalar_one_or_none()
            if existing is None:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid verification token")
            if existing.status == InvitationStatus.PENDING.value and existing.expires_at <= now:
                existing.status = InvitationStatus.EXPIRED.value
                await self.db.commit()
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Verification token has expired")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Verification token cannot be used (status: {existing.status})",
            )

        verif_id, user_id, verif_email = claimed
        norm_email = normalize_email(verif_email)
        try:
            await self.db.execute(
                text("SELECT set_config('app.current_user_id', :uid, true);"),
                {"uid": str(user_id)},
            )
        except Exception:
            pass

        activated = (
            await self.db.execute(
                update(User)
                .where(User.id == user_id, func.lower(User.email) == norm_email, User.is_active.is_(False))
                .values(is_active=True)
                .returning(User.id, User.email)
            )
        ).first()
        if activated is None:
            await self.db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Account cannot be activated")

        try:
            from app.services.invitation_service import ensure_beta_trial_subscription

            await ensure_beta_trial_subscription(self.db, user_id, now=now)
            await self.db.commit()
        except Exception as sub_err:
            await self.db.rollback()
            from sqlalchemy.exc import DBAPIError
            from app.services.invitation_service import is_beta_cohort_full_error

            if isinstance(sub_err, DBAPIError) and is_beta_cohort_full_error(sub_err):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Closed Beta merchant capacity reached",
                ) from sub_err
            logger.error("Failed to provision beta trial subscription during email verification", user_id=str(user_id), error=str(sub_err))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to provision account subscription",
            ) from sub_err
        AdminTelemetryService.record_audit_action("EMAIL_VERIFICATION_COMPLETED", str(user_id), f"Challenge {verif_id}")
        logger.info("Email verified and account activated", verification_id=str(verif_id), user_id=str(user_id))
        return {"status": "verified", "user_id": user_id, "email": norm_email}
