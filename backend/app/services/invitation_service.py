"""Invitation lifecycle service: hashed tokens, atomic consumption, and audit trail."""

from datetime import datetime, timedelta, timezone
import hashlib
import secrets
from typing import Any, Dict, List, Optional
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from app.core.config import settings
from app.core.security import get_password_hash
from app.domains.auth.invitation_models import InvitationStatus, UserInvitation
from app.domains.auth.models import User, UserRole
from app.domains.billing.models import Subscription, SubscriptionStatus, SubscriptionTier
from app.services.admin_telemetry_service import AdminTelemetryService
from app.services.email_delivery import EmailDeliveryError, SmtpEmailProvider

logger = structlog.get_logger(__name__)

BETA_TRIAL_PLAN = "beta_trial"
BETA_TRIAL_DURATION_DAYS = 7
BETA_TRIAL_MESSAGE_LIMIT = 1000
BETA_TRIAL_AI_REQUEST_LIMIT = 1000
BETA_COHORT_LIMIT = 40


def is_beta_cohort_full_error(exc: DBAPIError) -> bool:
    """Recognize the database admission gate without exposing database details."""
    orig = exc.orig
    return getattr(orig, "sqlstate", None) == "P4001" or getattr(orig, "pgcode", None) == "P4001"


async def ensure_beta_trial_subscription(
    db: AsyncSession,
    user_id: UUID,
    now: Optional[datetime] = None,
) -> Optional[Subscription]:
    """Idempotently provision a bounded 7-day beta trial subscription for a user.

    Never overwrites or duplicates an existing Subscription row.
    """
    existing = (
        await db.execute(select(Subscription).where(Subscription.user_id == user_id))
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    started_at = now or datetime.now(timezone.utc)
    trial_end = started_at + timedelta(days=BETA_TRIAL_DURATION_DAYS)
    subscription = Subscription(
        user_id=user_id,
        tier=SubscriptionTier.FREE,
        status=SubscriptionStatus.TRIAL,
        price_monthly=0.0,
        price_annually=0.0,
        billing_cycle="monthly",
        currency="USD",
        started_at=started_at,
        expires_at=trial_end,
        trial_ends_at=trial_end,
        limit_messages=BETA_TRIAL_MESSAGE_LIMIT,
        limit_orders=5,
        limit_ai_requests=BETA_TRIAL_AI_REQUEST_LIMIT,
        limit_projects=1,
        limit_integrations=3,
        limit_storage_gb=0.1,
        limit_team_members=1,
        features={
            "ai_automation": True,
            "advanced_reports": False,
            "social_media_management": False,
            "conversation_memory": False,
            "order_automation": False,
            "api_access": False,
            "white_label": False,
            "custom_ai": False,
        },
        extra_data={
            "plan": BETA_TRIAL_PLAN,
            "overage_enabled": False,
        },
    )
    db.add(subscription)
    await db.flush()
    return subscription


def normalize_email(email: str) -> str:
    """Normalize email address for deterministic lookup and binding."""
    return str(email or "").strip().lower()


def hash_invitation_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a raw invitation token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def mask_email(email: str) -> str:
    """Mask local-part of an email for safe public validation responses."""
    norm = normalize_email(email)
    if "@" not in norm:
        return "***"
    local, domain = norm.split("@", 1)
    prefix = local[:2] if len(local) > 2 else local[:1]
    return f"{prefix}***@{domain}"


def _build_accept_url(raw_token: str) -> str:
    base = (getattr(settings, "FRONTEND_URL", "") or "https://app.automio.online").rstrip("/")
    return f"{base}/accept-invitation?token={quote(raw_token, safe='')}"


class InvitationService:
    """Service managing admin-issued invitations and verified account creation."""

    def __init__(self, db: AsyncSession, email_provider: Optional[SmtpEmailProvider] = None) -> None:
        self.db = db
        self.email_provider = email_provider or SmtpEmailProvider()

    async def _user_exists_by_email(self, norm_email: str) -> bool:
        """Check account existence safely under users RLS via auth_lookup_user_by_email."""
        try:
            row = (
                await self.db.execute(
                    text("SELECT id FROM public.auth_lookup_user_by_email(:email)"),
                    {"email": norm_email},
                )
            ).first()
            return row is not None
        except Exception:
            # Fallback for non-PostgreSQL unit test mocks that do not implement the PG function
            existing_user = (
                await self.db.execute(select(User).where(func.lower(User.email) == norm_email))
            ).scalar_one_or_none()
            return existing_user is not None

    async def create_invitation(
        self,
        *,
        email: str,
        name: Optional[str],
        role: str,
        created_by_user_id: Optional[UUID],
        expires_hours: Optional[int] = None,
        delivery_mode: str = "email",
    ) -> UserInvitation:
        """Create a single-use hashed invitation via email or one-time manual link."""
        mode = str(delivery_mode or "email").strip().lower()
        if mode not in ("email", "manual"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid delivery_mode")

        norm_email = normalize_email(email)
        ttl_hours = int(expires_hours or getattr(settings, "INVITATION_EXPIRE_HOURS", 24) or 24)
        now = datetime.now(timezone.utc)

        if await self._user_exists_by_email(norm_email):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An account with this email already exists")

        active_inv = (
            await self.db.execute(
                select(UserInvitation).where(
                    func.lower(UserInvitation.email) == norm_email,
                    UserInvitation.status == InvitationStatus.PENDING.value,
                )
            )
        ).scalar_one_or_none()
        if active_inv is not None:
            if active_inv.expires_at > now:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An active invitation already exists for this email")
            active_inv.status = InvitationStatus.EXPIRED.value
            await self.db.flush()

        if mode == "email":
            try:
                self.email_provider.validate_configured()
            except EmailDeliveryError as exc:
                await self.db.rollback()
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

        raw_token = secrets.token_urlsafe(32)
        accept_url = _build_accept_url(raw_token)
        invitation = UserInvitation(
            id=uuid4(),
            email=norm_email,
            name=name.strip() if name and name.strip() else None,
            role=UserRole(role).value if role in (UserRole.ADMIN.value, UserRole.USER.value) else UserRole.USER.value,
            delivery_mode=mode,
            token_hash=hash_invitation_token(raw_token),
            status=InvitationStatus.PENDING.value,
            created_by_user_id=created_by_user_id,
            expires_at=now + timedelta(hours=ttl_hours),
        )
        self.db.add(invitation)
        try:
            await self.db.flush()
        except IntegrityError as exc:
            await self.db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An active invitation already exists for this email") from exc

        if mode == "email":
            try:
                await self.email_provider.send_invitation_email(
                    recipient_email=norm_email,
                    accept_url=accept_url,
                    expires_hours=ttl_hours,
                    recipient_name=invitation.name,
                )
            except EmailDeliveryError as exc:
                await self.db.rollback()
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

        await self.db.commit()
        await self.db.refresh(invitation)
        invitation._one_time_accept_url = accept_url if mode == "manual" else None
        audit_action = "INVITATION_CREATED_MANUAL" if mode == "manual" else "INVITATION_CREATED"
        AdminTelemetryService.record_audit_action(
            audit_action,
            str(created_by_user_id or "admin"),
            f"Invitation {invitation.id} ({mode}) created for {norm_email}",
        )
        return invitation

    async def list_invitations(self, limit: int = 50) -> List[UserInvitation]:
        """List recent invitations ordered newest first."""
        res = await self.db.execute(
            select(UserInvitation).order_by(UserInvitation.created_at.desc()).limit(limit)
        )
        return list(res.scalars().all())

    async def revoke_invitation(self, invitation_id: UUID, actor_id: Optional[UUID]) -> UserInvitation:
        """Revoke a pending invitation so its token can no longer be used."""
        inv = (await self.db.execute(select(UserInvitation).where(UserInvitation.id == invitation_id))).scalar_one_or_none()
        if inv is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found")
        if inv.status != InvitationStatus.PENDING.value:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Cannot revoke invitation in '{inv.status}' state")

        inv.status = InvitationStatus.REVOKED.value
        inv.revoked_at = datetime.now(timezone.utc)
        await self.db.commit()
        await self.db.refresh(inv)
        AdminTelemetryService.record_audit_action("INVITATION_REVOKED", str(actor_id or "admin"), f"Revoked {inv.id}")
        return inv

    async def resend_invitation(self, invitation_id: UUID, actor_id: Optional[UUID]) -> UserInvitation:
        """Rotate token and resend a pending invitation email."""
        inv = (await self.db.execute(select(UserInvitation).where(UserInvitation.id == invitation_id))).scalar_one_or_none()
        if inv is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found")
        if inv.status != InvitationStatus.PENDING.value:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Cannot resend invitation in '{inv.status}' state")

        try:
            self.email_provider.validate_configured()
        except EmailDeliveryError as exc:
            await self.db.rollback()
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
        ttl_hours = int(getattr(settings, "INVITATION_EXPIRE_HOURS", 24) or 24)
        raw_token = secrets.token_urlsafe(32)
        inv.token_hash = hash_invitation_token(raw_token)
        inv.expires_at = datetime.now(timezone.utc) + timedelta(hours=ttl_hours)

        try:
            await self.email_provider.send_invitation_email(
                recipient_email=inv.email,
                accept_url=_build_accept_url(raw_token),
                expires_hours=ttl_hours,
                recipient_name=inv.name,
            )
        except EmailDeliveryError as exc:
            await self.db.rollback()
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

        await self.db.commit()
        await self.db.refresh(inv)
        AdminTelemetryService.record_audit_action("INVITATION_RESENT", str(actor_id or "admin"), f"Resent {inv.id}")
        return inv

    async def validate_token(self, raw_token: str) -> Dict[str, Any]:
        """Validate invitation token without consuming it or revealing arbitrary account existence."""
        cleaned = str(raw_token or "").strip()
        if len(cleaned) < 16:
            return {"valid": False, "status": "invalid"}

        inv = (
            await self.db.execute(
                select(UserInvitation).where(UserInvitation.token_hash == hash_invitation_token(cleaned))
            )
        ).scalar_one_or_none()
        if inv is None:
            return {"valid": False, "status": "invalid"}

        now = datetime.now(timezone.utc)
        if inv.status == InvitationStatus.PENDING.value and inv.expires_at <= now:
            return {"valid": False, "status": InvitationStatus.EXPIRED.value}
        if inv.status != InvitationStatus.PENDING.value:
            return {"valid": False, "status": inv.status}

        return {
            "valid": True,
            "status": InvitationStatus.PENDING.value,
            "masked_email": mask_email(inv.email),
            "name": inv.name,
            "expires_at": inv.expires_at.isoformat(),
        }

    async def accept_invitation(self, *, raw_token: str, password: str, name: Optional[str] = None) -> User:
        """Atomically consume a valid invitation token and create the verified user account."""
        cleaned = str(raw_token or "").strip()
        if len(cleaned) < 16:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or malformed invitation token")

        token_hash = hash_invitation_token(cleaned)
        now = datetime.now(timezone.utc)

        stmt = (
            update(UserInvitation)
            .where(
                UserInvitation.token_hash == token_hash,
                UserInvitation.status == InvitationStatus.PENDING.value,
                UserInvitation.expires_at > now,
            )
            .values(status=InvitationStatus.CONSUMED.value, consumed_at=now)
            .returning(
                UserInvitation.id,
                UserInvitation.email,
                UserInvitation.name,
                UserInvitation.role,
                UserInvitation.delivery_mode,
            )
        )
        claimed = (await self.db.execute(stmt)).first()
        if claimed is None:
            existing = (
                await self.db.execute(select(UserInvitation).where(UserInvitation.token_hash == token_hash))
            ).scalar_one_or_none()
            if existing is None:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid invitation token")
            if existing.status == InvitationStatus.PENDING.value and existing.expires_at <= now:
                existing.status = InvitationStatus.EXPIRED.value
                await self.db.commit()
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invitation has expired")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invitation cannot be used (status: {existing.status})",
            )

        inv_id, inv_email, inv_name, inv_role = claimed[:4]
        inv_delivery_mode = claimed[4] if len(claimed) > 4 else "email"
        norm_inv_email = normalize_email(inv_email)
        if await self._user_exists_by_email(norm_inv_email):
            await self.db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An account with this email already exists")

        # Manual invitations do not prove email inbox ownership and must stay restricted (is_active=False)
        is_email_verified = inv_delivery_mode == "email"
        new_user_id = uuid4()
        user = User(
            id=new_user_id,
            email=norm_inv_email,
            password_hash=get_password_hash(password),
            name=(name.strip() if name and name.strip() else inv_name) or norm_inv_email.split("@")[0],
            role=UserRole(inv_role) if inv_role in (UserRole.ADMIN.value, UserRole.USER.value) else UserRole.USER,
            is_active=is_email_verified,
        )
        try:
            await self.db.execute(
                text("SELECT set_config('app.current_user_id', :uid, true);"),
                {"uid": str(new_user_id)},
            )
        except Exception:
            pass
        self.db.add(user)
        try:
            await self.db.flush()
            await self.db.execute(
                update(UserInvitation).where(UserInvitation.id == inv_id).values(consumed_user_id=user.id)
            )
            await ensure_beta_trial_subscription(self.db, user.id, now=now)
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Account creation conflict") from exc
        except DBAPIError as exc:
            await self.db.rollback()
            if is_beta_cohort_full_error(exc):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Closed Beta merchant capacity reached") from exc
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to provision account subscription") from exc
        except HTTPException:
            await self.db.rollback()
            raise
        except Exception as exc:
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to provision account subscription",
            ) from exc

        AdminTelemetryService.record_audit_action("INVITATION_CONSUMED", str(user.id), f"Invitation {inv_id} accepted")
        logger.info("Invitation accepted and user created", invitation_id=str(inv_id), user_id=str(user.id))
        return user
