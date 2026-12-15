"""Shared transport selection for direct delivery, queued delivery and recovery."""
from contextlib import suppress

import hashlib
import json

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.integrations.whatsapp import WhatsAppService, extract_provider_message_id


class DeliveryUnknown(Exception):
    """Delivery may have occurred. Retain the reservation for reconciliation."""


def uses_gateway(integration):
    config = getattr(integration, "config", None) or {}
    extra = integration.extra_data or {}
    kind = config.get("whatsapp_provider") or extra.get("provider")
    if kind in ("business_api", "whatsapp_cloud", "cloud"):
        return False
    if kind in ("baileys", "whatsapp_baileys", "wa_gateway", "go_whatsapp"):
        return True
    if config.get("phone_number_id") or extra.get("phone_number_id"):
        return False
    return bool(config.get("base_url") or extra.get("base_url") or
                not (config.get("access_token") or extra.get("access_token") or config.get("api_key")))


def transport_identity(integration):
    """Only non-secret routing evidence. Never persist credentials or raw URLs."""
    cfg, extra = integration.config or {}, integration.extra_data or {}
    identity = {"integration_id": str(integration.id), "transport": "cloud"}
    if uses_gateway(integration):
        from app.api.v1.whatsapp_session_helpers import resolve_session_id
        from app.services.whatsapp_gateway_client import resolve_gateway_url
        endpoint = resolve_gateway_url(cfg.get("base_url") or extra.get("base_url"))
        identity.update(transport="gateway", session_id=resolve_session_id(integration),
                        endpoint_hash=hashlib.sha256(endpoint.encode()).hexdigest())
    else:
        identity["phone_number_id"] = str(cfg.get("phone_number_id") or extra.get("phone_number_id") or "")
    return identity


async def pin_transport(db, project_id, message_id, dispatch_id, fence, identity):
    """Commit once before provider I/O. An automatic requeue keeps its original route."""
    if not dispatch_id or not isinstance(identity, dict) or not identity.get("integration_id"):
        return False
    async with AsyncSession(db.bind) as session, session.begin():
        await session.execute(text("SELECT set_config('app.current_project_id', :p, true)"),
                              {"p": str(project_id)})
        result = await session.execute(text("""
            UPDATE public.messages
               SET extra_data = jsonb_set(extra_data, '{whatsapp_attempts}',
                   COALESCE(extra_data->'whatsapp_attempts', '{}'::jsonb)
                   || jsonb_build_object(CAST(:dispatch AS text), CAST(:identity AS jsonb)))
             WHERE id=:mid AND project_id=:pid AND status='sending'
               AND extra_data->>'dispatch_id'=:dispatch
               AND (extra_data->>'fencing_token')::bigint=:fence
               AND (extra_data->>'lease_expires_at')::timestamptz > clock_timestamp()
               AND (extra_data->'whatsapp_attempts'->CAST(:dispatch AS text) IS NULL
                    OR extra_data->'whatsapp_attempts'->CAST(:dispatch AS text) = CAST(:identity AS jsonb))
        """), {"mid": message_id, "pid": project_id, "dispatch": dispatch_id,
               "fence": fence, "identity": json.dumps(identity)})
        return result.rowcount == 1


def whatsapp_client(integration, cfg):
    if uses_gateway(integration):
        from app.api.v1.whatsapp_session_helpers import resolve_session_id
        from app.services.integrations.whatsapp_baileys import WhatsAppBaileysService
        return WhatsAppBaileysService(session_id=resolve_session_id(integration),
                                     base_url=cfg.get("base_url"), api_key=cfg.get("api_key"))
    if not cfg.get("phone_number_id") or not (cfg.get("access_token") or cfg.get("api_key")):
        raise ValueError("Incomplete WhatsApp Cloud configuration")
    return WhatsAppService(cfg)


async def send_queued_whatsapp(integration, claim, project_id, message_id, db):
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.services.whatsapp_gateway_client import build_dispatch_auth_token

    recipient = claim["recipient"]
    to = recipient.get("phone") or recipient.get("id") or recipient.get("customer_id")
    if not to:
        raise ValueError("Missing WhatsApp recipient")
    gateway = uses_gateway(integration)
    options = {}
    if gateway:
        options = dict(dispatch_id=claim["dispatch_id"], fencing_token=claim["fencing_token"])
        options["dispatch_auth"] = build_dispatch_auth_token(
            project_id=project_id, message_id=message_id,
            lease_expires_at_ms=claim["lease_expires_at_ms"], **options)
    if not await pin_transport(db, project_id, message_id, claim["dispatch_id"],
                               claim["fencing_token"], transport_identity(integration)):
        raise DeliveryUnknown("WhatsApp dispatch route uncertain")
    client = whatsapp_client(integration, AIOrchestrator._build_client_config(integration))
    try:
        result = await client.send_message(to=to, message=claim["content"], **options)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if 400 <= code < 500 and code != 408:
            raise ValueError(f"WhatsApp rejected request ({code})") from exc
        raise DeliveryUnknown("WhatsApp delivery uncertain") from exc
    except Exception as exc:
        if str(exc) == "Outbound dispatch halted by global emergency stop":
            raise
        raise DeliveryUnknown("WhatsApp delivery uncertain") from exc
    finally:
        if gateway:
            # A close error cannot change a provider receipt.
            with suppress(Exception):
                await client.aclose()
    if isinstance(result, dict) and result.get("status") == "error":
        if result.get("message") == "global_emergency_stop_active":
            raise ValueError("global_emergency_stop_active")
        raise DeliveryUnknown("WhatsApp delivery uncertain")
    receipt = extract_provider_message_id(result)
    if not receipt:
        raise DeliveryUnknown("WhatsApp receipt uncertain")
    return receipt
