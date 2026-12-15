import os
import hmac
import hashlib
import json
import math
from datetime import datetime
from typing import Dict, Any, Optional, Tuple, List
from fastapi import Request, HTTPException
import structlog

from app.services.webhook_domain import WebhookEvent, EventType
from app.services.telegram_webhook_security import verify_telegram_secret_hash
from app.core.config import settings

logger = structlog.get_logger(__name__)

class BaseAdapter:
    """Base class for all platform adapters."""

    def verify_signature(self, request: Request, body: bytes) -> bool:
        """Verify the webhook signature."""
        return True

    def normalize(self, payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        """Convert raw payload to Unified Event."""
        raise NotImplementedError

    def normalize_events(self, payload: Dict[str, Any]) -> List[WebhookEvent]:
        """Convert raw payload to one or more Unified Events."""
        event = self.normalize(payload)
        return [event] if event is not None else []

class MetaAdapter(BaseAdapter):
    """Adapter for Meta (WhatsApp, Instagram, Facebook)."""

    def verify_signature(self, request: Request, body: bytes) -> bool:
        """Verify Meta HMAC-SHA256 signature with strictly configured secret (no fallback)."""
        configured_secret = getattr(settings, "FACEBOOK_APP_SECRET", None)
        if not configured_secret:
            logger.error("FACEBOOK_APP_SECRET not configured; failing closed on signature verification")
            return False

        secret_str = str(configured_secret).strip().strip('"').strip("'")
        if not secret_str:
            logger.error("FACEBOOK_APP_SECRET is empty; failing closed on signature verification")
            return False

        signature = request.headers.get("X-Hub-Signature-256")
        if not signature:
            logger.warning("Missing X-Hub-Signature-256 header on incoming Meta webhook")
            return False

        if signature.startswith("sha256="):
            signature = signature[7:].strip()

        try:
            expected = hmac.new(secret_str.encode("utf-8"), body, hashlib.sha256).hexdigest()
            if hmac.compare_digest(expected, signature):
                return True
        except Exception as e:
            logger.error("Error computing Meta signature digest", error=str(e))

        logger.warning(
            "Meta signature verification failed",
            received_prefix=signature[:8] + "..." if signature else "none"
        )
        return False

    def normalize(self, payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        # Detect specific channel within Meta
        object_type = payload.get("object")

        if object_type == "whatsapp_business_account":
            return self._normalize_whatsapp(payload)
        elif object_type == "instagram":
            print("DEBUG: Normalizing Instagram payload")
            return self._normalize_instagram(payload)
        elif object_type == "page":
            return self._normalize_facebook(payload)

        print(f"DEBUG: Unknown Meta object type: {object_type}")
        return None

    def normalize_events(self, payload: Dict[str, Any]) -> List[WebhookEvent]:
        """Normalize Meta webhook payloads, preserving multi-item batches across WhatsApp, Instagram, and Facebook."""
        obj = payload.get("object")
        if obj == "whatsapp_business_account":
            return self._normalize_whatsapp_events(payload)
        if obj in ("instagram", "page"):
            events: List[WebhookEvent] = []
            fn = self._normalize_instagram if obj == "instagram" else self._normalize_facebook
            for entry in payload.get("entry") or []:
                if entry.get("messaging"):
                    for msg_item in entry.get("messaging") or []:
                        ev = fn({"object": obj, "entry": [{**entry, "messaging": [msg_item], "changes": []}]})
                        if ev is not None:
                            events.append(ev)
                if entry.get("changes"):
                    for change_item in entry.get("changes") or []:
                        ev = fn({"object": obj, "entry": [{**entry, "changes": [change_item], "messaging": []}]})
                        if ev is not None:
                            events.append(ev)
            return events
        event = self.normalize(payload)
        return [event] if event is not None else []

    def _normalize_whatsapp_events(self, payload: Dict[str, Any]) -> List[WebhookEvent]:
        events: List[WebhookEvent] = []
        for entry in payload.get("entry") or []:
            for change in entry.get("changes") or []:
                value = change.get("value", {})
                contacts = value.get("contacts") or [{}]
                contact = contacts[0] if contacts else {}
                for message in value.get("messages") or []:
                    parsed_ts = self._parse_epoch_timestamp(message.get("timestamp", 0), divisor=1)
                    if parsed_ts is None:
                        continue
                    _, ts_dt = parsed_ts
                    events.append(WebhookEvent(
                        event_id=message.get("id"),
                        event_type=EventType.MESSAGE_CREATED,
                        timestamp=ts_dt,
                        platform="meta",
                        channel="whatsapp",
                        sender_id=message.get("from"),
                        sender_name=contact.get("profile", {}).get("name"),
                        payload={
                            "text": message.get("text", {}).get("body"),
                            "type": message.get("type"),
                            "media": self._extract_media(message),
                            "metadata": value.get("metadata", {})
                        },
                        raw_data=payload
                    ))
                for status_obj in value.get("statuses") or []:
                    ev = self._build_whatsapp_status_event(status_obj, value, payload)
                    if ev is not None:
                        events.append(ev)
        return events

    def _normalize_whatsapp(self, payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        events = self._normalize_whatsapp_events(payload)
        return events[0] if events else None

    def _build_whatsapp_status_event(
        self, status_obj: Dict[str, Any], value: Dict[str, Any], payload: Dict[str, Any]
    ) -> Optional[WebhookEvent]:
        """Normalize a single Meta WhatsApp delivery/read/failed status receipt."""
        provider_msg_id = status_obj.get("id")
        status_val = str(status_obj.get("status") or "").lower()
        if not provider_msg_id or not status_val:
            return None

        event_type_map = {
            "delivered": EventType.MESSAGE_DELIVERED,
            "read": EventType.MESSAGE_READ,
        }
        event_type = event_type_map.get(status_val, EventType.MESSAGE_STATUS_UPDATED)
        try:
            ts = datetime.fromtimestamp(int(status_obj.get("timestamp", 0)))
        except (TypeError, ValueError, OSError):
            ts = datetime.now()

        return WebhookEvent(
            event_id=f"status_{provider_msg_id}_{status_val}",
            event_type=event_type,
            timestamp=ts,
            platform="meta",
            channel="whatsapp",
            sender_id=str(status_obj.get("recipient_id") or ""),
            sender_name=None,
            payload={
                "provider_message_id": provider_msg_id,
                "status": status_val,
                "recipient_id": status_obj.get("recipient_id"),
                "timestamp": status_obj.get("timestamp"),
                "errors": status_obj.get("errors"),
                "metadata": value.get("metadata", {}),
            },
            raw_data=payload,
        )

    def _normalize_whatsapp_status(self, value: Dict[str, Any], payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        """Normalize first Meta WhatsApp status receipt (legacy single-event helper)."""
        statuses = value.get("statuses") or []
        return self._build_whatsapp_status_event(statuses[0], value, payload) if statuses else None

    def _extract_media(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        msg_type = message.get("type")
        if msg_type in ["image", "audio", "video", "document", "sticker"]:
            return message.get(msg_type)
        return None

    def _parse_epoch_timestamp(self, ts_raw: Any, divisor: int = 1) -> Optional[Tuple[int, datetime]]:
        """Parse a non-negative epoch timestamp (seconds or milliseconds) into (ts_int, datetime)."""
        if ts_raw is None or isinstance(ts_raw, bool):
            return None
        if isinstance(ts_raw, int):
            ts_int = ts_raw
        elif isinstance(ts_raw, float):
            if not math.isfinite(ts_raw):
                return None
            ts_int = int(ts_raw)
        elif isinstance(ts_raw, str):
            cleaned = ts_raw.strip()
            if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
                return None
            ts_int = int(cleaned)
        else:
            return None

        if ts_int < 0:
            return None

        try:
            dt = datetime.fromtimestamp(ts_int / divisor)
        except (ValueError, TypeError, OSError, OverflowError):
            return None
        return ts_int, dt

    def _parse_ms_timestamp(self, ts_raw: Any) -> Optional[Tuple[int, datetime]]:
        """Parse a non-negative millisecond epoch timestamp into (ts_int, datetime)."""
        return self._parse_epoch_timestamp(ts_raw, divisor=1000)

    def _normalize_instagram(self, payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        entries = payload.get("entry", [])
        if not entries:
            return None
        entry = entries[0]

        # 1. Check for changes (comments or messages delivered via changes)
        if "changes" in entry and entry["changes"]:
            for change in entry.get("changes", []):
                field = change.get("field")
                value = change.get("value", {})
                if field == "comments":
                    from_user = value.get("from", {})
                    sender_id = from_user.get("id")
                    ig_id = str(entry.get("id") or "")
                    comment_id = str(value.get("id") or "").strip()
                    if not comment_id:
                        return None
                    if sender_id and str(sender_id) == ig_id:
                        print("DEBUG: Skipping Instagram comment from account itself")
                        return None
                    return WebhookEvent(
                        event_id=comment_id,
                        event_type=EventType.COMMENT_CREATED,
                        timestamp=datetime.now(),
                        platform="meta",
                        channel="instagram",
                        sender_id=from_user.get("id"),
                        sender_name=from_user.get("username"),
                        payload={
                            "text": value.get("text"),
                            "is_comment": True,
                            "media_id": value.get("media", {}).get("id")
                        },
                        raw_data=payload
                    )
                elif field == "messages":
                    sender = value.get("sender", {}) or value.get("from", {})
                    recipient = value.get("recipient", {})
                    msg = value.get("message", value)
                    if msg.get("is_echo"):
                        print("DEBUG: Skipping Instagram echo message via changes")
                        return None
                    ig_eid = str(msg.get("mid") or value.get("id") or "").strip()
                    if not ig_eid:
                        return None
                    return WebhookEvent(
                        event_id=ig_eid,
                        event_type=EventType.MESSAGE_CREATED,
                        timestamp=datetime.now(),
                        platform="meta",
                        channel="instagram",
                        sender_id=sender.get("id"),
                        sender_name=sender.get("username"),
                        payload={
                            "text": msg.get("text") or value.get("text"),
                            "media": msg.get("attachments"),
                            "is_echo": False,
                            "page_id": recipient.get("id") or entry.get("id"),
                        },
                        raw_data=payload
                    )

        # 2. Check messaging and standby arrays
        messaging_list = entry.get("messaging", []) or entry.get("standby", [])
        if not messaging_list:
            print(f"DEBUG: No messaging or standby items in Instagram entry: {entry}")
            return None

        messaging = messaging_list[0]
        sender_id = messaging.get("sender", {}).get("id")
        recipient_id = messaging.get("recipient", {}).get("id")
        message = messaging.get("message", {})

        if message.get("is_echo"):
            print("DEBUG: Skipping Instagram echo message (sent by page)")
            return None

        if "delivery" in messaging:
            print("DEBUG: Skipping Instagram delivery notification")
            return None

        if "read" in messaging:
            parsed_ts = self._parse_ms_timestamp(messaging.get("timestamp"))
            if not sender_id or parsed_ts is None:
                return None
            ts_int, ts_dt = parsed_ts
            return WebhookEvent(
                event_id=f"read_{sender_id}_{ts_int}",
                event_type=EventType.MESSAGE_READ,
                timestamp=ts_dt,
                platform="meta",
                channel="instagram",
                sender_id=sender_id,
                sender_name=None,
                payload={"read": True, "page_id": recipient_id or entry.get("id")},
                raw_data=payload
            )

        msg_text = message.get("text")
        msg_mid = str(message.get("mid") or "").strip()
        msg_attachments = message.get("attachments")

        if not msg_mid or (not msg_text and not msg_attachments):
            return None

        parsed_ts = self._parse_ms_timestamp(messaging.get("timestamp"))
        if parsed_ts is None:
            return None
        _, ts_dt = parsed_ts

        return WebhookEvent(
            event_id=msg_mid,
            event_type=EventType.MESSAGE_CREATED,
            timestamp=ts_dt,
            platform="meta",
            channel="instagram",
            sender_id=sender_id,
            sender_name=messaging.get("sender", {}).get("username"),
            payload={
                "text": msg_text,
                "media": msg_attachments,
                "is_echo": message.get("is_echo", False),
                "page_id": recipient_id or entry.get("id"),
            },
            raw_data=payload
        )

    def _normalize_facebook(self, payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        entries = payload.get("entry", [])
        if not entries:
            return None
        entry = entries[0]

        if "changes" in entry and entry.get("changes"):
            change = entry["changes"][0]
            if change.get("field") == "feed" and change.get("value", {}).get("item") == "comment":
                value = change.get("value", {})
                if value.get("verb") and value.get("verb") != "add":
                    return None

                sender_id = value.get("from", {}).get("id")
                page_id = str(entry.get("id") or "")
                comment_id = str(value.get("comment_id") or "").strip()
                if not comment_id:
                    return None
                if sender_id and str(sender_id) == page_id:
                    print("DEBUG: Skipping Facebook comment from page itself")
                    return None

                return WebhookEvent(
                    event_id=comment_id,
                    event_type=EventType.COMMENT_CREATED,
                    timestamp=datetime.now(),
                    platform="meta",
                    channel="facebook",
                    sender_id=sender_id,
                    sender_name=value.get("from", {}).get("name"),
                    payload={
                        "text": value.get("message"),
                        "is_comment": True,
                        "post_id": value.get("post_id"),
                        "page_id": page_id
                    },
                    raw_data=payload
                )
            return None

        messaging_list = entry.get("messaging", [])
        if not messaging_list:
            return None

        messaging = messaging_list[0]

        sender_id = messaging.get("sender", {}).get("id")
        message = messaging.get("message", {})

        # Early echo rejection: skip messages sent BY the page (our own outbound)
        if message.get("is_echo"):
            print(f"DEBUG: Skipping Facebook echo message (sent by page)")
            return None

        if "read" in messaging:
            parsed_ts = self._parse_ms_timestamp(messaging.get("timestamp"))
            if not sender_id or parsed_ts is None:
                return None
            ts_int, ts_dt = parsed_ts
            return WebhookEvent(
                event_id=f"read_{sender_id}_{ts_int}",
                event_type=EventType.MESSAGE_READ,
                timestamp=ts_dt,
                platform="meta",
                channel="facebook",
                sender_id=sender_id,
                sender_name=None,
                payload={"read": True},
                raw_data=payload
            )

        if "delivery" in messaging:
            parsed_ts = self._parse_ms_timestamp(messaging.get("timestamp"))
            if not sender_id or parsed_ts is None:
                return None
            ts_int, ts_dt = parsed_ts
            return WebhookEvent(
                event_id=f"delivery_{sender_id}_{ts_int}",
                event_type=EventType.MESSAGE_DELIVERED,
                timestamp=ts_dt,
                platform="meta",
                channel="facebook",
                sender_id=sender_id,
                sender_name=None,
                payload={"delivery": messaging.get("delivery")},
                raw_data=payload
            )

        fb_mid = str(message.get("mid") or "").strip()
        if not fb_mid or (not message.get("text") and not message.get("attachments")):
            return None

        parsed_ts = self._parse_ms_timestamp(messaging.get("timestamp"))
        if parsed_ts is None:
            return None
        _, ts_dt = parsed_ts

        return WebhookEvent(
            event_id=fb_mid,
            event_type=EventType.MESSAGE_CREATED,
            timestamp=ts_dt,
            platform="meta",
            channel="facebook",
            sender_id=sender_id,
            sender_name=None,
            payload={
                "text": message.get("text"),
                "media": message.get("attachments"),
                "is_echo": message.get("is_echo", False),
                "profile_pic": messaging.get("sender", {}).get("profile_pic"),
                "page_id": entry.get("id"),
            },
            raw_data=payload
        )

class TelegramAdapter(BaseAdapter):
    """Adapter for Telegram."""

    def verify_signature(
        self,
        request: Request,
        body: bytes,
        expected_secret_hash: Optional[str] = None,
    ) -> bool:
        """Verify per-integration Telegram secret token against its stored SHA-256 hash. Always fails closed."""
        if not expected_secret_hash or not str(expected_secret_hash).strip():
            logger.error("Missing expected Telegram webhook secret hash; failing closed on Telegram webhook")
            return False

        token = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if not verify_telegram_secret_hash(token, expected_secret_hash):
            logger.warning("Telegram webhook secret token verification failed")
            return False

        return True

    def normalize(self, payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        message = payload.get("message", {})
        if not message:
            return None

        tg_eid = str(message.get("message_id") or "").strip()
        if not tg_eid:
            return None
        from_user = message.get("from", {})
        chat = message.get("chat", {})

        return WebhookEvent(
            event_id=tg_eid,
            event_type=EventType.MESSAGE_CREATED,
            timestamp=datetime.fromtimestamp(message.get("date", 0)),
            platform="telegram",
            channel="telegram",
            sender_id=str(from_user.get("id")),
            sender_name=f"{from_user.get('first_name', '')} {from_user.get('last_name', '')}".strip(),
            payload={
                "text": message.get("text"),
                "chat_id": str(chat.get("id")),
                "username": from_user.get("username")
            },
            raw_data=payload
        )

class WAGatewayAdapter(BaseAdapter):
    """Adapter for WA Gateway (Self-hosted)."""

    def verify_signature(self, request: Request, body: bytes) -> bool:
        """Verify webhook signature for WA Gateway supporting candidate secrets."""
        import os
        import hmac
        import hashlib
        import time

        signature = request.headers.get("X-WA-Signature")
        timestamp_str = request.headers.get("X-WA-Timestamp")

        secrets_to_try = [
            getattr(settings, "WHATSAPP_GATEWAY_CALLBACK_SECRET", None),
            getattr(settings, "WA_GATEWAY_API_KEY", None),
            getattr(settings, "WHATSAPP_BAILEYS_API_KEY", None),
            os.getenv("WHATSAPP_GATEWAY_CALLBACK_SECRET"),
            os.getenv("INTERNAL_GATEWAY_SECRET"),
        ]
        valid_secrets = [str(s).strip() for s in secrets_to_try if s and str(s).strip()]

        env = (getattr(settings, "ENVIRONMENT", "") or "").lower()
        is_prod = env in ("production", "staging") or getattr(settings, "is_production", False)

        if not valid_secrets:
            logger.error("Missing WA Gateway secret; failing closed")
            return False

        if not signature or not timestamp_str:
            return False

        try:
            timestamp = int(timestamp_str)
            if abs(int(time.time()) - timestamp) > 300:
                return False
        except ValueError:
            return False

        payload_to_sign = f"{timestamp_str}.".encode("utf-8") + body
        for sec in valid_secrets:
            expected = hmac.new(sec.encode("utf-8"), msg=payload_to_sign, digestmod=hashlib.sha256).hexdigest()
            if hmac.compare_digest(expected, signature):
                return True

        return False

    def normalize(self, payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        if payload.get("event") == "connection.update":
            session_id = str(payload.get("session_id") or "").strip()
            if not session_id:
                return None
            meta = payload.get("metadata") or {}
            proj_id = payload.get("project_id") or meta.get("project_id")
            conn_marker = (
                payload.get("event_id")
                or payload.get("id")
                or payload.get("timestamp")
                or payload.get("status")
            )
            if not conn_marker or not str(conn_marker).strip():
                return None
            return WebhookEvent(
                event_id=f"wa_conn_{session_id}_{str(conn_marker).strip()}",
                event_type=EventType.CONNECTION_UPDATED,
                timestamp=datetime.now(),
                platform="wa_gateway",
                channel="whatsapp",
                sender_id="system",
                payload={
                    "session_id": session_id,
                    "status": payload.get("status"),
                    "project_id": proj_id
                },
                raw_data=payload
            )

        from app.services.integrations.whatsapp_baileys import WhatsAppBaileysService
        service = WhatsAppBaileysService()
        parsed = service.parse_webhook(payload)
        
        if parsed and (parsed.get("text") or parsed.get("media_type")):
            wa_mid = str(parsed.get("message_id") or "").strip()
            if not wa_mid:
                return None
            ts = parsed.get("timestamp") or 0
            try:
                event_time = datetime.fromtimestamp(ts) if ts > 1000000000 else datetime.now()
            except Exception:
                event_time = datetime.now()

            return WebhookEvent(
                event_id=wa_mid,
                event_type=EventType.MESSAGE_CREATED,
                timestamp=event_time,
                platform="wa_gateway",
                channel="whatsapp",
                sender_id=parsed.get("from"),
                sender_name=parsed.get("contact", {}).get("name"),
                payload={
                    "text": parsed.get("text"),
                    "media": parsed.get("media_data"),
                    "media_type": parsed.get("media_type"),
                    "session_id": parsed.get("session_id"),
                    "project_id": parsed.get("project_id"),
                    "is_echo": parsed.get("from_me", False)
                },
                raw_data=payload
            )

        # Fallback for flat legacy structure
        data = payload.get("data", payload)
        flat_mid = str(data.get("message_id") or "").strip()
        if not flat_mid or (not data.get("text") and not data.get("media")):
            return None

        return WebhookEvent(
            event_id=flat_mid,
            event_type=EventType.MESSAGE_CREATED,
            timestamp=datetime.now(),
            platform="wa_gateway",
            channel="whatsapp",
            sender_id=data.get("from"),
            sender_name=data.get("pushName"),
            payload={
                "text": data.get("text"),
                "media": data.get("media_data"),
                "session_id": data.get("session_id")
            },
            raw_data=payload
        )

class ShopifyAdapter(BaseAdapter):
    """
    Adapter for Shopify.
    Generic unauthenticated ingress is disabled: Shopify webhooks must be routed
    through store-specific authenticated ingress at /api/v1/catalog/{project_id}/sync/shopify.
    """

    def verify_signature(self, request: Request, body: bytes) -> bool:
        # Generic ingress cannot resolve store-specific secret securely without tenant route scoping.
        # Fail closed unconditionally to eliminate global fallback and unauthenticated bypass.
        logger.warning(
            "Rejected Shopify event on generic webhook gateway. Must use hardened store-scoped ingress.",
            path=str(request.url.path)
        )
        return False

    @staticmethod
    def _validate_webhook_id(webhook_id: Optional[str]) -> Optional[str]:
        """Validate Shopify X-Shopify-Webhook-Id delivery header (non-empty, 1..256 chars, no whitespace/control chars)."""
        if not isinstance(webhook_id, str):
            return None
        candidate = webhook_id.strip()
        if not candidate or len(candidate) > 256:
            return None
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
            return None
        return candidate

    @staticmethod
    def _parse_created_at(created_at: Any) -> datetime:
        """Parse ISO created_at timestamp with safe fallback."""
        if isinstance(created_at, str) and created_at.strip():
            try:
                return datetime.fromisoformat(created_at.strip().replace("Z", "+00:00"))
            except ValueError:
                pass
        return datetime.now()

    def normalize(self, payload: Dict[str, Any], webhook_id: Optional[str] = None) -> Optional[WebhookEvent]:
        # Shopify events are usually determined by the topic header, not payload content
        # But we can infer from keys
        delivery_id = self._validate_webhook_id(webhook_id)
        if not delivery_id:
            return None

        if "order_number" in payload:
            return self._normalize_order(payload, webhook_id=delivery_id)
        elif "first_name" in payload and "last_name" in payload and "orders_count" in payload:
            return self._normalize_customer(payload, webhook_id=delivery_id)

        return None

    def normalize_events(self, payload: Dict[str, Any], webhook_id: Optional[str] = None) -> List[WebhookEvent]:
        """Convert raw Shopify payload to Unified Events using validated delivery identity."""
        event = self.normalize(payload, webhook_id=webhook_id)
        return [event] if event is not None else []

    def _normalize_order(self, payload: Dict[str, Any], webhook_id: Optional[str] = None) -> Optional[WebhookEvent]:
        delivery_id = self._validate_webhook_id(webhook_id)
        if not delivery_id:
            return None
        raw_id = payload.get("id")
        resource_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None
        return WebhookEvent(
            event_id=delivery_id,
            event_type=EventType.ORDER_CREATED, # Simplified assumption
            timestamp=self._parse_created_at(payload.get("created_at")),
            platform="shopify",
            channel="store",
            sender_id=str(payload.get("customer", {}).get("id", "guest")),
            sender_name=f"{payload.get('customer', {}).get('first_name', '')} {payload.get('customer', {}).get('last_name', '')}".strip(),
            payload={
                "resource_id": resource_id,
                "order_id": resource_id,
                "order_number": str(payload.get("order_number")),
                "total_price": payload.get("total_price"),
                "currency": payload.get("currency"),
                "financial_status": payload.get("financial_status"),
                "items": payload.get("line_items", [])
            },
            raw_data=payload
        )

    def _normalize_customer(self, payload: Dict[str, Any], webhook_id: Optional[str] = None) -> Optional[WebhookEvent]:
        delivery_id = self._validate_webhook_id(webhook_id)
        if not delivery_id:
            return None
        raw_id = payload.get("id")
        resource_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None
        return WebhookEvent(
            event_id=delivery_id,
            event_type=EventType.CUSTOMER_CREATED,
            timestamp=self._parse_created_at(payload.get("created_at")),
            platform="shopify",
            channel="store",
            sender_id=resource_id,
            sender_name=f"{payload.get('first_name', '')} {payload.get('last_name', '')}".strip(),
            payload={
                "resource_id": resource_id,
                "email": payload.get("email"),
                "phone": payload.get("phone"),
                "orders_count": payload.get("orders_count")
            },
            raw_data=payload
        )

class TikTokAdapter(BaseAdapter):
    """Adapter for TikTok."""

    def verify_signature(self, request: Request, body: bytes) -> bool:
        """Verify TikTok Shop (Authorization) or TikTok for Developers (TikTok-Signature)."""
        import hashlib
        import hmac
        import time

        dev_hdr = request.headers.get("TikTok-Signature")
        shop_hdr = request.headers.get("Authorization")
        if dev_hdr and shop_hdr:
            return False

        if dev_hdr:
            secret = str(getattr(settings, "TIKTOK_CLIENT_SECRET", None) or "").strip()
            if not secret:
                return False
            parts: dict[str, str] = {}
            for item in str(dev_hdr).split(","):
                if "=" not in item:
                    return False
                k, v = item.split("=", 1)
                k, v = k.strip(), v.strip()
                if k in parts or k not in ("t", "s") or not v:
                    return False
                parts[k] = v
            if "t" not in parts or "s" not in parts or len(parts["s"]) != 64:
                return False
            try:
                ts = int(parts["t"])
                if abs(int(time.time()) - ts) > 300:
                    return False
                bytes.fromhex(parts["s"])
            except ValueError:
                return False
            signed_payload = f"{ts}.".encode("utf-8") + body
            expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected, parts["s"].lower())

        if shop_hdr:
            sig = str(shop_hdr).strip()
            if not sig or sig.lower().startswith("bearer ") or len(sig) != 64:
                return False
            try:
                bytes.fromhex(sig)
            except ValueError:
                return False
            app_key = str(getattr(settings, "TIKTOK_APP_KEY", "") or "").strip()
            secret = str(getattr(settings, "TIKTOK_APP_SECRET", "") or "").strip()
            if not app_key or not secret:
                return False
            expected = hmac.new(secret.encode("utf-8"), app_key.encode("utf-8") + body, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected, sig.lower())

        return False

    def normalize(self, payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        # TikTok Shop Payload Structure
        if payload.get("type") == 14:  # 14 = NEW_MESSAGE event
            data = payload.get("data", {})
            event_id = str(payload.get("tts_notification_id") or data.get("message_id") or "").strip()
            if not event_id:
                return None
            content_str = data.get("content", "{}")
            import json
            try:
                content = json.loads(content_str)
            except Exception:
                content = {"text": content_str}

            return WebhookEvent(
                event_id=event_id,
                event_type=EventType.MESSAGE_CREATED,
                timestamp=datetime.fromtimestamp(data.get("create_time", 0)),
                platform="tiktok",
                channel="tiktok",
                sender_id=data.get("sender_id"),
                sender_name=None,
                payload={
                    "text": content.get("text", ""),
                    "message_type": data.get("message_type", "TEXT"),
                    "shop_id": payload.get("shop_id"),
                },
                raw_data=payload
            )

        # TikTok for Developers (message.receive) has no integration registration or tenant identifier;
        # fail closed explicitly rather than routing unattributed events into tenant AI processing.
        if payload.get("event") == "message.receive":
            logger.warning("Rejected unattributed TikTok for Developers message.receive webhook")
            return None
        return None

class DiscordAdapter(BaseAdapter):
    """Adapter for Discord Interactions."""

    def verify_signature(self, request: Request, body: bytes) -> bool:
        signature = request.headers.get("X-Signature-Ed25519")
        timestamp = request.headers.get("X-Signature-Timestamp")

        if not signature or not timestamp or not settings.DISCORD_PUBLIC_KEY:
            return False

        # Validate timestamp freshness (reject stale > 300s or excessively future > 60s)
        import time
        try:
            ts_int = int(timestamp)
            now = int(time.time())
            if (now - ts_int) > 300 or (ts_int - now) > 60:
                logger.warning("Discord timestamp outside acceptable window", ts=ts_int, now=now)
                return False
        except (ValueError, TypeError):
            return False

        try:
            from nacl.signing import VerifyKey
            from nacl.exceptions import BadSignatureError

            verify_key = VerifyKey(bytes.fromhex(settings.DISCORD_PUBLIC_KEY))
            verify_key.verify(f"{timestamp}{body.decode()}".encode(), bytes.fromhex(signature))
            return True
        except ImportError:
            logger.error("pynacl not installed, cannot verify Discord signature; failing closed")
            return False
        except BadSignatureError:
            return False
        except Exception as e:
            logger.error("Discord verification error", error=str(e))
            return False

    def normalize(self, payload: Dict[str, Any]) -> Optional[WebhookEvent]:
        # Discord Interaction Payload
        t = payload.get("type")

        # 1 = PING (Handled by Gateway/Router usually before this, but if normalized here...)
        if t == 1:
             return None # PING is handled separately

        # 4 = Application Command
        if t == 4 or t == 1:
             # Only if we treat commands as messages...
             pass

        # We are interested in actual messages if possible, but Interactions are usually Commands.
        # If we receive a DM, it might be via Gateway, not webhook.
        # However, if this ADAPTER is used, it assumes we received an Interaction.

        member = payload.get("member", {}).get("user", {}) if "member" in payload else payload.get("user", {})

        data = payload.get("data", {})

        return WebhookEvent(
            event_id=payload.get("id"),
            event_type=EventType.MESSAGE_CREATED,
            timestamp=datetime.now(),
            platform="discord",
            channel="discord",
            sender_id=member.get("id"),
            sender_name=member.get("username"),
            payload={
                "text": f"Command: {data.get('name')}" if data else "Interaction",
                "interaction_token": payload.get("token"),
                "interaction_id": payload.get("id")
            },
            raw_data=payload
        )
