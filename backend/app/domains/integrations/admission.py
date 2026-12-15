"""Slot admission runs inside the caller's transaction, before provider I/O."""
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import MultipleResultsFound, SQLAlchemyError

from app.domains.integrations.models import Integration
from app.services.beta_quota import eligible
from app.services.integration_policy_service import resolve_effective_policy


def slot_limits(slots, used, active):
    slots = max(0, slots or 0)
    return dict(allowed=active and used < slots, limit=slots, current=used,
                remaining=max(0, slots - used) if active else 0,
                percentage_used=round(100 * used / slots, 1) if slots else 0)


def unavailable():
    return HTTPException(503, detail="integration_admission_unavailable")


async def bind_after_commit(db, context):
    """Restore only the already authorized actor and tenant after a commit."""
    await db.execute(text("""
        SELECT set_config('app.current_project_id', :project, true),
               set_config('app.current_user_id', :actor, true)
    """), {"project": str(context.project_id), "actor": str(context.user_id)})


async def capacity(db, project, *, admit=False):
    try:
        row = (await db.execute(text("""
            SELECT * FROM public.project_slot_snapshot(:admit)
            WHERE current_setting('app.current_project_id',true)=:project
        """), {"admit": admit, "project": str(project)})).mappings().one_or_none()
    except SQLAlchemyError as exc:
        raise unavailable() from exc
    if row is None:
        return dict(can_connect=False, reason="subscription_required", remaining=0, used=0, limit=0)
    if not row["beta"]:
        return None  # Existing non-beta subscriptions retain their plan behavior.
    active = eligible(row, row["observed"])
    result = slot_limits(row["slots"], row["used"], active)
    reason = None if result["allowed"] else ("integration_limit_reached" if active else "trial_expired")
    return dict(can_connect=result["allowed"], reason=reason, used=row["used"],
                limit=result["limit"], remaining=result["remaining"])


async def admit_connection(db, context, provider):
    project = context.project_id
    try:
        if not context.user_id or not await db.scalar(text("""
            SELECT current_setting('app.current_user_id',true)=:actor
               AND current_setting('app.current_project_id',true)=:project
        """), {"actor": str(context.user_id), "project": str(project)}):
            raise HTTPException(403, detail="integration_disabled")
        # Project/policy shared locks precede the exclusive owner subscription lock.
        policy = await resolve_effective_policy(db, project, provider, admission=True)
        if policy["blocked_by"] == "policy_store_error":
            raise unavailable()
        if not policy["effective_enabled"]:
            raise HTTPException(403, detail="integration_disabled")
        info = await capacity(db, project, admit=True)
        if info and info["reason"] in ("subscription_required", "trial_expired"):
            raise HTTPException(403, detail=info["reason"])
        existing = (await db.execute(select(Integration).where(
            Integration.project_id == project, Integration.provider == provider
        ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if existing is None and info and not info["can_connect"]:
            raise HTTPException(409, detail=info["reason"])
        return existing
    except MultipleResultsFound as exc:
        raise HTTPException(409, detail="integration_record_conflict") from exc
    except SQLAlchemyError as exc:
        raise unavailable() from exc
