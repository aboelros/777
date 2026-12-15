"""Centralized Webhook Processor: deduplication, customer mapping, tenant database session."""

from typing import Optional, Dict, Any
from datetime import datetime, timezone
from uuid import UUID
import asyncio
import time
import structlog
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from fastapi import BackgroundTasks

from app.core.context import ServiceContext, TenantContext
from app.core.websockets import manager as ws_manager
from app.core.tenant_session import TenantSession, tenant_database_session
from app.domains.messages.models import Message, MessageDirection
from app.domains.customers.models import CustomerProfile
from app.domains.orders.models import Order
from app.services.webhook_domain import NormalizedMessage
from app.services.webhook_profile_enricher import WebhookProfileEnricher
from app.services import dispatch_bridge

logger = structlog.get_logger(__name__)
DEDUP_WINDOW_SECONDS = 60
_fallback_cache: Dict[str, float] = {}

async def _is_duplicate(key: str, *, mark: bool = True) -> bool:
    try:
        from app.services.cache_service import cache
        if cache.enabled and cache.redis_client:
            redis_key = f"dedup:{key}"
            if await cache.redis_client.get(redis_key):
                return True
            if mark:
                await cache.redis_client.setex(redis_key, DEDUP_WINDOW_SECONDS, "1")
            return False
    except Exception:
        pass
    now = time.time()
    for k in [k for k, t in _fallback_cache.items() if now - t > DEDUP_WINDOW_SECONDS]:
        del _fallback_cache[k]
    if key in _fallback_cache:
        return True
    if mark:
        _fallback_cache[key] = now
    return False

