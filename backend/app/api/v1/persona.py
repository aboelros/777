"""
Persona Studio API endpoints.
Provides tenant-isolated access to Dynamic Persona configuration, versioning, rollback, and simulation.
"""

from typing import List, Optional
from uuid import UUID
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.api.dependencies.tenant import resolve_tenant_context
from app.core.uow import UnitOfWork
from app.domains.ai.service_persona import PersonaService
from app.domains.ai.schemas_persona import (
    PersonaResponse, PersonaDraftUpdate, PersonaPublishRequest,
    PersonaRollbackRequest, PersonaPreviewRequest, PersonaPreviewResponse,
    PersonaVersionResponse
)

router = APIRouter()
logger = structlog.get_logger(__name__)


def get_persona_service(db: AsyncSession = Depends(get_db)) -> PersonaService:
    return PersonaService(UnitOfWork(db))


@router.get("", response_model=PersonaResponse)
async def get_persona(
    project_id: UUID = Query(..., description="Project ID to retrieve persona for"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> PersonaResponse:
    """Retrieve the active persona and draft state strictly scoped to the tenant project."""
    context = await resolve_tenant_context(project_id, UUID(user_id), db)
    service = PersonaService(UnitOfWork(db))
    return await service.get_persona(context)


@router.put("/draft", response_model=PersonaResponse)
async def save_persona_draft(
    draft_update: PersonaDraftUpdate,
    project_id: UUID = Query(..., description="Project ID"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> PersonaResponse:
    """Save working draft configuration without altering the published active persona."""
    context = await resolve_tenant_context(project_id, UUID(user_id), db)
    service = PersonaService(UnitOfWork(db))
    return await service.save_draft(context, draft_update)


@router.post("/publish", response_model=PersonaResponse)
async def publish_persona_version(
    req: PersonaPublishRequest,
    project_id: UUID = Query(..., description="Project ID"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> PersonaResponse:
    """Publish current working draft as a new immutable version snapshot."""
    context = await resolve_tenant_context(project_id, UUID(user_id), db)
    service = PersonaService(UnitOfWork(db))
    return await service.publish_version(context, req)


@router.get("/versions", response_model=List[PersonaVersionResponse])
async def list_persona_versions(
    project_id: UUID = Query(..., description="Project ID"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> List[PersonaVersionResponse]:
    """List historical immutable versions for the project persona."""
    context = await resolve_tenant_context(project_id, UUID(user_id), db)
    service = PersonaService(UnitOfWork(db))
    return await service.list_versions(context)


@router.post("/rollback", response_model=PersonaResponse)
async def rollback_persona(
    req: PersonaRollbackRequest,
    project_id: UUID = Query(..., description="Project ID"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> PersonaResponse:
    """Roll back active persona configuration to a historical version snapshot."""
    context = await resolve_tenant_context(project_id, UUID(user_id), db)
    service = PersonaService(UnitOfWork(db))
    return await service.rollback_version(context, req)


@router.post("/preview", response_model=PersonaPreviewResponse)
async def preview_persona_simulation(
    req: PersonaPreviewRequest,
    project_id: UUID = Query(..., description="Project ID"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> PersonaPreviewResponse:
    """Simulate conversational response using the requested dialect and personality parameters."""
    context = await resolve_tenant_context(project_id, UUID(user_id), db)
    service = PersonaService(UnitOfWork(db))
    return await service.preview_simulation(context, req)
