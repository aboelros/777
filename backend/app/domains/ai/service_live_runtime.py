"""Canonical AI Live Runtime Service with Persona, Catalog Grounding, and Takeover gate."""

from contextvars import ContextVar
from typing import Dict, Any, Optional, List, Tuple
from uuid import NAMESPACE_URL, UUID, uuid5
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

    def clear_turn_context(self, *, reset_ctx: bool = True) -> None:
        """Reset per-turn and dispatch lease state on the runtime instance and optionally current task."""
        if reset_ctx:
            _TURN_CTX.set(None)
        self._active_message_id: Optional[UUID] = None
        self._active_lease_token: Optional[str] = None
        self._active_lease_required: bool = False
        self._last_send_outcome: Optional[Dict[str, Any]] = None
        self._active_send_token: Optional[str] = None
        self._media_dispatch_aborted: bool = False
        self._turn_takeover_version: int = 1
        self._last_retrieval_result: Optional[Any] = None

    def _new_turn_ctx(self, message_id: Optional[UUID] = None, lease_token: Optional[str] = None, lease_required: bool = False) -> Dict[str, Any]:
        """Build a fresh per-coroutine turn context dictionary."""
        return {"message_id": message_id, "lease_token": lease_token, "lease_required": lease_required, "send_token": None, "takeover_version": 1, "media_aborted": False, "last_outcome": None, "retrieval_result": None}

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
            # Policy may have changed since the webhook was accepted.
            from app.services.integration_policy_service import is_integration_enabled
            if not await is_integration_enabled(self.db, ctx.project_id, channel):
                return {"status": "integration_disabled", "reason": "integration_disabled"}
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
            if "system" in (ctx.roles or ()) and not ctx.user_id:
                from app.services.beta_quota import bind_worker_billing_owner
                await bind_worker_billing_owner(self.db, ctx.project_id)
            tv = int(ctrl.get("takeover_version", 1))
            self._turn_set("takeover_version", "_turn_takeover_version", tv)
            self._turn_set("send_token", "_active_send_token", ConversationControlService.issue_ai_send_token(
                project_id=ctx.project_id, customer_id=customer_id, channel=channel, takeover_version=tv
            ))
            try:
                persona_svc = PersonaService(UnitOfWork(self.db))
                active_persona = await persona_svc.get_active_persona(ctx)
                if active_persona:
                    # A published persona belongs to this turn. Do not dirty the mapped
                    # Project or overwrite merchant settings during a later autoflush.
                    self._turn_set("persona", "_persona", {
                        "prompt": persona_svc.compile_persona_prompt(active_persona),
                        "name": active_persona.name,
                    })
            except Exception as p_err:
                logger.warning("Could not load published persona; using default", error=str(p_err))
            res = await super().process_customer_message(
                customer_id=customer_id, message_content=message_content, channel=channel,
                project_id=ctx.project_id, external_id=external_id, media_url=media_url, media_type=media_type
            )
            outcome = self._turn_get("last_outcome", "_last_send_outcome")
            if outcome and outcome.get("status") in ("uncertain", "quota_denied"):
                return outcome
            return res
        finally:
            _TURN_CTX.reset(tok)
            # A lease bound before this call is the previous ContextVar value.
            # Do not leave that completed turn available to later work in this task.
            if _TURN_CTX.get() is turn_ctx:
                _TURN_CTX.set(None)
            self.clear_turn_context(reset_ctx=False)

    async def _get_knowledge_context(self, project_id: UUID, query: str) -> str:
        """Fetch verified knowledge via HybridRetriever with attribution and conflict guards."""
        from app.domains.ai.rag.hybrid_retriever import HybridRetriever
        try:
            retriever = HybridRetriever(embedder=self.embedder)
            res = await retriever.retrieve(session=self.db, project_id=project_id, query=query, top_k=5, min_similarity_threshold=0.25)
            verified_chunks = (
                [
                    {
                        "chunk_id": str(c.chunk_id),
                        "document_id": str(c.document_id),
                        "project_id": str(c.project_id),
                        "title": c.title,
                        "text": c.text,
                    }
                    for c in (getattr(res, "chunks", None) or [])
                ]
                if getattr(res, "has_sufficient_evidence", False) and not getattr(res, "is_conflicting", False)
                else []
            )
            self._turn_set(
                "retrieval_result",
                "_last_retrieval_result",
                {
                    "chunks": verified_chunks,
                    "has_sufficient_evidence": getattr(res, "has_sufficient_evidence", False),
                    "requires_clarification": getattr(res, "requires_clarification", False),
                    "is_conflicting": getattr(res, "is_conflicting", False),
                    "rejection_reason": getattr(res, "rejection_reason", None),
                },
            )
            if res.requires_clarification:
                return f"\n\n**CUSTOMER CLARIFICATION REQUIRED:** Missing essential details ({res.rejection_reason}). Prompt customer for info; do NOT guess."
            if not res.has_sufficient_evidence:
                return "\n\n**VERIFIED POLICIES:** No verified policy found. Do NOT fabricate rules."
            if res.is_conflicting:
                return f"\n\n**VERIFIED POLICIES (CONFLICTING):**\n{res.formatted_context}\n⚠️ Conflicting rules found. Ask customer for details or escalate to human."
            return f"\n\n**VERIFIED POLICIES (AUTHORITATIVE):**\n{res.formatted_context}\n⚠️ Answer strictly using the verified policies above."
        except Exception as e:
            self._turn_set("retrieval_result", "_last_retrieval_result", None)
            logger.warning("Hybrid knowledge retrieval failed", error=str(e))
            return ""

    async def _create_order(
        self, customer_id: UUID, project_id: UUID, items: List[Dict[str, Any]],
        shipping_address: Optional[str] = None, customer_name: Optional[str] = None,
        customer_phone: Optional[str] = None, customer_email: Optional[str] = None, notes: Optional[str] = None
    ) -> Dict[str, Any]:
        """Validate the entire selection before any stock deductions."""
        if not all(str(field or "").strip() for field in (shipping_address, customer_name, customer_phone)):
            return {"status": "error", "message": "Collect name, phone and shipping address first."}
        context = self._resolve_context(project_id)
        catalog = CatalogGroundingService(self.db)
        currency = None
        verified = []
        for item in items:
            try:
                product_id = UUID(str(item.get("product_id")))
                quantity = item.get("quantity")
                if type(quantity) not in (int, float) or quantity < 1 or int(quantity) != quantity:
                    raise ValueError
            except (AttributeError, TypeError, ValueError, OverflowError):
                return {"status": "error", "message": "Verify the product ID and positive whole quantity."}
            product = await catalog.repo.get_product(context.project_id, product_id)
            if not product or not product.is_active or product.status != "active":
                return {"status": "error", "message": "Product unavailable."}
            variant_id = item.get("variant_id")
            variant = next((v for v in product.variants if str(v.id) == variant_id
                            and v.project_id == context.project_id and v.status == "active" and not v.deleted_at), None)
            if (product.variants or variant_id) and not variant:
                return {"status": "error", "message": "Ask for the exact available variant before ordering."}
            fact = catalog.fact_for(product, variant)
            if not fact.is_grounded or not fact.is_in_stock or quantity > (fact.available_quantity or 0):
                return {"status": "error", "message": "Price or requested quantity unavailable."}
            if currency and currency != fact.currency:
                return {"status": "error", "message": "Different currencies require separate orders."}
            currency = fact.currency
            verified.append({"product_id": str(product_id), "variant_id": variant_id, "quantity": int(quantity)})
        source = self._turn_get("message_id", "_active_message_id")
        return await OrderIntegrityService.create_verified_order(
            session=self.db, project_id=context.project_id, customer_id=customer_id, raw_items=verified,
            idempotency_key=f"AI-{uuid5(NAMESPACE_URL, str(source)).hex}" if source else None,
            shipping_address=shipping_address, customer_name=customer_name,
            customer_phone=customer_phone, customer_email=customer_email, notes=notes
        )

    def _classify_send_result(self, res: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(res, dict) or res.get("status") != "error":
            return res
        if res.get("delivery") == "rejected":
            return res
        err = str(res.get("message") or "")
        if err == "global_emergency_stop_active" or err.startswith("integration_disabled:"):
            return res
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

            if not token_str or not str(token_str).strip():
                await token_db.rollback()
                logger.warning("Missing send token for outbound AI send", project_id=str(project_id), customer_id=str(customer_id))
                return False, "missing_send_token"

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

    async def _metered_send(self, project_id, send, **kwargs):
        from app.services.subscription_service import SubscriptionService
        from app.services.beta_quota import QuotaDenied
        turn = _TURN_CTX.get()
        if not turn or not turn.get("message_id"):
            result = {"status": "quota_denied", "reason": "missing_operation"}
            self._turn_set("last_outcome", "_last_send_outcome", result)
            return result
        previous = turn.get("last_outcome") or {}
        if previous.get("status") in ("quota_denied", "uncertain"):
            return previous
        index = turn.get("outbound_index", 0)
        turn["outbound_index"] = index + 1
        operation = f"reply:{turn['message_id']}:{index}"
        meter = SubscriptionService(self.db).meter(project_id, "messages", operation)
        meter.owner = turn.get("billing_owner")
        try:
            await meter.reserve()
        except QuotaDenied as exc:
            result = {"status": "quota_denied", "reason": str(exc)}
            turn["last_outcome"] = result
            return result
        try:
            if meter.token:
                from app.services.beta_quota import receipt_id
                kwargs["quota_receipt"] = receipt_id(meter.token)
            result = self._classify_send_result(await send(project_id=project_id, **kwargs))
        except Exception:
            await meter.settle("uncertain")
            raise
        status = result.get("status")
        if result.get("id") and status not in ("error", "uncertain", "aborted"):
            status = "success"
        await meter.settle({"success": "confirmed", "error": "released",
                            "aborted": "released"}.get(status, "uncertain"))
        return result

    async def _send_message(
        self, customer_id: UUID, message: str, channel: str, project_id: Optional[UUID] = None,
        existing_message_id: Optional[UUID] = None, quick_replies: Optional[List[Dict[str, str]]] = None,
        comment_id: Optional[str] = None, dispatch_id: Optional[str] = None,
        dispatch_auth: Optional[str] = None, fencing_token: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomic outbound gate: Validates takeover token before channel transmission."""
        ctx = self._resolve_context(project_id)
        if existing_message_id is None:
            from app.domains.ai.rag.evidence_gate import EvidenceSufficiencyGate
            message = EvidenceSufficiencyGate.verify_post_generation(
                message, self._turn_get("retrieval_result", "_last_retrieval_result"), project_id=ctx.project_id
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
            super_kwargs["dispatch_id"] = dispatch_id or f"msg:{source_msg_id}"[:64]
        elif existing_message_id is not None:
            if dispatch_id is not None:
                super_kwargs["dispatch_id"] = dispatch_id
            if dispatch_auth is not None:
                super_kwargs["dispatch_auth"] = dispatch_auth
            if fencing_token is not None:
                super_kwargs["fencing_token"] = fencing_token
        if existing_message_id is None:
            return await self._metered_send(
                ctx.project_id, super()._send_message, customer_id=customer_id, message=message,
                channel=channel, quick_replies=quick_replies, comment_id=comment_id, **super_kwargs,
            )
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
                caption, self._turn_get("retrieval_result", "_last_retrieval_result"), project_id=ctx.project_id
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
        return await self._metered_send(
            ctx.project_id, super()._send_whatsapp_media, customer_id=customer_id,
            media_url=media_url, media_type=media_type, caption=caption,
        )
