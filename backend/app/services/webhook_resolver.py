"""Webhook project resolution service with strict multi-tenant deterministic binding."""

from typing import Optional, List, Set
from uuid import UUID
import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant_session import TenantSession
from app.domains.integrations.models import Integration, IntegrationStatus
from app.services.webhook_domain import WebhookEvent

logger = structlog.get_logger(__name__)


def _extract_meta_target_ids(event: WebhookEvent) -> Set[str]:
    raw = (event.raw_data or {}).get("entry", [{}])[0] if isinstance((event.raw_data or {}).get("entry"), list) and (event.raw_data or {}).get("entry") else {}
    payload_ent = event.payload.get("entry", [{}])[0] if isinstance(event.payload.get("entry"), list) and event.payload.get("entry") else {}
    msg_ent = raw.get("messaging", [{}])[0] if isinstance(raw.get("messaging"), list) and raw.get("messaging") else {}
    return {
        str(event.payload.get("page_id") or "").strip(),
        str(raw.get("id") or "").strip(),
        str(payload_ent.get("id") or "").strip(),
        str(msg_ent.get("recipient", {}).get("id") or "").strip(),
    } - {"", "None", "unknown"}


def _canonical_identifiers(event: WebhookEvent) -> List[str]:
    """Extract and canonicalize platform-specific lookup identifiers."""
    if event.platform == "meta":
        if event.channel == "whatsapp":
            pid = str(event.payload.get("metadata", {}).get("phone_number_id") or "").strip()
            return [pid] if pid and pid not in ("None", "unknown") else []
        return sorted(_extract_meta_target_ids(event))
    if event.platform == "wa_gateway":
        sid = str(event.payload.get("session_id") or "").strip()
        return [sid] if sid and sid not in ("None", "unknown") else []
    if event.platform == "telegram":
        tg_hash = str(event.payload.get("telegram_secret_hash") or "").strip().lower()
        return [tg_hash] if len(tg_hash) == 64 else []
    if event.platform == "shopify":
        shop = str(event.payload.get("shop_domain") or "").strip().lower()
        return [shop] if shop and shop not in ("none", "unknown") else []
    if event.platform == "tiktok":
        shop_id = str(event.payload.get("shop_id") or "").strip()
        return [shop_id] if shop_id and shop_id not in ("None", "unknown") else []
    return []


