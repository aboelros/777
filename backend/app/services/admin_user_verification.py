"""Authoritative email verification status resolver for Admin user listings.

Never infers verification from `User.is_active` and never mutates user rows.
Returns `unknown` if authoritative evidence is missing or inconsistent.
"""

from typing import Dict, Iterable, Literal, Optional, Tuple
from uuid import UUID
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.auth.invitation_models import (
    InvitationStatus,
    UserEmailVerification,
    UserInvitation,
)
from app.domains.auth.models import User

VerificationState = Tuple[Literal["verified", "unverified", "unknown"], Optional[bool]]


async def resolve_users_email_verification(
    db: AsyncSession, users: Iterable[User]
) -> Dict[UUID, VerificationState]:
    """Resolve authoritative verification status from verification challenges and consumed invitations."""
    user_list = list(users)
    if not user_list:
        return {}

    user_ids = [u.id for u in user_list]
    verif_rows = (
        await db.execute(
            select(
                UserEmailVerification.user_id,
                UserEmailVerification.status,
                UserEmailVerification.consumed_at,
            ).where(UserEmailVerification.user_id.in_(user_ids))
        )
    ).all()

    inv_rows = (
        await db.execute(
            select(
                UserInvitation.consumed_user_id,
                UserInvitation.delivery_mode,
                UserInvitation.status,
                UserInvitation.consumed_at,
            ).where(UserInvitation.consumed_user_id.in_(user_ids))
        )
    ).all()

    verif_by_user: Dict[UUID, list] = {}
    for uid, st, consumed_at in verif_rows:
        verif_by_user.setdefault(uid, []).append((st, consumed_at))

    inv_by_user: Dict[UUID, list] = {}
    for row in inv_rows:
        uid, mode, st = row[0], row[1], row[2]
        consumed_at = row[3] if len(row) > 3 else None
        inv_by_user.setdefault(uid, []).append((mode, st, consumed_at))

    resolved: Dict[UUID, VerificationState] = {}
    for u in user_list:
        v_list = verif_by_user.get(u.id, [])
        i_list = inv_by_user.get(u.id, [])

        has_inconsistent_verif = any(
            (st == InvitationStatus.CONSUMED.value and consumed_at is None)
            or (st != InvitationStatus.CONSUMED.value and consumed_at is not None)
            for st, consumed_at in v_list
        )
        has_inconsistent_invite = any(
            (st == InvitationStatus.CONSUMED.value and consumed_at is None)
            or (st != InvitationStatus.CONSUMED.value and consumed_at is not None)
            for _, st, consumed_at in i_list
        )

        has_valid_consumed_verif = any(
            st == InvitationStatus.CONSUMED.value and consumed_at is not None
            for st, consumed_at in v_list
        )
        has_valid_email_invite = any(
            st == InvitationStatus.CONSUMED.value and mode == "email" and consumed_at is not None
            for mode, st, consumed_at in i_list
        )

        if has_valid_consumed_verif or has_valid_email_invite:
            resolved[u.id] = ("verified", True)
            continue

        if has_inconsistent_verif or has_inconsistent_invite:
            resolved[u.id] = ("unknown", None)
            continue

        has_non_consumed_verif = any(
            st in (
                InvitationStatus.PENDING.value,
                InvitationStatus.EXPIRED.value,
                InvitationStatus.REVOKED.value,
            )
            and consumed_at is None
            for st, consumed_at in v_list
        )
        has_manual_invite = any(
            st == InvitationStatus.CONSUMED.value and mode == "manual" and consumed_at is not None
            for mode, st, consumed_at in i_list
        )
        if has_non_consumed_verif or has_manual_invite:
            resolved[u.id] = ("unverified", False)
            continue

        resolved[u.id] = ("unknown", None)

    return resolved
