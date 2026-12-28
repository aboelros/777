"""
Project management endpoints.
"""

from typing import List, Any, Literal
from uuid import UUID
from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, EmailStr, ConfigDict
from app.core.rate_limit import limiter
from app.domains.projects import team
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.core.context import TenantContext
from app.api.dependencies.tenant import get_tenant_context
from app.core.uow import UnitOfWork
from app.domains.projects.service import ProjectService
from app.domains.projects.models import ProjectRole
from app.domains.projects.schemas import ProjectCreate, ProjectUpdate, ProjectResponse, ProjectMemberResponse

router = APIRouter()
logger = structlog.get_logger(__name__)

async def get_project_service(db: AsyncSession = Depends(get_db)) -> ProjectService:
    return ProjectService(UnitOfWork(db))


from app.api.dependencies.subscription_check import check_project_limit

@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(check_project_limit)])
async def create_project(
    project_data: ProjectCreate,
    user_id: str = Depends(get_current_user_id),
    service: ProjectService = Depends(get_project_service)
) -> Any:
    return await service.create_project(user_id, project_data)


@router.get("", response_model=List[ProjectResponse])
async def list_projects(
    user_id: str = Depends(get_current_user_id),
    service: ProjectService = Depends(get_project_service)
) -> Any:
    return await service.get_user_projects(user_id)


class TeamGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    role: ProjectRole = ProjectRole.WORKER
    mode: Literal["invite", "add"] = "invite"


@router.get("/team/invitations")
async def team_inbox(user_id: str = Depends(get_current_user_id), db: AsyncSession = Depends(get_db)):
    return await team.inbox(db, UUID(user_id))


@router.post("/team/invitations/{invitation_id}/{decision}")
async def answer_invitation(
    invitation_id: UUID, decision: Literal["accept", "decline"],
    user_id: str = Depends(get_current_user_id), db: AsyncSession = Depends(get_db),
):
    return await team.respond(db, UUID(user_id), invitation_id, decision)


@router.get("/{project_id}/invitations")
async def sent_invitations(
    tenant: TenantContext = Depends(get_tenant_context), db: AsyncSession = Depends(get_db),
):
    return await team.sent(db, tenant)


@router.post("/{project_id}/invitations", status_code=201)
@limiter.limit("10/minute")
async def grant_project_access(
    request: Request, payload: TeamGrant,
    tenant: TenantContext = Depends(get_tenant_context), db: AsyncSession = Depends(get_db),
):
    return await team.add_by_email(db, tenant, str(payload.email), payload.role, invite=payload.mode == "invite")


@router.delete("/{project_id}/invitations/{invitation_id}", status_code=204)
async def revoke_invitation(
    invitation_id: UUID, tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db),
) -> None:
    await team.revoke(db, tenant, invitation_id)


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(
    tenant: TenantContext = Depends(get_tenant_context),
    service: ProjectService = Depends(get_project_service)
) -> Any:
    return await service.get_project(tenant)


@router.patch("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_data: ProjectUpdate,
    tenant: TenantContext = Depends(get_tenant_context),
    service: ProjectService = Depends(get_project_service)
) -> Any:
    return await service.update_project(tenant, project_data)


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    tenant: TenantContext = Depends(get_tenant_context),
    service: ProjectService = Depends(get_project_service)
) -> None:
    await service.delete_project(tenant)


@router.get("/{project_id}/members", response_model=List[ProjectMemberResponse])
async def list_project_members(
    tenant: TenantContext = Depends(get_tenant_context),
    service: ProjectService = Depends(get_project_service)
) -> Any:
    return await service.list_project_members(tenant)


@router.post("/{project_id}/members", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def add_project_member(
    request: Request,
    member_email: EmailStr,
    role: ProjectRole = ProjectRole.WORKER,
    tenant: TenantContext = Depends(get_tenant_context),
    service: ProjectService = Depends(get_project_service)
) -> Any:
    return await service.add_project_member(tenant, member_email, role)


@router.patch("/{project_id}/members/{target_user_id}")
async def update_project_member_role(
    target_user_id: UUID,
    role: ProjectRole,
    tenant: TenantContext = Depends(get_tenant_context),
    service: ProjectService = Depends(get_project_service)
) -> Any:
    return await service.update_project_member_role(tenant, target_user_id, role)


@router.delete("/{project_id}/members/{target_user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_project_member(
    target_user_id: UUID,
    tenant: TenantContext = Depends(get_tenant_context),
    service: ProjectService = Depends(get_project_service)
) -> None:
    await service.remove_project_member(tenant, target_user_id)


@router.get("/{project_id}/dashboard")
async def get_project_dashboard(
    tenant: TenantContext = Depends(get_tenant_context),
    service: ProjectService = Depends(get_project_service)
) -> Any:
    return await service.get_project_dashboard(tenant)
