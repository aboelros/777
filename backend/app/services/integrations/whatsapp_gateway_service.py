"""
WhatsApp Gateway Service bridging AIOrchestrator to WhatsAppBaileysService.
"""

import base64
import binascii
from typing import Dict, Any, Optional
from urllib.parse import urlparse
import structlog
from app.services.integrations.whatsapp_baileys import WhatsAppBaileysService

logger = structlog.get_logger(__name__)

_ALLOWED_MEDIA_TYPES = ("image", "video", "audio", "document")
_ALLOWED_MIME_PREFIXES = {
    "image": ("image/",),
    "video": ("video/",),
    "audio": ("audio/",),
    "document": ("application/", "text/"),
}


def _validate_media_source(source: Optional[str], media_type: str) -> str:
    """Validate HTTP(S) URL, data URI MIME/base64, or raw base64 media payload."""
    if media_type not in _ALLOWED_MEDIA_TYPES:
        raise ValueError(f"Unsupported media_type: {media_type}")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Media URL or base64 payload must be a non-empty string")
    cleaned = source.strip()

    if cleaned.startswith(("http://", "https://")):
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("Invalid media URL")
        return cleaned

    if cleaned.startswith("data:"):
        header, sep, b64_data = cleaned.partition(",")
        if not sep or ";base64" not in header.lower() or not b64_data.strip():
            raise ValueError("Malformed base64 data URI")
        mime_type = header[5:].split(";", 1)[0].strip().lower()
        allowed_prefixes = _ALLOWED_MIME_PREFIXES[media_type]
        if not any(mime_type.startswith(prefix) for prefix in allowed_prefixes):
            raise ValueError(f"Invalid MIME type '{mime_type}' for {media_type}")
        try:
            decoded = base64.b64decode(b64_data.strip(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Invalid base64 payload in data URI") from exc
        if not decoded:
            raise ValueError("Empty base64 payload in data URI")
        return cleaned

    try:
        decoded = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Media source must be a valid http(s) URL or base64 payload") from exc
    if not decoded:
        raise ValueError("Empty base64 media payload")
    return cleaned


class WhatsAppGatewayService:
    """Service wrapper for Baileys gateway communication used by AIOrchestrator."""

    def __init__(self, base_url: str = "", api_key: str = "") -> None:
        self.base_url = base_url
        self.api_key = api_key

    @staticmethod
    def normalize_jid(to_number: str) -> str:
        """Ensure recipient is in standard @s.whatsapp.net JID format."""
        if not to_number:
            return ""
        # Strip internal labels or LID formats
        clean = to_number.split("@")[0].lstrip("+").strip()
        # Basic check to avoid invalid numbers
        if not clean.isdigit() or len(clean) < 7:
            return ""
        return f"{clean}@s.whatsapp.net"

    async def send_text_message(
        self,
        session_id: str,
        to: str,
        text: str,
        quoting: Optional[Dict[str, Any]] = None,
        mentions: Optional[Any] = None
    ) -> Dict[str, Any]:
        """Send text message with optional quoting context."""
        service = WhatsAppBaileysService(
            session_id=session_id,
            base_url=self.base_url,
            api_key=self.api_key
        )
        try:
            extra = {}
            if quoting:
                extra["quoting"] = quoting
            if mentions:
                extra["mentions"] = mentions

            res = await service.send_message(
                to=to,
                message=text,
                message_type="text",
                extra=extra if extra else None
            )
            return res
        finally:
            await service.aclose()

    async def send_media(
        self,
        session_id: str,
        to: str,
        media_url_or_base64: str,
        media_type: str = "image",
        caption: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send validated media (image, video, audio, document) via Baileys gateway."""
        if not session_id or not to:
            raise ValueError("session_id and to are required to send media")
        validated_source = _validate_media_source(media_url_or_base64, media_type)

        service = WhatsAppBaileysService(
            session_id=session_id,
            base_url=self.base_url,
            api_key=self.api_key
        )
        try:
            res = await service.send_media(
                to=to,
                media_url=validated_source,
                caption=caption,
                media_type=media_type,
            )
            return res
        except Exception as e:
            logger.error(
                "Failed to send WhatsApp media",
                session_id=session_id,
                to=to,
                media_type=media_type,
                error=str(e),
            )
            raise
        finally:
            await service.aclose()

    async def send_image(
        self,
        session_id: str,
        to: str,
        image_url_or_base64: Optional[str] = None,
        caption: Optional[str] = None,
        *,
        image_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send an image message via Baileys gateway (accepts URL or base64)."""
        source = image_url_or_base64 if image_url_or_base64 is not None else image_url
        return await self.send_media(
            session_id=session_id,
            to=to,
            media_url_or_base64=source or "",
            media_type="image",
            caption=caption,
        )

    async def start_session(self, session_id: str, project_id: Optional[str] = None) -> Dict[str, Any]:
        """Start or retrieve session QR code."""
        service = WhatsAppBaileysService(
            session_id=session_id,
            base_url=self.base_url,
            api_key=self.api_key
        )
        try:
            return await service.start_session(project_id=project_id)
        finally:
            await service.aclose()

    async def logout_session(self, session_id: str) -> Dict[str, Any]:
        """Close session."""
        service = WhatsAppBaileysService(
            session_id=session_id,
            base_url=self.base_url,
            api_key=self.api_key
        )
        try:
            return await service.logout_session()
        finally:
            await service.aclose()
