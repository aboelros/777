"""
Persona Service - Business logic layer for Dynamic Persona Engine.
Handles lifecycle, validation, versioning, rollback, and simulation preview.
"""

from typing import List, Optional, Dict, Any, Tuple
from uuid import UUID
import time
import structlog

from app.core.uow import UnitOfWork
from app.core.context import TenantContext
from app.domains.ai.repository_persona import PersonaRepository
from app.domains.ai.schemas_persona import (
    PersonaDraftUpdate, PersonaPublishRequest, PersonaRollbackRequest,
    PersonaPreviewRequest, PersonaPreviewResponse, PersonaResponse,
    PersonaVersionResponse, SupportedDialect
)
from app.domains.ai.models_persona import BusinessPersona, PersonaVersion
from app.services.service_factory import get_gemini_without_tracking

logger = structlog.get_logger(__name__)

DIALECT_INSTRUCTIONS: Dict[str, str] = {
    SupportedDialect.EGYPTIAN_ARABIC.value: (
        "تحدث باللهجة المصرية العامية الراقية والمهذبة والمعاصرة "
        "(استخدم عبارات طبيعية مثل: أهلاً بيك، تمام، تحت أمرك، شرفتنا، عينيا ليك، الشحن متاح). "
        "ممنوع استخدام فصحى معقدة إلا للوثائق الرسمية."
    ),
    SupportedDialect.GULF_ARABIC.value: (
        "تحدث باللهجة الخليجية الودية والراقية "
        "(استخدم عبارات مثل: يا هلا والله، حياك الله، أبشر، سم، طال عمرك)."
    ),
    SupportedDialect.LEVANTINE_ARABIC.value: (
        "تحدث باللهجة الشامية اللبنانية/السورية اللطيفة والمعاصرة "
        "(استخدم عبارات مثل: أهلاً وسهلاً، تكرم عينك، على راسي، تفضل)."
    ),
    SupportedDialect.MODERN_STANDARD_ARABIC.value: (
        "تحدث باللغة العربية الفصحى المبسطة والواضحة والخالية من التقعير والتكلف."
    ),
    SupportedDialect.ENGLISH_US.value: (
        "Respond in natural, professional American English. Be direct, helpful, and courteous."
    ),
    SupportedDialect.ENGLISH_UK.value: (
        "Respond in polished, polite British English. Maintain refined courtesy and clarity."
    ),
}


