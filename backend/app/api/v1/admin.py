"""
Administrative API endpoints for platform management, user administration,
fleet oversight, billing overrides, AI telemetry, and system diagnostics.
"""

from datetime import datetime, timezone
import os
from typing import Any, Dict, List, Optional
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db, get_auth_db
from app.core.security import get_current_user_id, get_password_hash, require_role
from app.domains.auth.models import User, UserRole
from app.services.admin_service import AdminService
from app.services import plan_changes
from app.services.admin_telemetry_service import AdminTelemetryService
from app.services.admin_user_verification import resolve_users_email_verification
from app.api.v1.admin_schemas import (
    AdminUserCreate, AdminUserUpdate, ResetPasswordRequest,
    UserListItem, SubscriptionOverrideRequest, PlatformSettingsUpdate,
    ProjectStatusUpdate, EmergencyStopUpdateRequest
)

from app.api.v1.admin_beta_quota import router as beta_quota_router

router = APIRouter(dependencies=[Depends(require_role("admin"))])
router.include_router(beta_quota_router)


@router.get("/dashboard")
async def get_dashboard_metrics(days: int = Query(30, ge=1, le=90), db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    """Retrieve high-level platform KPI metrics."""
    return await AdminService.get_dashboard_metrics(db, days)


@router.get("/health")
async def get_system_health(db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    """Retrieve real-time health diagnostics across database, cache, and AI engine."""
    return await AdminService.get_system_health(db)


@router.get("/users", response_model=List[UserListItem])
async def list_users(
    q: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_auth_db),
) -> Any:
    """List and search platform users with authoritative email verification state."""
    query = select(User)
    if q:
        like = f"%{q.lower()}%"
        query = query.where((User.email.ilike(like)) | (User.name.ilike(like)))
    query = query.order_by(User.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    users = result.scalars().all()
    verif_map = await resolve_users_email_verification(db, users)
    return [
        UserListItem(
            id=u.id,
            email=u.email,
            name=u.name,
            role=u.role,
            is_active=u.is_active,
            email_verified=verif_map.get(u.id, ("unknown", None))[1],
            verification_status=verif_map.get(u.id, ("unknown", None))[0],
            created_at=u.created_at,
        )
        for u in users
    ]


@router.post("/users", response_model=UserListItem, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: AdminUserCreate,
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_auth_db),
) -> Any:
    """Create a new platform user."""
    existing = await db.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email already exists")
    user = User(
        email=payload.email,
        password_hash=get_password_hash(payload.password),
        name=payload.name,
        role=payload.role,
        is_active=payload.is_active,
    )
    db.add(user)
    await db.flush()
    await AdminTelemetryService.record_audit_action_db(
        db, actor_id, "CREATE_USER", target=str(user.id), details=f"Created user {user.email} role={user.role.value}", commit=False
    )
    await db.commit()
    await db.refresh(user)
    return user


async def _ensure_not_last_active_admin(db: AsyncSession, target_user: User) -> None:
    """Prevent removing or deactivating the last active administrator (with deterministic row lock)."""
    if target_user.role != UserRole.ADMIN or not target_user.is_active:
        return
    locked_admins = await db.execute(
        select(User.id)
        .where(
            User.role == UserRole.ADMIN,
            User.is_active == True,
        )
        .order_by(User.id.asc())
        .with_for_update()
    )
    other_ids = [uid for uid in locked_admins.scalars().all() if uid != target_user.id]
    if len(other_ids) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot demote or deactivate the last active administrator",
        )


