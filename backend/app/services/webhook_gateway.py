"""
Centralized Webhook Gateway for receiving and dispatching events from all integration platforms.
"""

from typing import Dict, Any, Optional
from uuid import UUID
import structlog
from fastapi import Request, HTTPException, BackgroundTasks
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import ServiceContext
from app.core.tenant_session import TenantSession
from app.services.webhook_domain import WebhookEvent, EventType, NormalizedMessage
from app.services.webhook_adapters import (
    MetaAdapter,
    TelegramAdapter,
    WAGatewayAdapter,
    ShopifyAdapter,
    TikTokAdapter,
    DiscordAdapter,
    BaseAdapter
)
from app.services.webhook_processor import WebhookProcessor
from app.services.webhook_resolver import WebhookProjectResolver

logger = structlog.get_logger(__name__)


class WebhookGateway:
    """Centralized inbound gateway dispatching to domain processors."""

    def __init__(self, db: AsyncSession, background_tasks: BackgroundTasks):
        self.db = db
        self.background_tasks = background_tasks
        self.resolver = WebhookProjectResolver(db)
        self.adapters: Dict[str, BaseAdapter] = {
            "meta": MetaAdapter(), "telegram": TelegramAdapter(),
            "wa_gateway": WAGatewayAdapter(), "shopify": ShopifyAdapter(),
            "tiktok": TikTokAdapter(), "discord": DiscordAdapter(),
        }
    async def handle_inbound(
        self,
        request: Request,
        explicit_project_id: Optional[UUID] = None
    ) -> Dict[str, Any]:
        """Handle incoming webhook request across supported platforms."""
        try:
            body = await request.body()
            payload = await request.json()
        except Exception as exc:
            logger.warning("Failed to parse webhook JSON payload", error=str(exc))
            payload = {}
            body = b""
        platform = self._detect_platform(request, payload)
        if not platform:
            logger.warning("Unknown webhook platform", headers=request.headers)
            return {"status": "ignored", "reason": "unknown_platform"}

        adapter = self.adapters.get(platform)
        if not adapter:
            logger.error("No adapter for platform", platform=platform)
            return {"status": "error", "reason": "no_adapter"}

        tg_secret_hash: Optional[str] = None
        if platform == "telegram":
            from app.services.telegram_webhook_security import authenticate_telegram_gateway_header
            tg_ok, tg_secret_hash = authenticate_telegram_gateway_header(request, adapter)
            if not tg_ok:
                raise HTTPException(status_code=403, detail="Invalid signature")
        elif not adapter.verify_signature(request, body):
            raise HTTPException(status_code=401 if platform == "discord" else 403, detail="Invalid signature")

        # Meta is a shared transport. Resolve its merchant channel per event below.
        if platform != "meta":
            from app.services.integration_policy_service import require_release_channel
            require_release_channel(platform)

        fencing_token = None
        if platform == "discord":
            if payload.get("type") == 1:
                return {"type": 1}
            interaction_id = str(payload.get("id") or "").strip()
            if not interaction_id:
                raise HTTPException(status_code=400, detail="Missing Discord interaction ID")
            from app.services.discord_deduplication import (
                claim_discord_interaction_atomic,
                complete_discord_interaction,
                fail_discord_interaction,
            )
            try:
                claimed, status_reason, fencing_token = await claim_discord_interaction_atomic(self.db, interaction_id)
            except Exception as e:
                logger.error("Discord deduplication failed closed", error=str(e), interaction_id=interaction_id)
                raise HTTPException(status_code=503, detail="Deduplication storage unavailable") from e
            if not claimed:
                return {"status": "duplicate_ignored", "reason": status_reason, "interaction_id": interaction_id}

        norm_kwargs = {"webhook_id": request.headers.get("X-Shopify-Webhook-Id")} if platform == "shopify" else {}
        raw_events = adapter.normalize_events(payload, **norm_kwargs) if hasattr(adapter, "normalize_events") else None
        events = raw_events if isinstance(raw_events, list) else ([ev] if (ev := adapter.normalize(payload, **norm_kwargs)) else [])
        if not events:
            return {"status": "ignored"}

        last_project_id = None
        for event in events:
            if platform == "telegram":
                event.payload.pop("telegram_secret_hash", None)
                if tg_secret_hash:
                    event.payload["telegram_secret_hash"] = tg_secret_hash
            project_id = await self.resolver.resolve_project(event, explicit_project_id)
            if not project_id:
                if platform == "telegram" and tg_secret_hash:
                    raise HTTPException(status_code=403, detail="Invalid signature")
                logger.warning("Could not resolve project for event", event_id=event.event_id, platform=platform)
                continue
            event.project_id = project_id
            last_project_id = project_id
            from app.services.integration_policy_service import is_integration_enabled
            eff_provider = getattr(event, "platform", None) or platform
            if eff_provider == "meta":
                obj_type = str(payload.get("object") or "").lower()
                eff_provider = "whatsapp" if obj_type == "whatsapp_business_account" else ("facebook" if obj_type == "page" else "instagram")
            if not await is_integration_enabled(self.db, project_id, eff_provider):
                logger.warning("Inbound webhook rejected: integration disabled", platform=eff_provider, project_id=str(project_id))
                raise HTTPException(status_code=403, detail=f"Integration '{eff_provider}' is disabled for this account")
            try:
                await self._dispatch(event)
            except Exception:
                if platform == "discord":
                    await fail_discord_interaction(self.db, interaction_id, fencing_token=fencing_token)
                raise
        if not last_project_id:
            return {"status": "ignored", "reason": "project_not_found"}
        if platform == "discord":
            await complete_discord_interaction(self.db, interaction_id, fencing_token=fencing_token)
        return {"status": "processed", "project_id": str(last_project_id)}

    def _detect_platform(self, request: Request, payload: Dict[str, Any]) -> Optional[str]:
        """Detect incoming platform from headers or payload patterns."""
        headers = request.headers
        if "X-Hub-Signature-256" in headers and "object" in payload:
            return "meta"
        if "X-WA-Signature" in headers:
            return "wa_gateway"
        if "X-Telegram-Bot-Api-Secret-Token" in headers:
            return "telegram"
        if "X-Shopify-Hmac-Sha256" in headers:
            return "shopify"
        if "X-Signature-Ed25519" in headers:
            return "discord"
        if "TikTok-Signature" in headers:
            return "tiktok"
        if str(request.url.path).rstrip("/").endswith("/tiktok"):
            return "tiktok"

        auth_hdr = str(headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            auth_hdr = ""
        if auth_hdr and len(auth_hdr) == 64 and "shop_id" in payload and isinstance(payload.get("type"), int):
            return "tiktok"
        if "object" in payload and payload["object"] in ["whatsapp_business_account", "page", "instagram"]:
            return "meta"
        if "session_id" in payload or ("data" in payload and "session_id" in payload["data"]):
            return "wa_gateway"
        if "update_id" in payload:
            return "telegram"
        if "order_number" in payload or ("first_name" in payload and "orders_count" in payload):
            return "shopify"
        if "message" in payload:
            return "telegram"
        return None

    async def _dispatch(self, event: WebhookEvent) -> None:
        """Dispatch validated and normalized event to WebhookProcessor or status updater."""
        if event.event_type in (EventType.MESSAGE_DELIVERED, EventType.MESSAGE_READ, EventType.MESSAGE_STATUS_UPDATED):
            return await self._handle_status_event(event)

        content = event.payload.get("text") or ""
        media_type = "text"

        if event.event_type == EventType.ORDER_CREATED:
            order_id = event.payload.get("order_number", event.event_id)
            total = f"{event.payload.get('total_price', '0')} {event.payload.get('currency', '')}"
            content = f"System Event: New Order #{order_id} received. Total: {total}"
            media_type = "event_order"

        elif event.event_type == EventType.CUSTOMER_CREATED:
            content, media_type = f"System Event: New Customer Registered: {event.sender_name}", "event_customer"
        elif event.event_type == EventType.COMMENT_CREATED:
            content, media_type = event.payload.get("text") or "", "comment"
        final_content = content.strip() if content else ""
        media_attachments = event.payload.get("media") or event.payload.get("attachments") or []
        media_url = event.payload.get("media_url")
        if media_attachments and isinstance(media_attachments, list):
            first = media_attachments[0]
            if isinstance(first, dict):
                att_p = first.get("payload")
                media_url = media_url or (att_p.get("url") if isinstance(att_p, dict) else first.get("url"))
                media_type = first.get("type") or media_type
        if not final_content and media_url:
            final_content = f"[{media_type.capitalize()} Attachment]" if media_type else "[Photo Attachment]"
        if not final_content and not media_url:
            logger.warning("Empty content in webhook event, skipping", event_id=event.event_id, sender_id=event.sender_id)
            return

        normalized = NormalizedMessage(
            external_id=event.event_id,
            content=final_content,
            sender_id=event.sender_id,
            sender_name=event.sender_name,
            platform=event.channel,
            provider=event.platform,
            media_url=media_url,
            media_type=media_type,
            extra_data=event.raw_data,
            is_from_me=event.payload.get("is_echo", False)
        )

        tenant_db = TenantSession(self.db, event.project_id)
        processor = WebhookProcessor(tenant_db, self.background_tasks)
        context = ServiceContext(service_name="webhook_gateway", project_id=event.project_id, operation="process_event")
        await processor.process_message(context, normalized)

    async def _handle_status_event(self, event: WebhookEvent) -> None:
        """Update outbound Message.status monotonically without triggering AI processing."""
        from app.domains.messages.models import Message

        provider_msg_id = event.payload.get("provider_message_id")
        if not provider_msg_id or not event.project_id:
            return

        fallback = {EventType.MESSAGE_DELIVERED: "delivered", EventType.MESSAGE_READ: "read"}.get(event.event_type, "")
        new_status = str(event.payload.get("status") or fallback).lower()
        if new_status not in ("sent", "delivered", "read", "failed"):
            return

        project_uuid = event.project_id if isinstance(event.project_id, UUID) else UUID(str(event.project_id))
        tenant_db = TenantSession(self.db, project_uuid)
        res = await tenant_db.execute(
            select(Message).where(Message.project_id == project_uuid, Message.external_id == provider_msg_id).with_for_update()
        )
        msgs = res.scalars().all()
        if not isinstance(msgs, (list, tuple)):
            one = res.scalar_one_or_none()
            msgs = [one] if one is not None else []
        if not msgs:
            logger.debug("Message not found for status receipt", provider_message_id=provider_msg_id, project_id=str(project_uuid))
            return
        rank, updated = {"sent": 1, "delivered": 2, "read": 3}, False
        for msg in msgs:
            cur = str(msg.status or "").lower()
            if cur == new_status or (new_status == "failed" and cur in ("delivered", "read")) or (
                new_status in rank and (cur == "failed" or rank[new_status] <= rank.get(cur, 0))
            ):
                continue
            msg.status = new_status
            if new_status == "read":
                msg.is_read = True
            updated = True
        if updated:
            await tenant_db.commit()
