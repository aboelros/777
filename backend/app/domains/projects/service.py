from typing import List, Optional
from uuid import UUID
from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError

from app.core.uow import UnitOfWork
from app.core.context import TenantContext
from app.api.dependencies.tenant import set_user_session_context
from app.domains.projects.models import Project, ProjectRole
from app.domains.projects import team
from app.domains.projects.repository import ProjectRepository, ProjectMemberRepository
from app.domains.projects.schemas import ProjectCreate, ProjectUpdate

class ProjectService:
    def __init__(self, uow: UnitOfWork):
        self.uow = uow

    async def create_project(self, user_id: str, project_data: ProjectCreate) -> dict:
        async with self.uow as uow:
            user_uuid = UUID(user_id)
            await set_user_session_context(uow.session, user_uuid)
            project_repo = ProjectRepository(uow.session)
            
            new_project = Project(
                project_code=project_data.project_code,
                name=project_data.name,
                description=project_data.description,
                timezone=getattr(project_data, "timezone", "UTC"),
                settings=getattr(project_data, "settings", {}),
                owner_id=user_uuid
            )
            project_repo.add(new_project)
            try:
                await uow.commit()
            except IntegrityError as exc:
                cause = exc.orig.__cause__
                if getattr(cause, "constraint_name", None) == "uq_projects_project_code":
                    raise HTTPException(status_code=409, detail="Project code unavailable") from exc
                raise
            await set_user_session_context(uow.session, user_uuid)
            await uow.session.refresh(new_project)
            
            result = new_project.__dict__.copy()
            result["role"] = ProjectRole.OWNER
            result["owner_name"] = "Owner"
            return result

    async def get_user_projects(self, user_id: str) -> List[dict]:
        async with self.uow as uow:
            user_uuid = UUID(user_id)
            await set_user_session_context(uow.session, user_uuid)
            project_repo = ProjectRepository(uow.session)
            member_repo = ProjectMemberRepository(uow.session)
            
            owned_projects = await project_repo.get_owned_projects(user_uuid)
            member_projects = await member_repo.get_member_projects(user_uuid)
            
            results = []
            for proj, owner_name in owned_projects:
                proj_dict = proj.__dict__.copy()
                proj_dict["role"] = ProjectRole.OWNER
                proj_dict["owner_name"] = owner_name
                results.append(proj_dict)
                
            for mem, proj, owner_name in member_projects:
                proj_dict = proj.__dict__.copy()
                proj_dict["role"] = mem.role
                proj_dict["owner_name"] = owner_name
                results.append(proj_dict)
                
            return results

    async def get_project(self, tenant: TenantContext) -> dict:
        async with self.uow as uow:
            project_repo = ProjectRepository(uow.session)
            project = await project_repo.get(tenant.project_id)
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")
                
            result = project.__dict__.copy()
            result["role"] = tenant.role
            result["owner_name"] = "Owner" 
            return result

    async def update_project(self, tenant: TenantContext, project_data: ProjectUpdate) -> dict:
        if tenant.role not in [ProjectRole.OWNER.value, "admin"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to update this project"
            )
            
        async with self.uow as uow:
            project_repo = ProjectRepository(uow.session)
            project = await project_repo.get(tenant.project_id)
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")
                
            update_data = project_data.dict(exclude_unset=True)
            for key, value in update_data.items():
                setattr(project, key, value)
                
            await uow.commit()
            
            result = project.__dict__.copy()
            result["role"] = tenant.role
            result["owner_name"] = "Owner"
            return result

    async def delete_project(self, tenant: TenantContext) -> None:
        if tenant.role != ProjectRole.OWNER.value:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owner can delete a project"
            )
            
        async with self.uow as uow:
            project_repo = ProjectRepository(uow.session)
            project = await project_repo.get(tenant.project_id)
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")
                
            await project_repo.delete(id=project.id)
            await uow.commit()

    async def list_project_members(self, tenant: TenantContext) -> List[dict]:
        return await team.directory(self.uow.session, tenant)

    async def add_project_member(self, tenant: TenantContext, member_email: str, role: ProjectRole) -> dict:
        return await team.add_by_email(self.uow.session, tenant, member_email, role)

    async def update_project_member_role(self, tenant: TenantContext, target_user_id: UUID, role: ProjectRole) -> dict:
        team.owner_only(tenant)
        if target_user_id == tenant.user_id:
            raise HTTPException(400, "Cannot modify the project owner")
        if role == ProjectRole.OWNER:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot assign owner role"
            )
            
        async with self.uow as uow:
            member_repo = ProjectMemberRepository(uow.session)
            pm = await member_repo.get_membership(tenant.project_id, target_user_id)
            if not pm:
                raise HTTPException(status_code=404, detail="Member not found")
            pm.role = role
            await uow.commit()
            return {"status": "success", "message": f"Updated role to {role.value}"}

    async def remove_project_member(self, tenant: TenantContext, target_user_id: UUID) -> None:
        team.owner_only(tenant)
        if target_user_id == tenant.user_id:
            raise HTTPException(400, "Cannot modify the project owner")
        async with self.uow as uow:
            member_repo = ProjectMemberRepository(uow.session)
            pm = await member_repo.get_membership(tenant.project_id, target_user_id)
            if not pm:
                raise HTTPException(status_code=404, detail="Member not found")
            await member_repo.delete_membership(tenant.project_id, target_user_id)
            await uow.commit()

    async def get_project_dashboard(self, tenant: TenantContext) -> dict:
        # We skip full re-implementation for now and just return a structure
        # The actual implementation requires cross-domain repos
        return {
            "orders": {"total": 0, "this_month": 0, "pending": 0, "revenue": {"total": 0.0, "this_month": 0.0, "currency": "USD"}},
            "messages": {"total": 0, "this_month": 0, "unread": 0},
            "customers": {"total": 0},
            "integrations": {"total": 0, "connected": 0, "by_provider": {}},
            "usage": {"status": "ok"}
        }