@router.patch("/users/{user_id}", response_model=UserListItem)
async def update_user(
    user_id: UUID,
    payload: AdminUserUpdate,
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_auth_db),
) -> Any:
    """Update user account status or permissions."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    is_self = str(user_id) == str(actor_id)
    if is_self and payload.role is not None and payload.role != UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Administrators cannot demote themselves")
    if is_self and payload.is_active is False:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Administrators cannot deactivate themselves")

    if (payload.role is not None and payload.role != UserRole.ADMIN) or payload.is_active is False:
        await _ensure_not_last_active_admin(db, user)

    if payload.name is not None:
        user.name = payload.name
    if payload.role is not None:
        user.role = payload.role
    if payload.is_active is not None:
        user.is_active = payload.is_active
    await AdminTelemetryService.record_audit_action_db(
        db,
        actor_id,
        "UPDATE_USER",
        target=str(user_id),
        details=f"Updated user {user.email} role={user.role.value} active={user.is_active}",
        commit=False,
    )
    await db.commit()
    await db.refresh(user)
    return user


@router.post("/users/{user_id}/reset-password", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(
    user_id: UUID,
    payload: ResetPasswordRequest,
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_auth_db),
) -> None:
    """Reset a user's password."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.password_hash = get_password_hash(payload.new_password)
    await AdminTelemetryService.record_audit_action_db(
        db, actor_id, "RESET_PASSWORD", target=str(user_id), details=f"Reset password for {user.email}", commit=False
    )
    await db.commit()


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: UUID,
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_auth_db),
) -> None:
    """Deactivate or remove a user account."""
    if str(user_id) == str(actor_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Administrators cannot deactivate themselves")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    await _ensure_not_last_active_admin(db, user)
    user.is_active = False
    await AdminTelemetryService.record_audit_action_db(
        db, actor_id, "DEACTIVATE_USER", target=str(user_id), details=f"Deactivated user {user.email}", commit=False
    )
    await db.commit()


@router.get("/projects")
async def list_projects(
    q: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """List tenant store fleet projects."""
    return await AdminService.list_projects(db, q=q, page=page, page_size=page_size)


@router.patch("/projects/{project_id}")
async def update_project(
    project_id: UUID,
    payload: ProjectStatusUpdate,
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Toggle project fleet tenant status."""
    success = await AdminService.update_project_status(db, project_id, payload.is_active)
    if not success:
        raise HTTPException(status_code=404, detail="Project not found")
    await AdminTelemetryService.record_audit_action_db(
        db,
        actor_id,
        "UPDATE_PROJECT_STATUS",
        target=str(project_id),
        details=f"project={project_id} is_active={payload.is_active}",
    )
    return {"success": True, "project_id": str(project_id), "is_active": payload.is_active}


@router.get("/billing/change-requests")
async def list_plan_requests(
    actor_id: str = Depends(get_current_user_id), db: AsyncSession = Depends(get_db),
):
    return await plan_changes.pending(db, UUID(actor_id))


@router.post("/billing/change-requests/{request_id}/review")
async def review_plan_request(
    request_id: UUID, payload: plan_changes.Review,
    actor_id: str = Depends(get_current_user_id), db: AsyncSession = Depends(get_db),
):
    return await plan_changes.review(db, UUID(actor_id), request_id, payload)


@router.get("/billing/subscriptions")
async def list_subscriptions(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """List subscriptions visible to the active platform administrator."""
    return await AdminService.list_subscriptions(db, actor_id=UUID(actor_id), page=page, page_size=page_size)


@router.patch("/billing/subscriptions/{user_id}")
async def override_subscription(
    user_id: UUID,
    payload: SubscriptionOverrideRequest,
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Override a user's subscription tier and resource limits."""
    result = await AdminService.override_subscription(
        db, user_id, payload.tier, payload.limits, billing_cycle=payload.billing_cycle
    )
    if not result:
        raise HTTPException(status_code=404, detail="Subscription record not found")
    await AdminTelemetryService.record_audit_action_db(
        db,
        actor_id,
        "OVERRIDE_SUBSCRIPTION",
        target=str(user_id),
        details=(
            f"target={user_id} prev_tier={result.get('previous_tier')} new_tier={result.get('tier')} "
            f"billing_cycle={result.get('billing_cycle')} reason={payload.reason or 'unspecified'} "
            f"ts={datetime.now(timezone.utc).isoformat()}"
        ),
    )
    return result


@router.get("/ai/telemetry")
async def get_ai_telemetry(db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    """Retrieve AI model usage and performance metrics."""
    return await AdminTelemetryService.get_ai_telemetry(db)


@router.get("/webhooks/logs")
async def list_webhook_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status_filter: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """List recent webhook event deliveries."""
    return await AdminTelemetryService.list_webhook_logs(db, page, page_size, status_filter)


@router.post("/webhooks/logs/{delivery_id}/retry")
async def retry_webhook(
    delivery_id: UUID,
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Retry a failed webhook delivery attempt."""
    success = await AdminTelemetryService.retry_webhook_delivery(db, delivery_id)
    if not success:
        raise HTTPException(status_code=404, detail="Webhook delivery not found")
    await AdminTelemetryService.record_audit_action_db(
        db,
        actor_id,
        "RETRY_WEBHOOK_DELIVERY",
        target=str(delivery_id),
        details=f"delivery_id={delivery_id} status=pending",
    )
    return {"success": True, "delivery_id": str(delivery_id), "status": "pending"}


@router.get("/system/audit-logs")
async def get_audit_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    before_ts: Optional[datetime] = Query(None),
    before_id: Optional[UUID] = Query(None),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Fetch persistent administrative action audit logs."""
    return await AdminTelemetryService.get_audit_logs_db(
        db, page=page, page_size=page_size, before_ts=before_ts, before_id=before_id
    )


@router.get("/settings")
async def get_settings() -> Dict[str, Any]:
    """Fetch global platform settings and read-only emergency-stop state."""
    return await AdminTelemetryService.get_settings_with_emergency_stop()


@router.patch("/settings")
async def update_settings(
    payload: PlatformSettingsUpdate,
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Update non-emergency global platform settings."""
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    try:
        return await AdminTelemetryService.update_settings(updates, admin_email=actor_id, db=db)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Failed to persist global platform settings",
        ) from exc


@router.put("/emergency-stop")
async def update_emergency_stop(
    payload: EmergencyStopUpdateRequest,
    actor_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Dedicated restricted control for global emergency stop (requires explicit phrase + reason)."""
    from app.services.emergency_stop import is_emergency_stop_active, set_emergency_stop

    env_locked = os.getenv("GLOBAL_EMERGENCY_STOP", "").strip().lower() in ("1", "true", "yes")
    previous_state = await is_emergency_stop_active()
    if env_locked and not payload.halted:
        await AdminTelemetryService.record_audit_action_db(
            db=db,
            actor_id=actor_id,
            action="UPDATE_EMERGENCY_STOP",
            target="automio:global:emergency_stop",
            outcome="failure",
            details=f"Blocked: GLOBAL_EMERGENCY_STOP env override active; reason={payload.reason}",
            safe_metadata={"previous_state": previous_state, "requested_state": payload.halted, "env_locked": True},
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Environment-level GLOBAL_EMERGENCY_STOP=1 override is active; Redis change cannot disable emergency stop",
        )

    try:
        await set_emergency_stop(payload.halted)
    except Exception as exc:
        await AdminTelemetryService.record_audit_action_db(
            db=db,
            actor_id=actor_id,
            action="UPDATE_EMERGENCY_STOP",
            target="automio:global:emergency_stop",
            outcome="failure",
            details=f"Redis persistence failed; reason={payload.reason}",
            safe_metadata={"previous_state": previous_state, "requested_state": payload.halted},
        )
        raise HTTPException(status_code=503, detail="Failed to persist global emergency stop") from exc

    new_state = await is_emergency_stop_active()
    await AdminTelemetryService.record_audit_action_db(
        db=db,
        actor_id=actor_id,
        action="UPDATE_EMERGENCY_STOP",
        target="automio:global:emergency_stop",
        outcome="success",
        details=f"prev={previous_state} new={new_state} reason={payload.reason}",
        safe_metadata={"previous_state": previous_state, "new_state": new_state, "reason": payload.reason},
    )
    return {
        "emergency_stop_active": new_state,
        "previous_state": previous_state,
        "emergency_stop_env_locked": env_locked,
    }


@router.get("/usage/summary")
async def usage_summary(days: int = Query(7, ge=1, le=90), db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    """Legacy usage summary endpoint."""
    return await AdminService.get_dashboard_metrics(db, days)