class WebhookProjectResolver:
    """Deterministically maps authenticated incoming webhook events to tenant projects."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def resolve_project(
        self, event: WebhookEvent, explicit_project_id: Optional[UUID] = None
    ) -> Optional[str]:
        if event.platform not in ("meta", "wa_gateway", "telegram", "shopify", "tiktok"):
            logger.warning("No deterministic tenant mapping", platform=event.platform, event_id=event.event_id)
            return None

        resolved_pid = await self._lookup_project_via_fn(event)
        if explicit_project_id is not None:
            if resolved_pid:
                if str(explicit_project_id) != str(resolved_pid):
                    logger.warning("Tenant project mismatch: payload differs from explicit project", explicit=str(explicit_project_id), resolved=resolved_pid)
                    return None
                await self._apply_post_resolution_updates(event, resolved_pid)
                return resolved_pid
            verified_pid = await self._verify_explicit_binding(explicit_project_id, event)
            if verified_pid:
                await self._apply_post_resolution_updates(event, verified_pid)
            return verified_pid

        if resolved_pid:
            await self._apply_post_resolution_updates(event, resolved_pid)
        return resolved_pid

    async def _lookup_project_via_fn(self, event: WebhookEvent) -> Optional[str]:
        """Resolve single active project via narrow SECURITY DEFINER discovery function."""
        identifiers = _canonical_identifiers(event)
        if not identifiers:
            return None
        res = await self.db.execute(
            text("SELECT public.resolve_webhook_project_id(:platform, :channel, :identifiers)"),
            {"platform": event.platform, "channel": event.channel, "identifiers": identifiers},
        )
        pid = res.scalar_one_or_none()
        if not pid:
            return None
        if event.platform == "wa_gateway":
            meta_proj = event.payload.get("project_id")
            if meta_proj and str(pid) != str(meta_proj):
                return None
        return str(pid)

    async def _verify_explicit_binding(self, project_id: UUID, event: WebhookEvent) -> Optional[str]:
        """Verify explicit_project_id owns an exact unique CONNECTED integration matching canonical identifiers."""
        identifiers = set(_canonical_identifiers(event))
        if not identifiers:
            return None
        tenant_db = TenantSession(self.db, project_id)
        providers = [event.channel, event.platform]
        if event.platform == "meta" and event.channel == "instagram":
            providers = ["instagram", "facebook", "meta"]
        elif event.platform == "wa_gateway":
            providers = ["whatsapp"]
        allowed_statuses = (
            [IntegrationStatus.CONNECTED, IntegrationStatus.PENDING]
            if event.platform == "wa_gateway"
            else [IntegrationStatus.CONNECTED]
        )
        q = select(Integration).where(
            Integration.project_id == project_id,
            Integration.provider.in_(providers),
            Integration.status.in_(allowed_statuses),
        )
        result = await tenant_db.execute(q)
        integrations = result.scalars().all()
        if not integrations:
            return None

        matched = 0
        for it in integrations:
            cfg, ext = it.config or {}, it.extra_data or {}
            if event.platform == "telegram":
                import hmac
                stored_hash = str(cfg.get("webhook_secret_hash") or "").strip().lower()
                if len(stored_hash) == 64 and any(hmac.compare_digest(stored_hash, ident) for ident in identifiers):
                    matched += 1
            elif event.platform == "shopify":
                stored_shop = str(cfg.get("shop_domain") or "").strip().lower()
                if stored_shop and stored_shop in identifiers:
                    matched += 1
            elif event.platform == "tiktok":
                stored_ids = {str(cfg.get("shop_id") or "").strip(), str(ext.get("shop_id") or "").strip()} - {"", "None"}
                if identifiers & stored_ids:
                    matched += 1
            elif event.platform == "wa_gateway":
                if any(self._matches_wa_gateway_session(it, sid) for sid in identifiers):
                    matched += 1
            elif event.platform == "meta":
                links = [str(x).strip() for x in (cfg.get("linked_account_ids") or []) if x] + [
                    str(x).strip() for x in (ext.get("linked_account_ids") or []) if x
                ]
                stored = {
                    str(cfg.get("page_id") or "").strip(),
                    str(ext.get("page_id") or "").strip(),
                    str(cfg.get("phone_number_id") or "").strip(),
                    str(ext.get("phone_number_id") or "").strip(),
                    str(cfg.get("instagram_business_account_id") or "").strip(),
                    str(ext.get("instagram_business_account_id") or "").strip(),
                    *links,
                } - {"", "None"}
                if identifiers & stored:
                    matched += 1
        return str(project_id) if matched == 1 else None

    @staticmethod
    def _matches_wa_gateway_session(integration: Integration, session_id: str) -> bool:
        ext, cfg = integration.extra_data or {}, integration.config or {}
        stored_sess = str(ext.get("session_id") or cfg.get("session_id") or integration.id).strip()
        is_baileys = (
            ext.get("provider") in ("wa_gateway", "baileys", "go_whatsapp")
            or cfg.get("whatsapp_provider") in ("wa_gateway", "baileys", "go_whatsapp")
        )
        return is_baileys and stored_sess == session_id

    async def _apply_post_resolution_updates(self, event: WebhookEvent, project_id: str) -> None:
        if event.platform == "wa_gateway" and event.payload.get("status") == "connected":
            await self.mark_wa_gateway_connected(event, project_id)

    async def mark_wa_gateway_connected(self, event: WebhookEvent, project_id: str) -> None:
        """Persist CONNECTED status for a resolved WA-Gateway integration."""
        session_id = str(event.payload.get("session_id") or "").strip()
        if not session_id:
            return
        tenant_db = TenantSession(self.db, project_id)
        q = select(Integration).where(
            Integration.project_id == UUID(str(project_id)),
            Integration.provider == "whatsapp",
            Integration.status.in_([IntegrationStatus.CONNECTED, IntegrationStatus.PENDING]),
        )
        res = await tenant_db.execute(q)
        updated = False
        for it in res.scalars().all():
            if self._matches_wa_gateway_session(it, session_id):
                ext = dict(it.extra_data or {})
                it.status = IntegrationStatus.CONNECTED
                ext["qr_url"] = None
                ext["last_status"] = "connected"
                it.extra_data = ext
                updated = True
        if updated:
            await tenant_db.commit()
