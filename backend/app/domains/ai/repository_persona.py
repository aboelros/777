"""
Persona Repository - Multi-tenant data access layer for Dynamic Persona Engine.
Enforces strict TenantContext scoping, draft updates, versioning, and rollback.
"""

from typing import List, Optional, Tuple, Dict, Any
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc
from fastapi import HTTPException, status
import structlog

from app.core.context import TenantContext
from app.domains.ai.models_persona import BusinessPersona, PersonaVersion

logger = structlog.get_logger(__name__)


class PersonaRepository:
    """Encapsulates all database operations for BusinessPersona and PersonaVersion."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_project(self, context: TenantContext) -> Optional[BusinessPersona]:
        """Retrieve the business persona strictly scoped to tenant project_id."""
        query = (
            select(BusinessPersona)
            .where(BusinessPersona.project_id == context.project_id)
        )
        result = await self.session.execute(query)
        return result.scalars().first()

    async def get_or_create_default(self, context: TenantContext) -> BusinessPersona:
        """Get existing persona or initialize an active default persona for tenant."""
        persona = await self.get_by_project(context)
        if persona:
            return persona

        # Create default persona with Egyptian Arabic dialect
        persona = BusinessPersona(
            project_id=context.project_id,
            name="Alex",
            role_title="مستشار مبيعات وخدمة عملاء",
            brand_name="متجرنا",
            brand_bio="نقدم أفضل المنتجات بأعلى جودة وأفضل الأسعار في السوق.",
            industry="ecommerce",
            primary_language="ar",
            preferred_dialect="egyptian_arabic",
            formality_level=3,
            personality_traits={
                "friendliness": 4,
                "enthusiasm": 4,
                "conciseness": 3,
                "humor": 2,
                "premium": 3
            },
            sales_objectives={
                "lead_qualification": True,
                "product_discovery": True,
                "conversion": True,
                "upselling": True,
                "cross_selling": True,
                "cart_recovery": True,
                "customer_support": True,
                "retention": True
            },
            objection_guidelines="الرد بهدوء واحترافية وتوضيح القيمة والمزايا وخدمة ما بعد البيع.",
            system_instructions="كن ودوداً ومتعاوناً، واستخدم اللهجة المصرية المهذبة مع العملاء.",
            draft_config={},
            is_active=True,
            version_lock=1
        )
        self.session.add(persona)
        await self.session.flush()

        # Create initial Version 1 snapshot
        v1 = PersonaVersion(
            persona_id=persona.id,
            project_id=context.project_id,
            version_number=1,
            snapshot=self._create_snapshot(persona),
            change_summary="الإصدار الأولي الافتراضي",
            created_by=context.user_id if hasattr(context, "user_id") else None
        )
        self.session.add(v1)
        await self.session.flush()

        persona.active_version_id = v1.id
        await self.session.flush()
        return persona

    async def update_draft(self, context: TenantContext, draft_data: Dict[str, Any]) -> BusinessPersona:
        """Update uncommitted draft state without altering active published persona."""
        persona = await self.get_or_create_default(context)
        current_draft = dict(persona.draft_config or {})
        current_draft.update(draft_data)
        persona.draft_config = current_draft
        await self.session.flush()
        return persona

    async def publish_version(
        self,
        context: TenantContext,
        change_summary: Optional[str] = None,
        expected_lock: Optional[int] = None
    ) -> Tuple[BusinessPersona, PersonaVersion]:
        """Publish the current draft as a new immutable PersonaVersion."""
        persona = await self.get_or_create_default(context)

        # Optimistic locking check
        if expected_lock is not None and persona.version_lock != expected_lock:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="تم تعديل الهوية من قبل مستخدم آخر. يرجى تحديث الصفحة والمحاولة ثانية."
            )

        draft = persona.draft_config or {}
        # Apply draft fields to primary columns
        for field, value in draft.items():
            if hasattr(persona, field) and value is not None:
                setattr(persona, field, value)

        # Determine next version number
        next_version = await self._get_next_version_number(persona.id)

        # Create immutable version record
        version_record = PersonaVersion(
            persona_id=persona.id,
            project_id=context.project_id,
            version_number=next_version,
            snapshot=self._create_snapshot(persona),
            change_summary=change_summary or f"نشر الإصدار {next_version}",
            created_by=context.user_id if hasattr(context, "user_id") else None
        )
        self.session.add(version_record)
        await self.session.flush()

        persona.active_version_id = version_record.id
        persona.draft_config = {}
        persona.version_lock += 1
        await self.session.flush()
        return persona, version_record

    async def list_versions(self, context: TenantContext, limit: int = 50) -> List[PersonaVersion]:
        """List historical immutable versions for tenant persona."""
        query = (
            select(PersonaVersion)
            .where(PersonaVersion.project_id == context.project_id)
            .order_by(desc(PersonaVersion.version_number))
            .limit(limit)
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def rollback_to_version(
        self,
        context: TenantContext,
        target_version_number: int
    ) -> Tuple[BusinessPersona, PersonaVersion]:
        """Restore active persona configuration to a historical version snapshot."""
        persona = await self.get_or_create_default(context)

        query = (
            select(PersonaVersion)
            .where(
                PersonaVersion.project_id == context.project_id,
                PersonaVersion.version_number == target_version_number
            )
        )
        result = await self.session.execute(query)
        target_version = result.scalars().first()
        if not target_version:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"الإصدار رقم {target_version_number} غير موجود لهذا المشروع."
            )

        snapshot = target_version.snapshot or {}
        # Re-apply snapshot fields
        for field in [
            "name", "role_title", "brand_name", "brand_bio", "industry",
            "primary_language", "preferred_dialect", "formality_level",
            "personality_traits", "sales_objectives", "objection_guidelines",
            "system_instructions"
        ]:
            if field in snapshot and hasattr(persona, field):
                setattr(persona, field, snapshot[field])

        persona.active_version_id = target_version.id
        persona.draft_config = {}
        persona.version_lock += 1
        await self.session.flush()
        return persona, target_version

    async def _get_next_version_number(self, persona_id: UUID) -> int:
        query = select(func.coalesce(func.max(PersonaVersion.version_number), 0)).where(
            PersonaVersion.persona_id == persona_id
        )
        result = await self.session.execute(query)
        current_max = result.scalar_one()
        return current_max + 1

    def _create_snapshot(self, persona: BusinessPersona) -> Dict[str, Any]:
        return {
            "name": persona.name,
            "role_title": persona.role_title,
            "brand_name": persona.brand_name,
            "brand_bio": persona.brand_bio,
            "industry": persona.industry,
            "primary_language": persona.primary_language,
            "preferred_dialect": persona.preferred_dialect,
            "formality_level": persona.formality_level,
            "personality_traits": persona.personality_traits,
            "sales_objectives": persona.sales_objectives,
            "objection_guidelines": persona.objection_guidelines,
            "system_instructions": persona.system_instructions,
        }
