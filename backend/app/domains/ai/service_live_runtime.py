"""Canonical AI Live Runtime Service with Persona, Catalog Grounding, and Takeover gate."""

from contextvars import ContextVar
from typing import Dict, Any, Optional, List, Tuple
from uuid import UUID
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import TenantContext
from app.core.tenant_session import tenant_database_session
from app.core.uow import UnitOfWork
from app.domains.ai.orchestrator import AIOrchestrator
from app.domains.ai.service_persona import PersonaService
from app.domains.ai.tools.service_grounding import CatalogGroundingService
from app.domains.ai.tools.service_order_integrity import OrderIntegrityService
from app.domains.ai.conversation.service_control import ConversationControlService

logger = structlog.get_logger(__name__)
_TURN_CTX: ContextVar[Optional[Dict[str, Any]]] = ContextVar("canonical_ai_turn_ctx", default=None)

_PRE_HTTP_ERROR_PREFIXES = ("No client for channel", "Customer not found", "No WhatsApp integration", "No session ID", "No gateway URL configured")


class CanonicalAIRuntime(AIOrchestrator):
    """Hardened canonical runtime for live customer messaging with takeover concurrency safety."""

    def __init__(self, db: AsyncSession, context: Optional[TenantContext] = None, embedder: Optional[Any] = None):
        super().__init__(db, context=context)
        self.embedder = embedder
        self.clear_turn_context()

    def clear_turn_context(self) -> None:
        """Reset per-turn and dispatch lease state on the runtime instance and current task."""
        _TURN_CTX.set(None)
        self._active_message_id: Optional[UUID] = None
        self._active_lease_token: Optional[str] = None
        self._active_lease_required: bool = False
        self._last_send_outcome: Optional[Dict[str, Any]] = None
        self._active_send_token: Optional[str] = None
        self._media_dispatch_aborted: bool = False
        self._turn_takeover_version: int = 1

    def _new_turn_ctx(self, message_id: Optional[UUID] = None, lease_token: Optional[str] = None, lease_required: bool = False) -> Dict[str, Any]:
        """Build a fresh per-coroutine turn context dictionary."""
        return {"message_id": message_id, "lease_token": lease_token, "lease_required": lease_required, "send_token": None, "takeover_version": 1, "media_aborted": False, "last_outcome": None}

    def bind_dispatch_lease(self, message_id: Optional[UUID], lease_token: Optional[str], *, require_lease: bool = True) -> None:
        """Bind durable dispatch intent message ID and lease token into current coroutine turn context."""
        _TURN_CTX.set(self._new_turn_ctx(message_id, lease_token, require_lease))

    def _turn_get(self, key: str, attr: str, default: Any = None) -> Any:
        t = _TURN_CTX.get()
        return t.get(key, default) if t is not None else getattr(self, attr, default)

    def _turn_set(self, key: str, attr: str, value: Any) -> None:
        t = _TURN_CTX.get()
        if t is not None:
            t[key] = value
        else:
            setattr(self, attr, value)

    async def process_customer_message(
        self, customer_id: UUID, message_content: str, channel: str,
        project_id: Optional[UUID] = None, external_id: Optional[str] = None,
        media_url: Optional[str] = None, media_type: Optional[str] = None, is_audio: bool = False,
        dispatch_message_id: Optional[UUID] = None, dispatch_lease_token: Optional[str] = None,
        require_lease: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Process incoming message with dynamic published persona and takeover gate."""
        if dispatch_message_id is not None or dispatch_lease_token is not None or require_lease is not None:
            turn_ctx = self._new_turn_ctx(
                dispatch_message_id, dispatch_lease_token, True if require_lease is None else require_lease
            )
        else:
            turn_ctx = _TURN_CTX.get() or self._new_turn_ctx()
        tok = _TURN_CTX.set(turn_ctx)
        try:
            ctx = self._resolve_context(project_id)
            ctrl = await ConversationControlService.get_control_state(self.db, ctx.project_id, customer_id)
            if not ctrl["ai_enabled"]:
                logger.info("Human takeover active; AI processing suspended", customer_id=str(customer_id))
                return {"status": "ai_disabled", "message": "Human takeover active for this customer."}
            from app.domains.ai.guardrails.injection_detector import PromptInjectionDetector
            if PromptInjectionDetector.scan(message_content).is_injection:
                await ConversationControlService.record_human_takeover(
                    self.db, ctx.project_id, customer_id, disable_ai=True, reason="adversarial_injection"
                )
                logger.warning("Injection detected; human takeover escalated", customer_id=str(customer_id))
                return {
                    "status": "escalated", "needs_human": True, "reason": "adversarial_injection",
                    "response": "تم تحويل المحادثة لأحد ممثلي خدمة العملاء للرد على استفسارك بدقة.",
                }
            tv = int(ctrl.get("takeover_version", 1))
            self._turn_set("takeover_version", "_turn_takeover_version", tv)
            self._turn_set("send_token", "_active_send_token", ConversationControlService.issue_ai_send_token(
                project_id=ctx.project_id, customer_id=customer_id, channel=channel, takeover_version=tv
            ))
            try:
                persona_svc = PersonaService(UnitOfWork(self.db))
                active_persona = await persona_svc.get_active_persona(ctx)
                if active_persona:
                    from sqlalchemy import select
                    from app.domains.projects.models import Project
                    proj = (await self.db.execute(select(Project).where(Project.id == ctx.project_id))).scalar_one_or_none()
                    if proj:
                        proj.personality_prompt = persona_svc.compile_persona_prompt(active_persona)
                        proj.bot_name = active_persona.name
            except Exception as p_err:
                logger.warning("Could not load published persona; using default", error=str(p_err))
            res = await super().process_customer_message(
                customer_id=customer_id, message_content=message_content, channel=channel,
                project_id=ctx.project_id, external_id=external_id, media_url=media_url, media_type=media_type
            )
            outcome = self._turn_get("last_outcome", "_last_send_outcome")
            if outcome and outcome.get("status") == "uncertain":
                return outcome
            return res
        finally:
            _TURN_CTX.reset(tok)
            self.clear_turn_context()

    async def _check_inventory(self, project_id: UUID, query: str, product_id: Optional[str] = None) -> Dict[str, Any]:
        """Grounded inventory lookup via CatalogGroundingService with variant support."""
        search_query = product_id or query or "all"
        fact = await CatalogGroundingService(self.db).ground_product_query(project_id=project_id, query=search_query)
        if not fact.is_grounded:
            return {"status": "success", "found": False, "message": f"No products matching '{search_query}' found in verified catalog.", "suggestion": "Please check with the sales team for custom requests."}
        template = f"المنتج: {fact.product_name}" + (f" ({fact.variant_title})" if fact.variant_title else "") + f"\n💰 السعر: {fact.effective_price or fact.price} {fact.currency}\n📦 الحالة: {fact.availability_label}"
        return {
            "status": "success", "found": True, "product_name": fact.product_name, "variant_title": fact.variant_title,
            "in_stock": fact.is_in_stock, "status_label": fact.availability_label,
            "unit_price": float(fact.effective_price or fact.price or 0.0),
            "currency": fact.currency, "is_grounded": True, "final_response_template": template
        }

    async def _get_knowledge_context(self, project_id: UUID, query: str) -> str:
        """Fetch verified knowledge via HybridRetriever with attribution and conflict guards."""
        from app.domains.ai.rag.hybrid_retriever import HybridRetriever
        try:
            retriever = HybridRetriever(embedder=self.embedder)
            res = await retriever.retrieve(session=self.db, project_id=project_id, query=query, top_k=3, min_similarity_threshold=0.25)
            if res.requires_clarification:
                return f"\n\n**CUSTOMER CLARIFICATION REQUIRED:** Missing essential details ({res.rejection_reason}). Prompt customer for info; do NOT guess."
            if not res.has_sufficient_evidence:
                return "\n\n**VERIFIED POLICIES:** No verified policy found. Do NOT fabricate rules."
            if res.is_conflicting:
                return f"\n\n**VERIFIED POLICIES (CONFLICTING):**\n{res.formatted_context}\n⚠️ Conflicting rules found. Ask customer for details or escalate to human."
            return f"\n\n**VERIFIED POLICIES (AUTHORITATIVE):**\n{res.formatted_context}\n⚠️ Answer strictly using the verified policies above."
        except Exception as e:
            logger.warning("Hybrid knowledge retrieval failed", error=str(e))
            return ""

    async def _create_order(
        self, customer_id: UUID, project_id: UUID, items: List[Dict[str, Any]],
        shipping_address: Optional[str] = None, customer_name: Optional[str] = None,
        customer_phone: Optional[str] = None, customer_email: Optional[str] = None, notes: Optional[str] = None
    ) -> Dict[str, Any]:
        """Authoritative order creation via OrderIntegrityService; ignores LLM prices."""
        return await OrderIntegrityService.create_verified_order(
            session=self.db, project_id=project_id, customer_id=customer_id, raw_items=items,
            shipping_address=shipping_address, customer_name=customer_name,
            customer_phone=customer_phone, customer_email=customer_email, notes=notes
        )

    def _classify_send_result(self, res: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(res, dict) or res.get("status") != "error":
            return res
        err = str(res.get("message") or "")
        if any(p in err for p in _PRE_HTTP_ERROR_PREFIXES) or ("No " in err and " ID for customer" in err):
            return res
        out = {"status": "uncertain", "reason": err}
        self._turn_set("last_outcome", "_last_send_outcome", out)
        return out

    async def _authorize_outbound_send(
        self, project_id: UUID, customer_id: UUID, token_str: Optional[str]
    ) -> Tuple[bool, str]:
        """Validate outbound send token and enforce pre-HTTP INVOKING dispatch fence."""
        msg_id = self._turn_get("message_id", "_active_message_id")
        lease_token = self._turn_get("lease_token", "_active_lease_token")
        async with tenant_database_session(project_id) as token_db:
            if not msg_id or not lease_token or not str(lease_token).strip():
                await token_db.rollback()
                logger.warning("Missing dispatch lease for fenced outbound send", project_id=str(project_id), customer_id=str(customer_id), message_id=str(msg_id) if msg_id else None)
                return False, "missing_dispatch_lease"
            authorized, reason = await ConversationControlService.validate_and_consume_token(
                session=token_db, token_str=token_str, project_id=project_id, customer_id=customer_id, owns_session=True
            )
            if authorized:
                from app.domains.ai.dispatch.repository import DispatchIntentRepository
                fenced = await DispatchIntentRepository(token_db).mark_invoking(
                    f"msg:{msg_id}"[:64], lease_token
                )
                if not fenced:
                    await token_db.rollback()
                    logger.warning("Pre-HTTP INVOKING fence failed; aborting outbound send", project_id=str(project_id), customer_id=str(customer_id), message_id=str(msg_id))
                    return False, "invoking_fence_failed"
                await token_db.commit()
            return authorized, reason

    async def _send_message(
        self, customer_id: UUID, message: str, channel: str, project_id: Optional[UUID] = None,
        existing_message_id: Optional[UUID] = None, quick_replies: Optional[List[Dict[str, str]]] = None,
        comment_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Atomic outbound gate: Validates takeover token before channel transmission."""
        ctx = self._resolve_context(project_id)
        if existing_message_id is None:
            from app.domains.ai.rag.evidence_gate import EvidenceSufficiencyGate
            message = EvidenceSufficiencyGate.verify_post_generation(
                message, getattr(self, "_last_retrieval_result", None), project_id=ctx.project_id
            )
            send_token = self._turn_get("send_token", "_active_send_token")
            authorized, reason = await self._authorize_outbound_send(ctx.project_id, customer_id, send_token if send_token is not None else self._active_send_token)
            if not authorized:
                self._turn_set("media_aborted", "_media_dispatch_aborted", True)
                logger.warning("Outbound AI response aborted by takeover gate", project_id=str(ctx.project_id), customer_id=str(customer_id), channel=channel, reason=reason)
                return {"status": "aborted", "reason": reason, "message": "Human takeover active; AI outbound blocked."}
        source_msg_id = self._turn_get("message_id", "_active_message_id")
        super_kwargs: Dict[str, Any] = {}
        if existing_message_id is None and source_msg_id is not None:
            super_kwargs["source_message_id"] = source_msg_id
            super_kwargs["dispatch_intent_id"] = f"msg:{source_msg_id}"[:64]
        res = await super()._send_message(
            customer_id=customer_id, message=message, channel=channel, project_id=ctx.project_id,
            existing_message_id=existing_message_id, quick_replies=quick_replies, comment_id=comment_id,
            **super_kwargs,
        )
        return self._classify_send_result(res)

    async def _send_whatsapp_media(
        self, customer_id: UUID, media_url: str, media_type: str, project_id: UUID, caption: str = ""
    ) -> Dict[str, Any]:
        """Atomic outbound media gate: Validates takeover token before media transmission."""
        if self._turn_get("media_aborted", "_media_dispatch_aborted", False):
            return {"status": "aborted", "reason": "media_dispatch_previously_aborted"}
        ctx = self._resolve_context(project_id)
        if caption:
            from app.domains.ai.rag.evidence_gate import EvidenceSufficiencyGate
            caption = EvidenceSufficiencyGate.verify_post_generation(
                caption, getattr(self, "_last_retrieval_result", None), project_id=ctx.project_id
            )
        media_token = ConversationControlService.issue_ai_send_token(
            project_id=ctx.project_id, customer_id=customer_id, channel="whatsapp",
            takeover_version=self._turn_get("takeover_version", "_turn_takeover_version", 1)
        )
        authorized, reason = await self._authorize_outbound_send(ctx.project_id, customer_id, media_token)
        if not authorized:
            self._turn_set("media_aborted", "_media_dispatch_aborted", True)
            logger.warning("Outbound AI media aborted by takeover gate", project_id=str(ctx.project_id), customer_id=str(customer_id), reason=reason)
            return {"status": "aborted", "reason": reason, "message": "Human takeover active; AI media outbound blocked."}
        res = await super()._send_whatsapp_media(customer_id=customer_id, media_url=media_url, media_type=media_type, project_id=ctx.project_id, caption=caption)
        return self._classify_send_result(res)
