"""Owner-controlled project access. In-app invites never create platform accounts."""

from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.core.context import TenantContext
from app.core.subscription_plans import TIER_LIMITS
from app.domains.billing.models import Subscription, SubscriptionTier, SubscriptionStatus
from app.domains.projects.models import Project, ProjectMember, ProjectRole


def owner_only(tenant: TenantContext):
    if tenant.role != ProjectRole.OWNER.value or tenant.membership_id or not tenant.user_id:
        raise HTTPException(403, "Only the project owner can manage access")


async def bind_actor(db, user_id: UUID):
    await db.execute(text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(user_id)})


async def directory(db, tenant):
    rows = await db.execute(text("""
        SELECT user_id, role, name, email FROM public.project_team_directory
        WHERE project_id=:project ORDER BY (role='owner') DESC, lower(name), user_id
    """), {"project": tenant.project_id})
    return [dict(row) for row in rows.mappings()]


async def _seats(db, owner_id, target=None):
    sub = await db.scalar(select(Subscription).where(Subscription.user_id == owner_id))
    limit = TIER_LIMITS[SubscriptionTier.FREE]["team_members"]
    if sub:
        now = await db.scalar(text("SELECT clock_timestamp()"))
        active = sub.status == SubscriptionStatus.ACTIVE or (
            sub.status == SubscriptionStatus.TRIAL and sub.trial_ends_at and sub.trial_ends_at > now
        )
        if active and (not sub.expires_at or sub.expires_at > now):
            limit = sub.limit_team_members if sub.limit_team_members is not None else TIER_LIMITS[sub.tier]["team_members"]
    used, existing = (await db.execute(text("""
        SELECT count(*), count(*) FILTER (WHERE user_id=CAST(:target AS uuid))
        FROM public.owner_team_seats
    """), {"target": target})).one()
    if target and not existing and used >= limit:
        raise HTTPException(409, "Team seat limit reached")
    return {"used": used, "limit": limit}


async def _admit(db, tenant, recipient_id, email, role, *, invite):
    owner_only(tenant)
    if role == ProjectRole.OWNER or recipient_id == tenant.user_id:
        raise HTTPException(400, "Cannot add or replace the owner")
    # One collaborator counts once across all projects belonging to this owner.
    # Serialize competing admissions before reading the current seat count.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"team:{tenant.user_id}"})
    project = await db.scalar(select(Project).where(
        Project.id == tenant.project_id, Project.owner_id == tenant.user_id,
        Project.is_active.is_(True),
    ).with_for_update())
    if not project:
        raise HTTPException(404, "Active project not found")
    if await db.scalar(select(ProjectMember.id).where(
        ProjectMember.project_id == tenant.project_id, ProjectMember.user_id == recipient_id,
    )):
        raise HTTPException(409, "Already a member")
    await _seats(db, tenant.user_id, recipient_id)
    params = {"project": tenant.project_id, "recipient": recipient_id}
    await db.execute(text("""
        DELETE FROM public.team_invitations
        WHERE project_id=:project AND recipient_id=:recipient AND expires_at<=clock_timestamp()
    """), params)
    if invite:
        row = (await db.execute(text("""
            INSERT INTO public.team_invitations
                (id, project_id, project_name, owner_id, recipient_id, email, role)
            VALUES (:id, :project, :name, :owner, :recipient, :email, :role)
            ON CONFLICT (project_id,recipient_id) DO NOTHING
            RETURNING id, expires_at
        """), {**params, "id": uuid4(), "owner": tenant.user_id, "name": project.name,
               "email": email, "role": role.value})).mappings().first()
        if not row:
            raise HTTPException(409, "Invitation already pending")
        return {"status": "pending", **row}
    if await db.scalar(text("""
        SELECT id FROM public.team_invitations WHERE project_id=:project AND recipient_id=:recipient
    """), params):
        raise HTTPException(409, "Invitation already pending")
    created = await db.scalar(insert(ProjectMember).values(
        project_id=tenant.project_id, user_id=recipient_id, role=role,
    ).on_conflict_do_nothing(index_elements=["project_id", "user_id"]).returning(ProjectMember.id))
    if not created:
        raise HTTPException(409, "Already a member")
    return {"status": "success", "project_id": tenant.project_id}


