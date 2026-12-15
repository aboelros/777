"""Admin API endpoints for the Centralized Integration Control Center."""

from typing import Any, Dict, List, Optional
from uuid import UUID
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user_id, require_role
from app.domains.projects.models import Project
from app.services.integration_control_admin_service import (
    bulk_set_account_policy,
    get_account_integration_matrix,
    list_audit_logs,
    list_global_overview,
    set_account_policy,
    set_global_policy,
)

router = APIRouter(dependencies=[Depends(require_role("admin"))])


class GlobalPolicyToggleRequest(BaseModel):
    is_enabled: bool
    reason: Optional[str] = Field(default=None, max_length=500)
    confirm: bool = False


class AccountPolicyToggleRequest(BaseModel):
    is_enabled: bool
    reason: Optional[str] = Field(default=None, max_length=500)


class BulkPolicyToggleRequest(BaseModel):
    provider: str
    is_enabled: bool
    project_ids: List[UUID]
    reason: Optional[str] = Field(default=None, max_length=500)
    confirm: bool = False


@router.get("/overview")
async def get_integration_control_overview(db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    """Return global integration availability, account counts, active connections, and recent audit logs."""
    providers = await list_global_overview(db)
    audit_logs = await list_audit_logs(db, limit=30)
    return {"providers": providers, "audit_logs": audit_logs}


@router.put("/global/{provider}")
async def update_global_integration_policy(
    provider: str,
    payload: GlobalPolicyToggleRequest,
    admin_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Enable or disable an integration globally (requires explicit confirmation)."""
    return await set_global_policy(
        db=db,
        provider=provider,
        enabled=payload.is_enabled,
        admin_actor=f"admin:{admin_user_id}",
        reason=payload.reason,
        confirm=payload.confirm,
    )


@router.get("/accounts")
async def search_accounts_for_integration_control(
    q: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Search merchant accounts (projects) for per-account integration control."""
    query = select(Project)
    if q:
        like = f"%{q.lower()}%"
        query = query.where((Project.name.ilike(like)) | (Project.project_code.ilike(like)))
    query = query.order_by(Project.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
    projects = (await db.execute(query)).scalars().all()
    return {
        "accounts": [
            {
                "project_id": str(p.id),
                "name": p.name,
                "project_code": p.project_code,
                "is_active": bool(p.is_active),
            }
            for p in projects
        ]
    }


@router.get("/accounts/{project_id}")
async def get_account_integrations(
    project_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Return full per-account integration matrix separating permission vs connection state."""
    return await get_account_integration_matrix(db, project_id)


@router.put("/accounts/{project_id}/{provider}")
async def update_account_integration_policy(
    project_id: UUID,
    provider: str,
    payload: AccountPolicyToggleRequest,
    admin_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Enable or disable an integration for a single merchant account."""
    return await set_account_policy(
        db=db,
        project_id=project_id,
        provider=provider,
        enabled=payload.is_enabled,
        admin_actor=f"admin:{admin_user_id}",
        reason=payload.reason,
    )


@router.post("/bulk")
async def bulk_update_account_integration_policy(
    payload: BulkPolicyToggleRequest,
    admin_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Bulk enable or disable an integration for selected accounts (requires confirmation)."""
    return await bulk_set_account_policy(
        db=db,
        project_ids=payload.project_ids,
        provider=payload.provider,
        enabled=payload.is_enabled,
        admin_actor=f"admin:{admin_user_id}",
        reason=payload.reason,
        confirm=payload.confirm,
    )


@router.get("/audit-logs")
async def get_integration_policy_audit_logs(
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Fetch integration policy audit history (no credentials or secrets)."""
    return {"audit_logs": await list_audit_logs(db, limit=limit)}