class WebhookProcessor:
    """Centralized service for processing incoming webhooks into verified domain records."""
    def __init__(self, db: AsyncSession, background_tasks: BackgroundTasks):
        self.db = db
        self.background_tasks = background_tasks
        self.enricher = WebhookProfileEnricher(db)

    async def process_message(self, context: ServiceContext, data: NormalizedMessage) -> Dict[str, Any]:
        """Main entry point to process a normalized message."""
        if not context.project_id:
            raise ValueError("WebhookProcessor requires resolved context.project_id")
        if not data.external_id or not str(data.external_id).strip():
            return {"status": "skipped", "reason": "missing_event_id"}
        if not isinstance(self.db, TenantSession) or self.db.project_id != str(context.project_id):
            raw = self.db._session if isinstance(self.db, TenantSession) else self.db
            self.db = TenantSession(raw, context.project_id)
            self.enricher = WebhookProfileEnricher(self.db)
        eid_key = f"{context.project_id}:{data.provider}:{data.external_id}"
        if await _is_duplicate(eid_key, mark=False):
            logger.warning("Duplicate external_id rejected", external_id=data.external_id)
            return {"status": "skipped", "reason": "duplicate_external_id"}
        if data.is_from_me:
            return {"status": "skipped", "reason": "echo_message"}
        customer = await self._get_or_create_customer(context, data)
        takeover_active = dispatch_bridge.is_takeover_active(getattr(customer, "ai_enabled", None), getattr(customer, "extra_data", None))
        self._last_takeover_active = takeover_active
        message = await self._save_message(context, customer.id, data, takeover_version=dispatch_bridge.extract_takeover_version(getattr(customer, "extra_data", None)), takeover_active=takeover_active)
        if not message:
            return {"status": "skipped", "reason": "duplicate_or_error"}
        takeover_active = self._last_takeover_active
        await _is_duplicate(eid_key, mark=True)
        try:
            await ws_manager.broadcast_to_project(context.project_id, {
                "type": "new_message",
                "message": {
                    "id": str(message.id),
                    "content": message.content,
                    "direction": message.direction,
                    "platform": message.platform,
                    "created_at": message.created_at.isoformat() if message.created_at else datetime.now(timezone.utc).isoformat(),
                    "customer_id": str(customer.id),
                    "customer_name": customer.name
                }
            })
        except Exception as ws_err:
            logger.warning("WebSocket broadcast failed", error=str(ws_err))
        if takeover_active:
            return {"status": "processed", "message_id": str(message.id), "customer_id": str(customer.id), "ai_suppressed": True, "reason": "human_takeover"}
        self._trigger_ai_processing(message.id, context.project_id)
        return {"status": "processed", "message_id": str(message.id), "customer_id": str(customer.id)}

    async def _get_or_create_customer(self, context: ServiceContext, data: NormalizedMessage) -> CustomerProfile:
        query = select(CustomerProfile).where(
            CustomerProfile.project_id == context.project_id,
            CustomerProfile.customer_id == data.sender_id
        )
        res = await self.db.execute(query)
        customer = res.scalar_one_or_none()
        if not customer:
            try:
                customer = CustomerProfile(
                    project_id=context.project_id,
                    customer_id=data.sender_id,
                    name=data.sender_name,
                    platform_accounts={data.platform: data.sender_id},
                    phone=data.sender_id if data.platform == "whatsapp" else None
                )
                self.db.add(customer)
                await self.db.commit()
                await self.db.refresh(customer)
            except IntegrityError:
                await self.db.rollback()
                customer = (await self.db.execute(query)).scalar_one()
        # Opportunistic enrichment via enricher (name placeholders or missing avatar)
        placeholders = {"Unknown", "Instagram User", "Facebook User", "WhatsApp User", "User"}
        cust_name = getattr(customer, "name", None)
        needs_name = not cust_name or str(cust_name).strip() in placeholders
        needs_avatar = not getattr(customer, "avatar_url", None)
        if data.platform in ["facebook", "instagram"] and (needs_name or needs_avatar):
            prof = await self.enricher.fetch_meta_profile(context.project_id, data.platform, data.sender_id)
            if prof:
                full_name = (
                    prof.get("name")
                    or " ".join(filter(None, [prof.get("first_name"), prof.get("last_name")])).strip()
                    or None
                )
                if needs_name and full_name:
                    customer.name = full_name
                pic = prof.get("profile_pic") or prof.get("profile_picture_url")
                if needs_avatar and pic:
                    stored = await self.enricher.persist_avatar(context.project_id, customer.id, pic)
                    customer.avatar_url = stored or pic
                self.db.add(customer)
                await self.db.commit()
        return customer

    async def _save_message(
        self, context: ServiceContext, customer_id: UUID, data: NormalizedMessage, takeover_version: int = 1, takeover_active: bool = False
    ) -> Optional[Message]:
        stmt = select(Message).where(
            Message.project_id == context.project_id,
            Message.provider == data.provider,
            Message.external_id == data.external_id
        )
        existing_msg = (await self.db.execute(stmt)).scalar_one_or_none()
        if existing_msg:
            # Message is already durably persisted with its atomic outbox/dispatch intent;
            # never re-create outbox or re-trigger AI even after 7-day outbox pruning.
            return None
        order_id = None
        if data.media_type == "event_order":
            try:
                raw_payload = (data.extra_data or {}).get("payload", {})
                new_order = Order(
                    project_id=context.project_id, customer_id=customer_id, external_id=data.external_id,
                    provider=data.provider, status=raw_payload.get("financial_status", "pending"),
                    total=float(raw_payload.get("total_price", 0.0)), currency=raw_payload.get("currency", "USD"),
                    items=raw_payload.get("items", []), extra_data=data.extra_data,
                )
                self.db.add(new_order)
                await self.db.flush()
                order_id = new_order.id
            except Exception as e:
                logger.error("Failed creating order from event", error=str(e))
        new_message = Message(
            project_id=context.project_id,
            customer_id=customer_id,
            order_id=order_id,
            content=data.content,
            direction=MessageDirection.INBOUND,
            platform=data.platform,
            provider=data.provider,
            external_id=data.external_id,
            sender={"id": data.sender_id, "name": data.sender_name, "platform": data.platform},
            content_type=data.media_type or "text",
            status="received",
            extra_data=data.extra_data or {}
        )
        if data.media_url:
            new_message.attachments = [{"url": data.media_url, "type": data.media_type}]
        try:
            cust_stmt = select(CustomerProfile).where(CustomerProfile.id == customer_id, CustomerProfile.project_id == context.project_id).with_for_update()
            locked_cust = (await self.db.execute(cust_stmt)).scalar_one_or_none()
            if locked_cust is not None:
                takeover_active = dispatch_bridge.is_takeover_active(getattr(locked_cust, "ai_enabled", True), getattr(locked_cust, "extra_data", {}))
                takeover_version = dispatch_bridge.extract_takeover_version(locked_cust.extra_data)
            self._last_takeover_active = takeover_active
            self.db.add(new_message)
            await self.db.flush()
            if not takeover_active:
                from app.services.ai_outbox_service import build_ai_outbox_dedup_key, record_ai_outbox_intent
                dedup_key = build_ai_outbox_dedup_key(context.project_id, data.provider, data.external_id, new_message.id)
                await record_ai_outbox_intent(self.db, context.project_id, new_message.id, dedup_key)
                await dispatch_bridge.bridge_create_intent(self.db, context.project_id, customer_id, data.platform, new_message.id, dedup_key, takeover_version, data.content)
            await self.db.commit()
            await self.db.refresh(new_message)
            return new_message
        except IntegrityError:
            logger.warning("Duplicate inbound message suppressed", project_id=str(context.project_id), external_id=data.external_id)
            await self.db.rollback()
            return None
        except Exception as exc:
            logger.error("Failed saving inbound message", error=str(exc), project_id=str(context.project_id))
            await self.db.rollback()
            return None
    def _trigger_ai_processing(self, message_id: UUID, project_id: UUID):
        """Execute canonical AI runtime in strict tenant-scoped database session."""
        async def run_ai_logic(msg_id: str, proj_id: str):
            dedup_key: Optional[str] = None
            fencing_token: Optional[int] = None
            lease_token: Optional[str] = None
            try:
                from app.domains.ai.service_live_runtime import CanonicalAIRuntime
                from app.services.ai_outbox_service import claim_outbox_job
                from app.services.dispatch_recovery import finalize_runtime_dispatch
                from app.services.takeover_guard import authorize_ai_dispatch
                logger.info("Starting AI processing (canonical runtime)", message_id=msg_id, project_id=proj_id)
                async with tenant_database_session(proj_id) as db:
                    stmt = select(Message).where(Message.id == UUID(msg_id), Message.project_id == UUID(proj_id))
                    msg = (await db.execute(stmt)).scalar_one_or_none()
                    if not msg:
                        return
                    from app.services.ai_outbox_service import build_ai_outbox_dedup_key
                    dedup_key = build_ai_outbox_dedup_key(proj_id, msg.provider, msg.external_id, msg.id)
                    claimed, fencing_token = await claim_outbox_job(db, dedup_key)
                    if not claimed:
                        return
                    authorized, lease_token = await authorize_ai_dispatch(
                        db, UUID(proj_id), msg.customer_id, msg.id, dedup_key
                    )
                    if not authorized:
                        return
                    tenant_ctx = TenantContext(project_id=UUID(proj_id), roles=["system"])
                    runtime = CanonicalAIRuntime(db, context=tenant_ctx)
                    await runtime.initialize_integrations(UUID(proj_id))
                    if hasattr(runtime, "bind_dispatch_lease"): runtime.bind_dispatch_lease(msg.id, lease_token, require_lease=True)
                    media_url = msg.attachments[0].get("url") if msg.attachments else None
                    media_type = msg.attachments[0].get("type") if msg.attachments else msg.content_type
                    res = await runtime.process_customer_message(
                        customer_id=msg.customer_id, message_content=msg.content, channel=msg.platform,
                        project_id=UUID(proj_id), external_id=msg.external_id, media_url=media_url, media_type=media_type,
                    )
                    await finalize_runtime_dispatch(
                        db, msg.id, dedup_key, fencing_token, lease_token, res, dispatch_bridge.bridge_complete_intent
                    )
            except Exception as e:
                await dispatch_bridge.record_ai_failure_safely(proj_id, dedup_key, fencing_token, msg_id, lease_token, e, retryable=True)
                logger.error("AI processing failed in canonical runtime", error=str(e), message_id=msg_id)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(run_ai_logic(str(message_id), str(project_id)))
        except RuntimeError:
            asyncio.run(run_ai_logic(str(message_id), str(project_id)))