async def add_by_email(db, tenant, email, role, *, invite=False):
    owner_only(tenant)
    if role == ProjectRole.OWNER:
        raise HTTPException(400, "Cannot add another owner")
    # Use the existing case-insensitive, ambiguity-rejecting lookup. Never fetch
    # credentials or return an account ID to the caller before admission.
    target = (await db.execute(text("""
        SELECT id, email FROM public.auth_lookup_user_by_email(:email) WHERE is_active
    """), {"email": email.strip().lower()})).one_or_none()
    if not target:
        raise HTTPException(404, "Active Automio account required")
    result = await _admit(db, tenant, target.id, target.email, role, invite=invite)
    await db.commit()
    return result


async def sent(db, tenant):
    owner_only(tenant)
    result = await db.execute(text("""
        SELECT id,email,role,expires_at FROM public.team_invitations
        WHERE owner_id=:owner AND project_id=:project AND expires_at>clock_timestamp()
        ORDER BY created_at DESC
    """), {"owner": tenant.user_id, "project": tenant.project_id})
    return {"seats": await _seats(db, tenant.user_id), "items": [dict(r) for r in result.mappings()]}


async def revoke(db, tenant, invitation_id):
    owner_only(tenant)
    deleted = await db.scalar(text("""
        DELETE FROM public.team_invitations
        WHERE id=:id AND owner_id=:owner AND project_id=:project RETURNING id
    """), {"id": invitation_id, "owner": tenant.user_id, "project": tenant.project_id})
    if not deleted:
        raise HTTPException(404, "Invitation unavailable")
    await db.commit()


async def inbox(db, user_id):
    await bind_actor(db, user_id)
    result = await db.execute(text("""
        SELECT i.id, i.project_name, i.role, i.expires_at FROM public.team_invitations i
        JOIN public.users u ON u.id=i.recipient_id
        WHERE u.id=:uid AND u.is_active AND lower(u.email)=lower(i.email)
          AND i.expires_at>clock_timestamp() ORDER BY i.created_at DESC
    """), {"uid": user_id})
    return [dict(row) for row in result.mappings()]


async def respond(db, user_id, invitation_id, decision):
    await bind_actor(db, user_id)
    # DELETE RETURNING claims once. Any failure, including a full plan, rolls
    # back the claim. The caller supplies neither a role nor a project ID.
    row = (await db.execute(text("""
        DELETE FROM public.team_invitations i USING public.users u
        WHERE i.id=:id AND i.recipient_id=:uid AND i.expires_at>clock_timestamp()
          AND u.id=i.recipient_id AND u.is_active AND lower(u.email)=lower(i.email)
        RETURNING i.project_id, i.owner_id, i.email, i.role
    """), {"id": invitation_id, "uid": user_id})).mappings().first()
    if not row:
        raise HTTPException(404, "Invitation unavailable")
    result = {"status": "declined"}
    if decision == "accept":
        # Replay only the stored grant in the owner's transaction-local scope.
        # Revalidate current ownership, active project, account and seat limit.
        await bind_actor(db, row["owner_id"])
        await db.execute(text("SELECT set_config('app.current_project_id', :pid, true)"),
                         {"pid": str(row["project_id"])})
        if not await db.scalar(text("SELECT 1 FROM public.users WHERE id=:id AND is_active"),
                               {"id": row["owner_id"]}):
            raise HTTPException(409, "Invitation unavailable")
        grant = TenantContext(project_id=row["project_id"], user_id=row["owner_id"], role="owner")
        result = await _admit(db, grant, user_id, row["email"], ProjectRole(row["role"]), invite=False)
    await db.commit()
    return result
