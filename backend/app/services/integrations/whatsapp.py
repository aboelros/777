"""
WhatsApp Business API integration service.
"""

from typing import Dict, Any, Union, Optional
import structlog
import httpx
from app.core.config import settings

logger = structlog.get_logger(__name__)


def extract_provider_message_id(result: Any) -> Optional[str]:
    """Extract outbound message ID from Meta Cloud API or gateway response payloads."""
    if not isinstance(result, dict):
        return None
    for key in ("id", "message_id"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    messages = result.get("messages")
    if isinstance(messages, list) and messages:
        first = messages[0]
        if isinstance(first, dict):
            for key in ("id", "message_id"):
                val = first.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    key_obj = result.get("key")
    if isinstance(key_obj, dict):
        val = key_obj.get("id")
        if isinstance(val, str) and val.strip():
            return val.strip()
    data_obj = result.get("data")
    if isinstance(data_obj, dict):
        return extract_provider_message_id(data_obj)
    return None


class WhatsAppService:
    """Service for WhatsApp Business API integration."""
    
    def __init__(self, business_id: Union[str, Dict[str, Any]], access_token: Optional[str] = None):
        """Initialize WhatsApp service with credentials or config dict."""
        if isinstance(business_id, dict):
            cfg = business_id
            self.business_id = str(cfg.get("phone_number_id") or cfg.get("business_id") or cfg.get("business_account_id") or "")
            self.access_token = str(cfg.get("access_token") or cfg.get("api_key") or "")
        else:
            self.business_id = str(business_id or "")
            self.access_token = str(access_token or "")
        self.api_url = "https://graph.facebook.com/v18.0"
    
    async def send_message(
        self,
        to: str,
        message: str,
        message_type: str = "text"
    ) -> Dict[str, Any]:
        """
        Send a message via WhatsApp.
        
        Args:
            to: Recipient phone number (international format)
            message: Message content
            message_type: Type of message (text, template, etc.)
            
        Returns:
            Response from WhatsApp API
        """
        from app.services.emergency_stop import is_emergency_stop_active
        if await is_emergency_stop_active():
            return {"status": "error", "message": "global_emergency_stop_active"}

        url = f"{self.api_url}/{self.business_id}/messages"
        
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": message_type,
        }
        
        if message_type == "text":
            payload["text"] = {"body": message}
        
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(url, json=payload, headers=headers)
                response.raise_for_status()

                result = response.json()
                if not isinstance(result, dict) or not result:
                    logger.error("Empty or malformed WhatsApp Cloud API response", to=to)
                    raise ValueError("Empty or malformed WhatsApp Cloud API response")

                message_id = extract_provider_message_id(result)
                if not message_id:
                    logger.error("WhatsApp Cloud API response missing message ID", to=to, raw=result)
                    raise ValueError("WhatsApp Cloud API response missing message ID")

                logger.info("WhatsApp message sent", to=to, message_id=message_id)
                return {
                    "id": message_id,
                    "status": "sent",
                    "raw": result,
                }
        except httpx.HTTPError as e:
            logger.error("Failed to send WhatsApp message", error=str(e))
            raise
        except ValueError:
            raise
    
    async def send_template(
        self,
        to: str,
        template_name: str,
        language: str = "en_US",
        components: list = None
    ) -> Dict[str, Any]:
        """
        Send a pre-approved template message.
        
        Args:
            to: Recipient phone number
            template_name: Name of the approved template
            language: Template language code
            components: Template components with parameters
            
        Returns:
            Response from WhatsApp API
        """
        from app.services.emergency_stop import is_emergency_stop_active
        if await is_emergency_stop_active():
            return {"status": "error", "message": "global_emergency_stop_active"}

        url = f"{self.api_url}/{self.business_id}/messages"
        
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language},
            }
        }
        
        if components:
            payload["template"]["components"] = components
        
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(url, json=payload, headers=headers)
                response.raise_for_status()
                
                return response.json()
        except httpx.HTTPError as e:
            logger.error("Failed to send WhatsApp template", error=str(e))
            raise
    
    def parse_webhook(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parse incoming webhook data from WhatsApp.
        
        Args:
            data: Webhook payload
            
        Returns:
            Parsed message data
        """
        try:
            entry = data.get("entry", [{}])[0]
            changes = entry.get("changes", [{}])[0]
            value = changes.get("value", {})
            messages = value.get("messages", [])
            
            if not messages:
                return None
            
            message = messages[0]
            
            return {
                "message_id": message.get("id"),
                "from": message.get("from"),
                "timestamp": message.get("timestamp"),
                "type": message.get("type"),
                "text": message.get("text", {}).get("body") if message.get("type") == "text" else None,
                "contact": value.get("contacts", [{}])[0],
            }
        except (KeyError, IndexError) as e:
            logger.error("Failed to parse WhatsApp webhook", error=str(e))
            return None
    
    async def mark_as_read(self, message_id: str) -> bool:
        """
        Mark a message as read.
        
        Args:
            message_id: WhatsApp message ID
            
        Returns:
            True if successful
        """
        from app.services.emergency_stop import is_emergency_stop_active
        if await is_emergency_stop_active():
            return {"status": "error", "message": "global_emergency_stop_active"}

        url = f"{self.api_url}/{self.business_id}/messages"
        
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
        }
        
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(url, json=payload, headers=headers)
                response.raise_for_status()
                return True
        except httpx.HTTPError as e:
            logger.error("Failed to mark message as read", error=str(e))
            return False