class PersonaService:
    """Manages AI Persona configurations, drafts, version rollbacks, and previews."""

    def __init__(self, uow: UnitOfWork):
        self.uow = uow

    async def get_persona(self, context: TenantContext) -> PersonaResponse:
        """Fetch or initialize the tenant's business persona."""
        async with self.uow as uow:
            repo = PersonaRepository(uow.session)
            persona = await repo.get_or_create_default(context)
            active_version_num = await self._resolve_version_number(repo, persona)
            await uow.commit()
            return self._build_persona_response(persona, active_version_num)

    async def save_draft(self, context: TenantContext, update_data: PersonaDraftUpdate) -> PersonaResponse:
        """Save uncommitted draft configuration."""
        async with self.uow as uow:
            repo = PersonaRepository(uow.session)
            payload = update_data.model_dump(exclude_unset=True)
            if "preferred_dialect" in payload and payload["preferred_dialect"]:
                payload["preferred_dialect"] = payload["preferred_dialect"].value
            if "personality_traits" in payload and payload["personality_traits"]:
                payload["personality_traits"] = payload["personality_traits"].model_dump()
            if "sales_objectives" in payload and payload["sales_objectives"]:
                payload["sales_objectives"] = payload["sales_objectives"].model_dump()

            persona = await repo.update_draft(context, payload)
            active_version_num = await self._resolve_version_number(repo, persona)
            await uow.commit()
            logger.info("Persona draft updated", project_id=str(context.project_id))
            return self._build_persona_response(persona, active_version_num)

    async def publish_version(self, context: TenantContext, req: PersonaPublishRequest) -> PersonaResponse:
        """Publish draft into a permanent immutable version snapshot."""
        async with self.uow as uow:
            repo = PersonaRepository(uow.session)
            persona, version_record = await repo.publish_version(
                context,
                change_summary=req.change_summary,
                expected_lock=req.expected_version_lock
            )
            await uow.commit()
            logger.info(
                "Persona version published",
                project_id=str(context.project_id),
                version_number=version_record.version_number
            )
            return self._build_persona_response(persona, version_record.version_number)

    async def list_versions(self, context: TenantContext) -> List[PersonaVersionResponse]:
        """List historical persona version snapshots."""
        async with self.uow as uow:
            repo = PersonaRepository(uow.session)
            versions = await repo.list_versions(context)
            return [
                PersonaVersionResponse(
                    id=v.id,
                    version_number=v.version_number,
                    snapshot=v.snapshot,
                    change_summary=v.change_summary,
                    created_by=v.created_by,
                    created_at=v.created_at
                )
                for v in versions
            ]

    async def rollback_version(self, context: TenantContext, req: PersonaRollbackRequest) -> PersonaResponse:
        """Roll back active persona to a historical version."""
        async with self.uow as uow:
            repo = PersonaRepository(uow.session)
            persona, restored_version = await repo.rollback_to_version(context, req.target_version_number)
            await uow.commit()
            logger.info(
                "Persona rolled back",
                project_id=str(context.project_id),
                restored_version=restored_version.version_number
            )
            return self._build_persona_response(persona, restored_version.version_number)

    async def preview_simulation(
        self,
        context: TenantContext,
        req: PersonaPreviewRequest
    ) -> PersonaPreviewResponse:
        """Simulate real conversational response using configured dialect and traits."""
        start_time = time.time()
        dialect_key = (req.dialect.value if req.dialect else SupportedDialect.EGYPTIAN_ARABIC.value)
        dialect_prompt = DIALECT_INSTRUCTIONS.get(dialect_key, DIALECT_INSTRUCTIONS[SupportedDialect.EGYPTIAN_ARABIC.value])

        traits = req.personality_traits.model_dump() if req.personality_traits else {
            "friendliness": 4, "enthusiasm": 4, "conciseness": 3, "humor": 2, "premium": 3
        }
        formality = req.formality_level if req.formality_level is not None else 3
        objectives = req.sales_objectives.model_dump() if req.sales_objectives else {"conversion": True}

        prompt_system = (
            f"You are simulating the persona of an intelligent sales representative.\n"
            f"Language & Dialect Rules: {dialect_prompt}\n"
            f"Formality Level (1-5): {formality}\n"
            f"Personality Traits: {traits}\n"
            f"Active Sales Objectives: {[k for k, v in objectives.items() if v]}\n"
            f"Customer says: \"{req.message}\"\n\n"
            f"Respond directly as the representative. Do not output metadata or system explanation."
        )

        gemini_client = get_gemini_without_tracking()
        reply_text = ""
        try:
            res = await gemini_client.generate_response(prompt=prompt_system, user_id=None)
            reply_text = res.get("text", "")
        except Exception as e:
            logger.warning("Gemini preview simulation failed, using structured fallback", error=str(e))

        if not reply_text:
            if "egyptian" in dialect_key:
                reply_text = f"أهلاً بيك يا فندم! بخصوص سؤالك عن '{req.message}'، أنا تحت أمرك وكل المنتجات متاحة بأعلى جودة."
            else:
                reply_text = f"Welcome! Regarding your message '{req.message}', our team is pleased to assist you."

        elapsed_ms = round((time.time() - start_time) * 1000, 2)
        return PersonaPreviewResponse(
            reply=reply_text,
            dialect_used=dialect_key,
            traits_applied=traits,
            objectives_enabled=[k for k, v in objectives.items() if v],
            latency_ms=elapsed_ms
        )

    async def _resolve_version_number(self, repo: PersonaRepository, persona: BusinessPersona) -> Optional[int]:
        if not persona.active_version_id:
            return 1
        query = repo.session.query if hasattr(repo.session, "query") else None
        versions = await repo.list_versions(TenantContext(project_id=persona.project_id), limit=100)
        for v in versions:
            if v.id == persona.active_version_id:
                return v.version_number
        return None

    def _build_persona_response(self, persona: BusinessPersona, version_number: Optional[int]) -> PersonaResponse:
        return PersonaResponse(
            id=persona.id,
            project_id=persona.project_id,
            name=persona.name,
            role_title=persona.role_title,
            brand_name=persona.brand_name,
            brand_bio=persona.brand_bio,
            industry=persona.industry,
            primary_language=persona.primary_language,
            preferred_dialect=persona.preferred_dialect,
            formality_level=persona.formality_level,
            personality_traits=persona.personality_traits,
            sales_objectives=persona.sales_objectives,
            objection_guidelines=persona.objection_guidelines,
            system_instructions=persona.system_instructions,
            draft_config=persona.draft_config or {},
            active_version_id=persona.active_version_id,
            active_version_number=version_number,
            version_lock=persona.version_lock,
            is_active=persona.is_active,
            created_at=persona.created_at,
            updated_at=persona.updated_at
        )

    async def get_active_persona(self, context: TenantContext) -> Optional[PersonaResponse]:
        """Fetch active published persona if configured."""
        # The live reader must not create a default persona or commit a caller's transaction.
        persona = await PersonaRepository(self.uow.session).get_by_project(context)
        if not persona or not persona.is_active or not persona.active_version_id:
            return None
        return self._build_persona_response(persona, version_number=None)

    @classmethod
    def compile_persona_prompt(cls, persona: Any) -> str:
        """Compile published business persona into authoritative system prompt instructions."""
        name = getattr(persona, "name", "Alex") or "Alex"
        role = getattr(persona, "role_title", "Sales Consultant") or "Sales Consultant"
        dialect = getattr(persona, "preferred_dialect", "egyptian_arabic") or "egyptian_arabic"
        formality = getattr(persona, "formality_level", 3) or 3
        traits = getattr(persona, "personality_traits", {}) or {}
        objectives = getattr(persona, "sales_objectives", {}) or {}
        dialect_text = DIALECT_INSTRUCTIONS.get(str(dialect), DIALECT_INSTRUCTIONS[SupportedDialect.EGYPTIAN_ARABIC.value])
        active_objs = [k for k, v in objectives.items() if v]

        return (
            f"You are {name}, the store’s automated {role}.\n"
            f"Brand: {getattr(persona, 'brand_name', '') or ''}\n"
            f"Store guidance: {getattr(persona, 'system_instructions', '') or ''}\n"
            f"Preferred style when it matches the customer's language: {dialect_text}\n"
            f"Formality Level (1-5): {formality}\n"
            f"Personality Traits: {traits}\n"
            f"Active Sales Objectives: {active_objs}\n"
            f"Objection Guidelines: {getattr(persona, 'objection_guidelines', '') or 'Highlight product benefits and value.'}\n"
        )

