"""
Webhook Profile Enricher.
Handles profile enrichment and avatar persistence for Meta and social platforms.
"""

from typing import Optional, Dict, Any
from uuid import UUID
from datetime import datetime, timezone
import aiohttp
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.integrations.models import Integration, IntegrationStatus
from app.services.integrations.facebook import FacebookClient
from app.services.file_storage import FileStorageService, PostgresStorageService

logger = structlog.get_logger(__name__)


class WebhookProfileEnricher:
    """Enriches customer profiles with platform-specific avatar and display metadata."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def fetch_meta_profile(self, project_id: UUID, platform: str, sender_id: str) -> Optional[Dict[str, Any]]:
        """Fetch profile from Facebook/Instagram Graph API."""
        try:
            providers = ["facebook", "meta"] if platform == "facebook" else ["instagram", "meta"]
            stmt = select(Integration).where(
                Integration.project_id == project_id,
                Integration.provider.in_(providers),
                Integration.status == IntegrationStatus.CONNECTED
            )
            res = await self.db.execute(stmt)
            integration = res.scalars().first()
            if not integration:
                return None

            client = FacebookClient(integration.config)
            return await client.get_user_profile(sender_id, platform=platform)
        except Exception as e:
            logger.error("Error fetching Meta profile", error=str(e), platform=platform, sender_id=sender_id)
            return None

    async def persist_avatar(self, project_id: UUID, customer_profile_id: UUID, external_url: str) -> Optional[str]:
        """Download remote avatar and save to storage provider."""
        if not external_url or not external_url.startswith("http"):
            return external_url

        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
            }
            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.get(external_url, timeout=10) as resp:
                    if resp.status != 200:
                        return None
                    image_data = await resp.read()
                    content_type = resp.headers.get("Content-Type", "image/jpeg")

            provider = FileStorageService._get_storage_provider()
            if not provider:
                return None

            ext = ".png" if "png" in content_type else (".webp" if "webp" in content_type else ".jpg")
            key = f"avatars/{project_id}/{customer_profile_id}{ext}"

            class MockFile:
                def __init__(self, data, ct):
                    self.data = data
                    self.content_type = ct
                async def read(self): return self.data
                async def seek(self, pos): pass

            stored_key = await provider.upload_image(MockFile(image_data, content_type), key, content_type)
            if not stored_key:
                return None

            if isinstance(provider, PostgresStorageService):
                from app.core.config import settings
                base_url = settings.API_BASE_URL.rstrip('/') if settings.API_BASE_URL else ""
                return f"{base_url}/api/{settings.API_VERSION}/storage/images/{stored_key}"

            if "S3StorageService" in str(type(provider)):
                from app.core.config import settings
                if settings.S3_PUBLIC_DOMAIN:
                    return f"https://{settings.S3_PUBLIC_DOMAIN}/{stored_key}"
                if hasattr(provider, "generate_presigned_url"):
                    return provider.generate_presigned_url(stored_key, expiration=3600 * 24 * 7)

            return None
        except Exception as e:
            logger.error("Failed to persist avatar", error=str(e))
            return None
