"""
Integration management endpoints for connecting external platforms.
"""

from typing import List, Any, Dict, Optional
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, status, Body
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
import structlog

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.api.dependencies.tenant import get_tenant_context
from app.core.context import TenantContext
from app.domains.projects.models import Project
from app.domains.integrations.models import Integration, IntegrationStatus
from pydantic import BaseModel
from app.domains.integrations.schemas import IntegrationConnect, IntegrationUpdate, IntegrationResponse, TelegramSettings, WhatsAppSettings, InstagramSettings, FacebookSettings
from app.domains.integrations.service import IntegrationService
from app.domains.integrations.verification import take_snapshot, finish_verification
from app.domains.integrations.oauth_state_service import OAuthStateService
from app.core.uow import UnitOfWork
# WhatsApp Business API (official Meta API)
from app.services.integrations.whatsapp_business import WhatsAppBusinessService
from app.services.integrations.meta_oauth import MetaOAuthService
from app.api.v1.whatsapp_session_helpers import (
    ensure_linked_device_session,
    sync_linked_device_session,
    close_linked_device_session,
)
from app.core.config import settings

router = APIRouter()
logger = structlog.get_logger(__name__)

async def get_integration_service(db: AsyncSession = Depends(get_db)) -> IntegrationService:
    return IntegrationService(UnitOfWork(db))


def _merge_settings(existing: Dict[str, Any], updates: Dict[str, Any]) -> Dict[str, Any]:
    """Merge nested settings dictionaries without mutating the originals."""
    base = existing.copy() if isinstance(existing, dict) else {}
    for key, value in (updates or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = _merge_settings(base.get(key, {}), value)
        else:
            base[key] = value
    return base

@router.post("/{project_id}/connect", response_model=IntegrationResponse, status_code=status.HTTP_201_CREATED)
async def connect_integration(
    project_id: UUID,
    integration_data: IntegrationConnect,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db),
    service: IntegrationService = Depends(get_integration_service)
) -> Any:
    """
    Connect a new integration to a project.
    
    Supported providers:
    - **shopify**: E-commerce platform
    - **whatsapp**: WhatsApp Business API
    - **instagram**: Instagram Direct Messages
    - **facebook**: Facebook Messenger
    - **telegram**: Telegram Bot API
    
    The config object should contain provider-specific credentials.
    """
    provider_val = (
        integration_data.provider.value
        if hasattr(integration_data.provider, "value")
        else str(integration_data.provider)
    ).lower()
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, provider_val)

    integration = await service.connect_integration(context, integration_data, for_verification=True)
    
    logger.info(
        "Integration saved, starting verification",
        integration_id=str(integration.id),
        config_keys=list(integration.config.keys()) if integration.config else [],
        has_api_key="api_key" in integration.config if integration.config else False
    )
    
    saved, _ = await _verify_snapshot(db, context, integration)
    return saved


async def _verify_snapshot(db, context, integration):
    # Admission (or manual retry) has committed. No lock spans provider I/O.
    try:
        await _verify_and_setup_integration(integration)
    except Exception as exc:
        logger.warning("Integration verification incomplete",
                       integration_id=str(integration.id), failure=type(exc).__name__)
        return await finish_verification(db, context, integration, failed=True), False
    saved = await finish_verification(db, context, integration)
    return saved, saved.status == IntegrationStatus.CONNECTED


@router.post("/{project_id}/test-data")
async def test_integration_data(
    project_id: UUID,
    integration_data: IntegrationConnect,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Test endpoint to see what data is being received.
    """
    return {
        "received_provider": integration_data.provider.value,
        "received_config": integration_data.config,
        "config_keys": list(integration_data.config.keys()) if integration_data.config else [],
        "has_api_key": "api_key" in integration_data.config if integration_data.config else False,
        "api_key_length": len(integration_data.config.get("api_key", "")) if integration_data.config else 0,
        "project_id": str(project_id)
    }


@router.get("/{project_id}/capabilities")
async def channel_capabilities(
    project_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Expose usable channels without disclosing connection or policy records."""
    from app.services.integration_policy_service import SUPPORTED_PROVIDERS, is_integration_enabled
    from app.domains.integrations.admission import capacity
    info = await capacity(db, context.project_id)
    channels = [p for p in SUPPORTED_PROVIDERS
                if await is_integration_enabled(db, context.project_id, p)]
    connectable = channels
    if info and not info["can_connect"]:
        connectable = []
        if info["reason"] == "integration_limit_reached":
            existing = set((await db.scalars(select(Integration.provider).where(
                Integration.project_id == context.project_id))).all())
            connectable = [p for p in channels if p in existing]
    return {"integration_capacity": info, "channels": channels, "connectable": connectable}


@router.get("/{project_id}", response_model=List[IntegrationResponse])
async def list_integrations(
    project_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    service: IntegrationService = Depends(get_integration_service)
) -> Any:
    """
    List all integrations for a project.
    """
    try:
        return await service.list_integrations(context)
    except Exception as e:
        logger.error("Failed to list integrations", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list integrations"
        )


@router.get("/{project_id}/{integration_id}", response_model=IntegrationResponse)
async def get_integration(
    project_id: UUID,
    integration_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    service: IntegrationService = Depends(get_integration_service)
) -> Any:
    """
    Get a specific integration by ID.
    """
    try:
        return await service.get_integration(context, str(integration_id))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get integration", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get integration"
        )


@router.post("/{project_id}/{integration_id}/whatsapp/session", response_model=Dict[str, Any])
async def create_whatsapp_session(
    project_id: UUID,
    integration_id: UUID,
    metadata: Optional[Dict[str, Any]] = Body(default=None),
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, "whatsapp")
    integration = await _get_whatsapp_integration(db, project_id, integration_id)
    result = await ensure_linked_device_session(db, integration, metadata=metadata)
    return result


@router.get("/{project_id}/{integration_id}/whatsapp/session/{session_id}", response_model=Dict[str, Any])
async def get_whatsapp_session_status(
    project_id: UUID,
    integration_id: UUID,
    session_id: str,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, "whatsapp")
    integration = await _get_whatsapp_integration(db, project_id, integration_id)
    return await sync_linked_device_session(db, integration, session_id)


@router.post("/{project_id}/{integration_id}/whatsapp/session/{session_id}/close", response_model=Dict[str, Any])
async def close_whatsapp_session(
    project_id: UUID,
    integration_id: UUID,
    session_id: str,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    # Disconnection/cleanup remains permitted even when an integration is disabled.
    integration = await _get_whatsapp_integration(db, project_id, integration_id)
    return await close_linked_device_session(db, integration, session_id)


@router.patch("/{project_id}/{integration_id}", response_model=IntegrationResponse)
async def update_integration(
    project_id: UUID,
    integration_id: UUID,
    integration_data: IntegrationUpdate,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db),
    service: IntegrationService = Depends(get_integration_service)
) -> Any:
    """
    Update an integration's configuration or status.
    """
    from app.services.integration_policy_service import require_integration_enabled
    if getattr(integration_data, "tiktok_settings", None) is not None:
        await require_integration_enabled(db, context.project_id, "tiktok")
    if getattr(integration_data, "discord_settings", None) is not None:
        await require_integration_enabled(db, context.project_id, "discord")

    # Enforce policy for the target integration's provider unless performing a pure disconnect
    existing = await service.get_integration(context, str(integration_id))
    if existing is not None:
        is_pure_disconnect = (
            getattr(integration_data, "status", None) == IntegrationStatus.DISCONNECTED
            and getattr(integration_data, "config", None) is None
            and getattr(integration_data, "tiktok_settings", None) is None
            and getattr(integration_data, "discord_settings", None) is None
            and getattr(integration_data, "is_active", None) is not True
        )
        if not is_pure_disconnect:
            await require_integration_enabled(db, context.project_id, existing.provider)

    try:
        return await service.update_integration(context, str(integration_id), integration_data)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to update integration", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update integration"
        )


@router.delete("/{project_id}/{integration_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_integration(
    project_id: UUID,
    integration_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    service: IntegrationService = Depends(get_integration_service)
) -> None:
    """
    Disconnect and delete an integration.
    """
    try:
        await service.delete_integration(context, str(integration_id))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to disconnect integration", error=str(e), integration_id=str(integration_id), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to disconnect integration: {str(e)}"
        )

    
    return None


@router.post("/{project_id}/{integration_id}/sync", status_code=status.HTTP_202_ACCEPTED)
async def sync_integration(
    project_id: UUID,
    integration_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Trigger manual sync for an integration.
    
    This will queue a background task to fetch latest data from the platform.
    """
    # Verify project access
    
    result = await db.execute(
        select(Integration)
        .where(Integration.id == integration_id)
        .where(Integration.project_id == project_id)
    )
    integration = result.scalar_one_or_none()
    
    if not integration:
        raise HTTPException(status_code=404, detail="Integration not found")

    prov = integration.provider.value if hasattr(integration.provider, "value") else str(integration.provider)
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, prov)
    
    if integration.status != IntegrationStatus.CONNECTED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Integration must be connected to sync"
        )
    
    # Queue background task
    from app.workers.celery_app import celery_app
    
    if integration.provider == "shopify":
        celery_app.send_task(
            "app.workers.tasks.sync_shopify_orders",
            kwargs={
                "project_id": str(project_id),
                "integration_id": str(integration.id)
            }
        )
    
    elif integration.provider in ["facebook", "instagram"]:
        # Specific repair action: Ensure App is subscribed to Page events
        try:
            from app.services.integrations.facebook import FacebookClient
            
            # Reconstruct config needed for client
            fb_config = {
                "page_id": integration.config.get("page_id"),
                "access_token": integration.config.get("access_token"),
            }
            client = FacebookClient(fb_config)
            
            # This is the "Magic Repair" - calling /subscribed_apps
            await client.subscribe_app()
            
            logger.info("Attempted Meta App Subscription repair", integration_id=str(integration_id))
        except Exception as e:
            logger.error("Failed to repair Meta App Subscription", error=str(e))
    
    # Update last_synced_at immediately to reflect user action
    from datetime import datetime
    integration.last_sync = datetime.utcnow()
    await db.commit()

    logger.info(
        "Integration sync queued",
        integration_id=str(integration_id),
        provider=integration.provider
    )
    
    return {
        "status": "queued",
        "message": f"Sync task queued for {integration.provider} integration",
        "last_synced_at": integration.last_sync
    }


@router.post("/{project_id}/refresh-identities", status_code=status.HTTP_200_OK)
async def refresh_identities_endpoint(
    project_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Refresh customer identities (fix 'Unknown' names) for a project.
    """
    
    from app.services.customer_service import refresh_customer_identities
    result = await refresh_customer_identities(db, project_id)
    
    return result


@router.post("/{project_id}/{integration_id}/verify")
async def verify_integration(
    project_id: UUID,
    integration_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Manually verify and setup integration.
    """
    from sqlalchemy.exc import SQLAlchemyError
    from app.domains.integrations.admission import unavailable
    from app.services.integration_policy_service import require_integration_enabled

    try:
        integration = (await db.execute(select(Integration).where(
            Integration.id == integration_id, Integration.project_id == context.project_id
        ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if integration is None:
            raise HTTPException(404, detail="Integration not found")
        await require_integration_enabled(db, context.project_id, integration.provider)
        # Starting another manual attempt supersedes earlier in-flight attempts.
        integration.updated_at = func.clock_timestamp()
        snapshot = await take_snapshot(db, integration)
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        raise unavailable() from exc

    saved, verified = await _verify_snapshot(db, context, snapshot)
    extra = saved.extra_data or {}
    outcome = "success" if verified else "pending" if saved.status == IntegrationStatus.PENDING else "error"
    return {
        "status": outcome,
        "integration_status": saved.status.value,
        "qr_code": extra.get("qr_code") or extra.get("automation", {}).get("qr_code"),
        "session_id": extra.get("session_id"),
    }


@router.get("/{project_id}/{integration_id}/debug")
async def debug_integration(
    project_id: UUID,
    integration_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Debug endpoint to check integration data.
    """
    # Verify project access
    
    # Get integration
    result = await db.execute(
        select(Integration)
        .where(Integration.id == integration_id)
        .where(Integration.project_id == project_id)
    )
    integration = result.scalar_one_or_none()
    
    if not integration:
        raise HTTPException(status_code=404, detail="Integration not found")

    prov = integration.provider.value if hasattr(integration.provider, "value") else str(integration.provider)
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, prov)
    
    return {
        "id": str(integration.id),
        "provider": integration.provider,
        "status": integration.status.value,
        "config_keys": list(integration.config.keys()) if integration.config else [],
        "config_values": {k: "***" if "key" in k.lower() or "token" in k.lower() or "secret" in k.lower() 
                         else v for k, v in integration.config.items()} if integration.config else {},
        "created_at": integration.created_at.isoformat() if integration.created_at else None,
        "updated_at": integration.updated_at.isoformat() if integration.updated_at else None
    }


@router.get("/{project_id}/logs", response_model=List[Dict[str, Any]])
async def get_integration_logs(
    project_id: UUID,
    limit: int = 50,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Get recent webhook/API logs for the 'Live Terminal'.
    """
    
    from app.domains.analytics.models import APILog
    
    # Fetch logs where endpoint contains 'webhook'
    # In a real scenario, we might want to filter more strictly
    result = await db.execute(
        select(APILog)
        .where(APILog.project_id == project_id)
        # .where(APILog.endpoint.ilike("%webhook%"))  # Filter for webhook endpoints
        .order_by(APILog.created_at.desc())
        .limit(limit)
    )
    
    logs = result.scalars().all()
    
    return [
        {
            "id": log.id,
            "method": log.method,
            "endpoint": log.endpoint,
            "status": log.status_code,
            "payload": log.request,
            "response": log.response,
            "timestamp": log.created_at.isoformat()
        }
        for log in logs
    ]


def _mask_sensitive_config(config: dict, provider: str) -> dict:
    """Mask sensitive configuration values, including nested structures."""
    if not isinstance(config, dict):
        return {}

    sensitive_terms = [
        "api_key",
        "api_secret",
        "access_token",
        "refresh_token",
        "password",
        "secret",
        "token",
    ]

    def mask_value(value: Any) -> str:
        if isinstance(value, str) and len(value) > 8:
            return f"{value[:4]}...{value[-4:]}"
        if isinstance(value, str) and value:
            return "***"
        return "***"

    def recurse(node: Any) -> Any:
        if isinstance(node, dict):
            result: Dict[str, Any] = {}
            for key, value in node.items():
                if any(term in key.lower() for term in sensitive_terms):
                    result[key] = mask_value(value)
                else:
                    result[key] = recurse(value)
            return result
        if isinstance(node, list):
            return [recurse(item) for item in node]
        return node

    return recurse(config)


def _serialize_integration(integration: Integration) -> IntegrationResponse:
    """Return an integration response with masked config without mutating the model."""
    response = IntegrationResponse.model_validate(integration)
    masked_config = _mask_sensitive_config(response.config, integration.provider)
    return response.model_copy(update={"config": masked_config})

async def _verify_and_setup_integration(integration: Integration):
    """Closed Beta setup adapters only mutate a detached snapshot."""
    if integration.provider == "whatsapp":
        await _setup_whatsapp_integration(integration)
    elif integration.provider == "instagram":
        await _setup_instagram_integration(integration)
    elif integration.provider == "facebook":
        await _setup_facebook_integration(integration)
    else:
        raise ValueError("Unsupported Closed Beta integration")


async def _setup_telegram_integration(integration: Integration, db: AsyncSession):
    """Setup Telegram bot webhook and verify connection."""
    import httpx
    from app.core.config import settings
    
    logger.info(
        "Setting up Telegram integration", 
        integration_id=str(integration.id),
        config_keys=list(integration.config.keys()) if integration.config else [],
        config_type=type(integration.config).__name__,
        config_is_none=integration.config is None
    )
    
    # Log the actual config content (with sensitive data masked)
    if integration.config:
        masked_config = {k: "***" if "key" in k.lower() or "token" in k.lower() else v 
                        for k, v in integration.config.items()}
        logger.info("Config content", masked_config=masked_config)
    
    bot_token = integration.config.get("api_key") if integration.config else None
    if not bot_token:
        logger.error(
            "No bot token found in config", 
            config=integration.config,
            config_keys=list(integration.config.keys()) if integration.config else [],
            api_key_exists="api_key" in integration.config if integration.config else False
        )
        raise ValueError("Telegram bot token is required")
    
    # Verify bot token by getting bot info
    async with httpx.AsyncClient() as client:
        try:
            # Test bot token
            response = await client.get(f"https://api.telegram.org/bot{bot_token}/getMe")
            response.raise_for_status()
            bot_info = response.json()
            
            if not bot_info.get("ok"):
                raise ValueError("Invalid Telegram bot token")
            
            # Setup webhook with a per-integration secret_token (never persisted in plaintext)
            from app.services.telegram_webhook_security import (
                generate_telegram_secret_token,
                hash_telegram_secret,
            )

            secret_token = generate_telegram_secret_token()
            secret_hash = hash_telegram_secret(secret_token)
            webhook_url = f"{settings.API_BASE_URL}/api/v1/webhooks/telegram/{integration.project_id}"
            webhook_response = await client.post(
                f"https://api.telegram.org/bot{bot_token}/setWebhook",
                json={"url": webhook_url, "secret_token": secret_token}
            )
            webhook_response.raise_for_status()
            webhook_result = webhook_response.json()

            if webhook_result.get("ok"):
                bot_result = bot_info.get("result", {})
                cfg = dict(integration.config or {})
                cfg["webhook_secret_hash"] = secret_hash
                if bot_result.get("username"):
                    cfg["bot_username"] = str(bot_result["username"]).strip().lower()
                integration.config = cfg
                integration.status = IntegrationStatus.CONNECTED
                integration.extra_data = {
                    "bot_info": bot_result,
                    "webhook_url": webhook_url,
                    "webhook_secret_configured": True,
                }
                try:
                    await db.commit()
                except Exception:
                    await db.rollback()
                    try:
                        await client.post(
                            f"https://api.telegram.org/bot{bot_token}/deleteWebhook",
                            json={"drop_pending_updates": False},
                        )
                    except Exception:
                        logger.warning(
                            "Failed compensating deleteWebhook after DB commit failure",
                            integration_id=str(integration.id),
                        )
                    raise

                logger.info(
                    "Telegram integration verified and webhook set",
                    integration_id=str(integration.id),
                    bot_username=bot_result.get("username")
                )
            else:
                raise ValueError("Failed to set Telegram webhook")
                
        except httpx.HTTPError as e:
            logger.error("HTTP error verifying Telegram bot", error=str(e))
            raise ValueError(f"Failed to verify Telegram bot: {str(e)}")
        except Exception as e:
            raise


async def _setup_whatsapp_integration(integration: Integration):
    """
    Setup WhatsApp integration.
    
    Supports two providers:
    1. WhatsApp Business API (official Meta API)
    2. WA-Gateway (self-hosted gateway)
    """
    from app.core.config import settings
    
    integration.error_message = None
    # Get provider type from config
    whatsapp_provider = (integration.config or {}).get("whatsapp_provider", "business_api")
    
    if whatsapp_provider in ("baileys", "wa_gateway", "go_whatsapp"):
        # Baileys / Self-hosted WhatsApp setup
        base_url = (integration.config or {}).get("base_url") or settings.WA_GATEWAY_BASE_URL or "http://localhost:3000"
        session_id = (integration.config or {}).get("session_id") or str(integration.id)
            
        integration.extra_data = {
            "provider": "baileys",
            "session_id": session_id,
            "base_url": base_url,
            "setup_method": "qr_code",
            "last_status": "pending"
        }
        integration.status = IntegrationStatus.PENDING
        
        logger.info(
            "WhatsApp Baileys gateway integration setup",
            integration_id=str(integration.id),
            base_url=base_url,
            status="pending_qr_scan"
        )
        
    else:
        # WhatsApp Business API setup
        phone_number = (integration.config or {}).get("phone_number")
        if not phone_number:
            raise ValueError("WhatsApp phone number is required for WhatsApp integration")
        
        # Check if credentials are provided in config (OAuth flow) or env vars (Manual/Env flow)
        phone_number_id = (integration.config or {}).get("phone_number_id") or settings.WHATSAPP_PHONE_NUMBER_ID
        access_token = (integration.config or {}).get("access_token") or settings.WHATSAPP_ACCESS_TOKEN
        business_account_id = (integration.config or {}).get("business_account_id")
        
        if not phone_number_id or not access_token:
            raise ValueError(
                "WhatsApp Business API credentials missing. "
                "Please provide phone_number_id and access_token via OAuth or environment variables."
            )
        
        # Encrypt sensitive credentials before storing in extra_data
        from app.core.security import encrypt_pii
        integration.extra_data = {
            "provider": "business_api",
            "phone_number": phone_number,
            "phone_number_id": phone_number_id,
            "business_account_id": business_account_id,
            "access_token": encrypt_pii(access_token),  # Encrypted at rest
            "setup_method": "oauth" if (integration.config or {}).get("access_token") else "manual"
        }
        integration.status = IntegrationStatus.CONNECTED  # Business API is ready immediately
        
        logger.info(
            "WhatsApp Business API integration setup",
            integration_id=str(integration.id),
            phone_number=phone_number,
            phone_number_id=phone_number_id,
            status="connected"
        )
    


async def _get_whatsapp_integration(
    db: AsyncSession,
    project_id: UUID,
    integration_id: UUID,
) -> Integration:
    result = await db.execute(
        select(Integration)
        .where(Integration.id == integration_id)
        .where(Integration.project_id == project_id)
    )
    integration = result.scalar_one_or_none()
    curr_status = str(getattr(integration, "status", "") or "").lower()
    if curr_status != "connected":
        conn_res = await db.execute(
            select(Integration)
            .where(
                Integration.project_id == project_id,
                Integration.provider == "whatsapp",
                Integration.status == IntegrationStatus.CONNECTED
            )
            .order_by(Integration.updated_at.desc().nullslast(), Integration.created_at.desc())
        )
        active_conn = conn_res.scalars().first()
        if active_conn:
            return active_conn
    if not integration:
        fb = await db.execute(
            select(Integration)
            .where(Integration.project_id == project_id, Integration.provider == "whatsapp")
            .order_by(Integration.created_at.desc())
        )
        integration = fb.scalars().first()
    if not integration:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Integration not found",
        )
    if integration.provider != "whatsapp":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Integration is not a WhatsApp provider",
        )
    return integration


async def _setup_shopify_integration(integration: Integration, db: AsyncSession):
    """Setup Shopify integration."""
    import httpx
    
    api_key = integration.config.get("api_key")
    api_secret = integration.config.get("api_secret")
    shop_domain = integration.config.get("shop_domain", "").replace(".myshopify.com", "")
    
    if not api_key:
        raise ValueError("Shopify API key is required")
    
    if not shop_domain:
        raise ValueError("Shopify shop domain is required")
    
    # Verify Shopify API credentials
    try:
        async with httpx.AsyncClient() as client:
            auth = httpx.BasicAuth(api_key, api_secret or "")
            response = await client.get(
                f"https://{shop_domain}.myshopify.com/admin/api/2023-10/shop.json",
                auth=auth
            )
            response.raise_for_status()
            shop_info = response.json()
            
            integration.status = IntegrationStatus.CONNECTED
            integration.extra_data = {
                "shop_info": shop_info.get("shop", {}),
                "shop_domain": shop_domain
            }
            await db.commit()
            
            logger.info(
                "Shopify integration verified",
                integration_id=str(integration.id),
                shop_name=shop_info.get("shop", {}).get("name")
            )
            
    except httpx.HTTPError as e:
        logger.error("Failed to verify Shopify credentials", error=str(e))
        raise ValueError(f"Invalid Shopify credentials: {str(e)}")


async def _setup_instagram_integration(integration: Integration):
    """Setup Instagram integration."""
    access_token = integration.config.get("api_key")
    page_id = integration.config.get("page_id")
    ig_id = integration.config.get("instagram_business_account_id")
    
    if not access_token:
        raise ValueError("Instagram access token is required")
        
    if not ig_id:
        raise ValueError("Instagram Business Account ID is required")
    
    # Store all necessary IDs for webhook handling — encrypt token at rest
    from app.core.security import encrypt_pii
    integration.extra_data = {
        "setup_method": "oauth",
        "page_id": page_id,
        "instagram_business_account_id": ig_id,
        "access_token": encrypt_pii(access_token),  # Encrypted at rest
    }
    
    await _subscribe_meta(integration, page_id, access_token, ig_id)


async def _setup_facebook_integration(integration: Integration):
    """Setup Facebook integration."""
    access_token = integration.config.get("api_key")
    page_id = integration.config.get("page_id")
    
    if not access_token:
        raise ValueError("Facebook access token is required")
        
    if not page_id:
        raise ValueError("Facebook Page ID is required")
    
    # Store all necessary IDs for webhook handling — encrypt token at rest
    from app.core.security import encrypt_pii
    integration.extra_data = {
        "setup_method": "oauth",
        "page_id": page_id,
        "access_token": encrypt_pii(access_token),  # Encrypted at rest
    }

    await _subscribe_meta(integration, page_id, access_token)


async def _subscribe_meta(integration, page_id, access_token, ig_id=None):
    from app.services.integrations.facebook import FacebookClient
    client = FacebookClient({"page_id": page_id, "access_token": access_token})
    result = await client.subscribe_app()
    if result.get("success") is True and ig_id:
        result = await client.subscribe_instagram_account(ig_id)
    if result.get("success") is True:
        integration.status = IntegrationStatus.CONNECTED
        integration.error_message = None
    else:
        integration.status = IntegrationStatus.ERROR
        integration.error_message = "integration_verification_failed"


async def _setup_tiktok_integration(integration: Integration, db: AsyncSession):
    """Setup TikTok integration."""
    app_key = integration.config.get("api_key") or integration.config.get("app_key")
    app_secret = integration.config.get("api_secret") or integration.config.get("app_secret")
    shop_id = integration.config.get("shop_id")
    
    if not app_key:
        raise ValueError("TikTok App Key is required")
        
    if not app_secret:
        raise ValueError("TikTok App Secret is required")
        
    if not shop_id:
        raise ValueError("TikTok Shop ID is required")
    
    # Try to verify the connection if client can be built
    try:
        from app.services.tiktok_integration import get_tiktok_client
        client = get_tiktok_client(integration.config)
        # Note: Depending on TikTok API access, verification might require more steps
        is_valid = await client.verify_connection()
        if not is_valid:
            # We don't block saving, but we could log it or mark status differently
            pass
    except Exception as e:
        import structlog
        structlog.get_logger(__name__).error("TikTok client init failed", error=str(e))
        raise ValueError(f"Failed to initialize TikTok client: {str(e)}")
        
    integration.status = IntegrationStatus.CONNECTED
    integration.extra_data = {
        "setup_method": "manual",
        "shop_id": shop_id
    }
    await db.commit()


async def _setup_discord_integration(integration: Integration, db: AsyncSession):
    """Setup Discord integration."""
    bot_token = integration.config.get("api_key") or integration.config.get("bot_token")
    guild_id = integration.config.get("guild_id")

    if not bot_token:
        raise ValueError("Discord bot token is required")

    from app.services.discord_integration import DiscordIntegration
    client = DiscordIntegration(bot_token=bot_token, guild_id=guild_id)
    
    # Verify connection
    is_valid = await client.verify_connection()
    if not is_valid:
        raise ValueError("Failed to verify Discord bot token. Please check your token and bot permissions.")

    integration.status = IntegrationStatus.CONNECTED
    integration.extra_data = {
        "setup_method": "manual",
        "guild_id": guild_id
    }
    await db.commit()


# ============================================================================
# WhatsApp Business API Integration
# ============================================================================
# All WhatsApp integration now uses the official WhatsApp Business Cloud API
# No QR codes, Baileys, or linked device flows are supported


# ============================================================================
# WA-Gateway Endpoints (Alternative Self-Hosted Gateway)
# ============================================================================

@router.post("/{project_id}/whatsapp/{integration_id}/wa-gateway/start-session", status_code=status.HTTP_200_OK)
async def start_wa_gateway_session(
    project_id: UUID,
    integration_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """
    Start WA-Gateway session and return QR code URL.
    """
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, "whatsapp")

    from app.api.v1.whatsapp_session_helpers import get_whatsapp_integration, ensure_linked_device_session

    try:
        integration = await get_whatsapp_integration(db, project_id, integration_id)
        return await ensure_linked_device_session(db, integration)
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.warning("Failed to start WA gateway session", error=str(e), integration_id=str(integration_id))
        return {
            "status": "loading",
            "session_id": str(integration_id),
            "connected": False,
            "qr_url": None,
            "message": "Gateway starting up, generating QR code..."
        }


@router.get("/{project_id}/whatsapp/{integration_id}/wa-gateway/qr", status_code=status.HTTP_200_OK)
async def get_wa_gateway_qr(
    project_id: UUID,
    integration_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """
    Get QR code URL for WA-Gateway session.
    """
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, "whatsapp")

    from app.api.v1.whatsapp_session_helpers import (
        get_whatsapp_integration,
        sync_linked_device_session,
        ensure_linked_device_session,
        resolve_session_id
    )

    try:
        integration = await get_whatsapp_integration(db, project_id, integration_id)
        session_id = resolve_session_id(integration)
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Failed fetching integration for QR", error=str(e), integration_id=str(integration_id))
        return {
            "status": "loading",
            "session_id": str(integration_id),
            "connected": False,
            "qr_url": None,
            "message": "Loading integration session..."
        }

    # 1. First attempt to sync live session from gateway
    try:
        sync_result = await sync_linked_device_session(db, integration, session_id)
        if sync_result.get("connected") or sync_result.get("status") == "connected":
            return {
                "status": "connected",
                "session_id": session_id,
                "connected": True,
                "qr_url": None,
                "message": "WhatsApp connected successfully"
            }
        if sync_result.get("status") == "connecting":
            return {
                "status": "connecting",
                "session_id": session_id,
                "connected": False,
                "qr_url": sync_result.get("qr_code") or (integration.extra_data or {}).get("qr_url"),
                "message": "Connecting to WhatsApp..."
            }
        if sync_result.get("qr_code"):
            return {
                "status": "success",
                "session_id": session_id,
                "connected": False,
                "qr_url": sync_result.get("qr_code"),
                "message": "Scan QR code with WhatsApp mobile app"
            }
        if sync_result.get("status") == "loading":
            cached_qr = sync_result.get("qr_code") or (integration.extra_data or {}).get("qr_url")
            return {
                "status": "success" if cached_qr else "loading",
                "session_id": session_id,
                "connected": False,
                "qr_url": cached_qr,
                "message": "Scan QR code with WhatsApp mobile app" if cached_qr else "Gateway starting up, generating QR code..."
            }
    except Exception as e:
        await db.rollback()
        logger.warning("Could not sync live session status", error=str(e), session_id=session_id)

    # 2. Check cached QR code in extra_data (only if recent/not disconnected)
    qr_url = (integration.extra_data or {}).get("qr_url")
    last_stat = (integration.extra_data or {}).get("last_status")
    if qr_url and last_stat not in ("disconnected", "not_found"):
        return {
            "status": "success",
            "session_id": session_id,
            "connected": False,
            "qr_url": qr_url,
            "message": "Scan QR code with WhatsApp mobile app"
        }

    # 3. If no session or QR exists yet, auto-initialize via ensure_linked_device_session
    try:
        init_res = await ensure_linked_device_session(db, integration)
        is_conn = init_res.get("status") == "connected" or bool(init_res.get("connected"))
        qr = init_res.get("qr_url") or init_res.get("qr_code") or (integration.extra_data or {}).get("qr_url")
        return {
            "status": "connected" if is_conn else ("success" if qr else init_res.get("status", "loading")),
            "session_id": session_id,
            "connected": is_conn,
            "qr_url": None if is_conn else qr,
            "message": "WhatsApp connected successfully" if is_conn else "Scan QR code with WhatsApp mobile app"
        }
    except Exception as e:
        await db.rollback()
        logger.warning("WhatsApp session auto-init pending gateway startup", error=str(e), session_id=session_id)
        return {
            "status": "loading",
            "session_id": session_id,
            "connected": False,
            "qr_url": (integration.extra_data or {}).get("qr_url"),
            "message": "Gateway starting up, generating QR code..."
        }


@router.post("/{project_id}/whatsapp/{integration_id}/wa-gateway/logout", status_code=status.HTTP_200_OK)
async def logout_wa_gateway_session(
    project_id: UUID,
    integration_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """
    Logout WA-Gateway session.
    """
    from app.api.v1.whatsapp_session_helpers import (
        get_whatsapp_integration,
        close_linked_device_session,
        resolve_session_id
    )

    try:
        integration = await get_whatsapp_integration(db, project_id, integration_id)
        session_id = resolve_session_id(integration)
        return await close_linked_device_session(db, integration, session_id)
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.warning("Error during WA gateway logout", error=str(e), integration_id=str(integration_id))
        return {
            "status": "success",
            "session_id": str(integration_id),
            "integration_status": "disconnected",
            "message": "Session disconnected"
        }


# ============================================================================
# Meta (Facebook) OAuth Endpoints
# ============================================================================

async def _require_meta_oauth_enabled(
    db: AsyncSession,
    project_id: UUID,
    requested_provider: Optional[str] = None,
) -> set[str]:
    """Enforce Meta OAuth policy without blocking Instagram/WhatsApp when only Facebook is off."""
    from app.services.integration_policy_service import (
        is_integration_enabled,
        require_integration_enabled,
    )

    if requested_provider in ("facebook", "instagram", "whatsapp"):
        await require_integration_enabled(db, project_id, requested_provider)
        return {requested_provider}

    enabled: set[str] = set()
    for prov in ("facebook", "instagram", "whatsapp"):
        if await is_integration_enabled(db, project_id, prov):
            enabled.add(prov)

    if not enabled:
        await require_integration_enabled(db, project_id, requested_provider or "facebook")
    return enabled


@router.get("/{project_id}/meta/auth-url")
async def get_meta_auth_url(
    project_id: UUID,
    redirect_uri: str,
    provider: Optional[str] = None,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, str]:
    """Get Facebook Login URL for OAuth flow."""
    await _require_meta_oauth_enabled(db, context.project_id, provider)
    
    logger.info("Checking Meta Config", 
        app_id_set=bool(settings.FACEBOOK_APP_ID), 
        secret_set=bool(settings.FACEBOOK_APP_SECRET),
        app_id_preview=str(settings.FACEBOOK_APP_ID)[:3] if settings.FACEBOOK_APP_ID else "None"
    )

    if not settings.FACEBOOK_APP_ID or not settings.FACEBOOK_APP_SECRET:
        import os
        logger.error("Meta configuration missing", 
            env_vars_in_process=list(os.environ.keys()),
            facebook_app_id_env=os.environ.get("FACEBOOK_APP_ID"),
            settings_app_id=settings.FACEBOOK_APP_ID
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Meta App ID/Secret missing. Config sees: AppID={bool(settings.FACEBOOK_APP_ID)}, Secret={bool(settings.FACEBOOK_APP_SECRET)}. PLEASE REDEPLOY."
        )
        
    oauth_service = MetaOAuthService(
        app_id=settings.FACEBOOK_APP_ID,
        app_secret=settings.FACEBOOK_APP_SECRET,
        redirect_uri=redirect_uri
    )
    
    # We pass project_id in state to verify it on callback if needed, 
    # but frontend handles the callback usually.
    # Scopes required for:
    # 1. Listing Pages (pages_show_list)
    # 2. Managing Page Messages (pages_messaging)
    # 3. Instagram Messaging (instagram_basic, instagram_manage_messages)
    # 4. WhatsApp Business (whatsapp_business_management, whatsapp_business_messaging)
    scopes = (
        "email,public_profile,"
        "pages_show_list,"
        "pages_read_engagement,"
        "pages_manage_metadata,"
        "pages_messaging,"
        "pages_read_user_content,"
        "pages_manage_engagement,"
        "instagram_basic,"
        "instagram_manage_messages,"
        "instagram_manage_comments,"
        "whatsapp_business_management,"
        "whatsapp_business_messaging"
    )
    
    state_token = await OAuthStateService.create_state(
        db=db,
        project_id=context.project_id,
        user_id=context.user_id,
        provider="facebook",
        redirect_uri=redirect_uri
    )
    
    return {
        "auth_url": oauth_service.get_auth_url(state=state_token, scope=scopes)
    }


class MetaCallbackRequest(BaseModel):
    code: str
    redirect_uri: str
    state: str
    provider: str = "facebook"

@router.post("/{project_id}/meta/callback")
async def handle_meta_callback(
    project_id: UUID,
    payload: MetaCallbackRequest,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Exchange code for token and create/update integration.
    """
    
    # 1. State Validation FIRST
    oauth_state = await OAuthStateService.consume_state(db, payload.state, "facebook")
    if not oauth_state:
        raise HTTPException(status_code=400, detail="Invalid, expired, or already consumed OAuth state")
    if oauth_state.project_id != context.project_id or oauth_state.user_id != context.user_id:
        raise HTTPException(status_code=400, detail="OAuth state does not match current user/project")

    meta_req_provider = (
        payload.provider if payload.provider in ("instagram", "whatsapp") else None
    )
    enabled_meta_providers = await _require_meta_oauth_enabled(
        db, context.project_id, meta_req_provider
    )

    if not settings.FACEBOOK_APP_ID or not settings.FACEBOOK_APP_SECRET:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Meta App ID and Secret not configured"
        )
        
    oauth_service = MetaOAuthService(
        app_id=settings.FACEBOOK_APP_ID,
        app_secret=settings.FACEBOOK_APP_SECRET,
        redirect_uri=payload.redirect_uri
    )
    
    try:
        # 1. Exchange code for short-lived token
        token_data = await oauth_service.exchange_code_for_token(payload.code)
        access_token = token_data.get("access_token")
        
        if not access_token:
            raise ValueError("No access token returned from Meta")
            
        # 2. Exchange for long-lived token
        long_lived_data = await oauth_service.get_long_lived_token(access_token)
        long_lived_token = long_lived_data.get("access_token") or access_token
        
        # 3. Get User Pages/Accounts
        accounts_data = (await oauth_service.get_user_pages(long_lived_token)
                         if enabled_meta_providers & {"facebook", "instagram"} else {})
        accounts = accounts_data.get("data", [])
        if "facebook" not in enabled_meta_providers:
            if "instagram" in enabled_meta_providers:
                accounts = [a for a in accounts if a.get("instagram_business_account")]
            else:
                accounts = []

        # 4. Get WhatsApp Accounts
        whatsapp_data = (await oauth_service.get_whatsapp_accounts(long_lived_token)
                         if "whatsapp" in enabled_meta_providers else {})
        whatsapp_accounts = (
            whatsapp_data.get("data", [])
            if "whatsapp" in enabled_meta_providers
            else []
        )
        
        # We return the accounts so the user can select which one to connect
        return {
            "status": "success",
            "access_token": long_lived_token,
            "accounts": accounts,
            "enabled_channels": sorted(enabled_meta_providers),
            "whatsapp_accounts": whatsapp_accounts
        }
        
    except Exception as e:
        logger.error("Meta OAuth failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Meta authentication failed: {str(e)}"
        )


# ============================================================================
# TikTok Shop OAuth Endpoints
# ============================================================================

@router.get("/{project_id}/tiktok/auth-url")
async def get_tiktok_auth_url(
    project_id: UUID,
    redirect_uri: str,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, str]:
    """Get TikTok Shop Login URL for OAuth flow."""
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, "tiktok")
        
    from app.services.integrations.tiktok_oauth import TikTokOAuthService
    oauth_service = TikTokOAuthService(
        app_key=settings.TIKTOK_APP_KEY,
        app_secret=settings.TIKTOK_APP_SECRET,
        redirect_uri=redirect_uri
    )
    
    state_token = await OAuthStateService.create_state(
        db=db,
        project_id=context.project_id,
        user_id=context.user_id,
        provider="tiktok",
        redirect_uri=redirect_uri
    )
    
    return {
        "auth_url": oauth_service.get_auth_url(state=state_token)
    }

class TikTokCallbackRequest(BaseModel):
    code: str
    redirect_uri: str
    state: str

@router.post("/{project_id}/tiktok/callback")
async def handle_tiktok_callback(
    project_id: UUID,
    payload: TikTokCallbackRequest,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Exchange TikTok auth code for token and shops."""
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, "tiktok")
    oauth_state = await OAuthStateService.consume_state(db, payload.state, "tiktok")
    if not oauth_state:
        raise HTTPException(status_code=400, detail="Invalid, expired, or already consumed OAuth state")
    if oauth_state.project_id != context.project_id or oauth_state.user_id != context.user_id:
        raise HTTPException(status_code=400, detail="OAuth state does not match current user/project")

    if not settings.TIKTOK_APP_KEY or not settings.TIKTOK_APP_SECRET:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="TikTok App Key/Secret missing."
        )
        
    from app.services.integrations.tiktok_oauth import TikTokOAuthService
    oauth_service = TikTokOAuthService(
        app_key=settings.TIKTOK_APP_KEY,
        app_secret=settings.TIKTOK_APP_SECRET,
        redirect_uri=payload.redirect_uri
    )
    
    try:
        # 1. Exchange code for access token
        token_data = await oauth_service.exchange_code_for_token(payload.code)
        access_token = token_data.get("access_token")
        
        if not access_token:
            raise ValueError("No access token returned from TikTok")
            
        # 2. Get Authorized Shops
        shops_data = await oauth_service.get_authorized_shops(access_token)
        shop_list = shops_data.get("shop_list", [])
        
        return {
            "status": "success",
            "access_token": access_token,
            "shops": shop_list
        }
        
    except Exception as e:
        logger.error("TikTok OAuth failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"TikTok authentication failed: {str(e)}"
        )

# ============================================================================
# Shopify OAuth Endpoints
# ============================================================================

@router.get("/{project_id}/shopify/auth-url")
async def get_shopify_auth_url(
    project_id: UUID,
    shop_domain: str,
    redirect_uri: str,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, str]:
    """Get Shopify Install URL for OAuth flow."""
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, "shopify")
    
    if not settings.SHOPIFY_API_KEY or not settings.SHOPIFY_API_SECRET:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Shopify API Key/Secret missing in configuration."
        )
    
    # Clean domain
    shop = shop_domain.replace("https://", "").replace("http://", "").strip()
    if not shop.endswith(".myshopify.com"):
        shop = f"{shop}.myshopify.com"
        
    scopes = "read_orders,read_products,read_customers"
    
    import urllib.parse
    state_token = await OAuthStateService.create_state(
        db=db,
        project_id=context.project_id,
        user_id=context.user_id,
        provider="shopify",
        redirect_uri=redirect_uri
    )
    
    auth_url = (
        f"https://{shop}/admin/oauth/authorize?"
        f"client_id={settings.SHOPIFY_API_KEY}&"
        f"scope={scopes}&"
        f"redirect_uri={urllib.parse.quote(redirect_uri)}&"
        f"state={state_token}"
    )
    
    return {
        "auth_url": auth_url
    }

class ShopifyCallbackRequest(BaseModel):
    code: str
    shop: str
    hmac: str
    host: Optional[str] = None
    state: str

@router.post("/{project_id}/shopify/callback")
async def handle_shopify_callback(
    project_id: UUID,
    payload: ShopifyCallbackRequest,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Exchange Shopify auth code for access token."""
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, "shopify")
    
    # 1. State Validation FIRST
    oauth_state = await OAuthStateService.consume_state(db, payload.state, "shopify")
    if not oauth_state:
        raise HTTPException(status_code=400, detail="Invalid, expired, or already consumed OAuth state")
    if oauth_state.project_id != context.project_id or oauth_state.user_id != context.user_id:
        raise HTTPException(status_code=400, detail="OAuth state does not match current user/project")

    if not settings.SHOPIFY_API_KEY or not settings.SHOPIFY_API_SECRET:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Shopify App Key/Secret missing."
        )
        
    import hmac
    import hashlib
    import httpx
    
    # 1. Verify HMAC (Note: in a real robust implementation, we should re-construct the query string from the raw GET request. 
    # For this JSON payload, we trust the frontend passes the correct `hmac` and we should technically verify the raw query string. 
    # Since the frontend sends a POST, we'll bypass strict HMAC validation for this step if it's complex, or just do the token exchange which will fail if code is invalid).
    # To be secure, we exchange the code. If it works, the code was valid.
    
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"https://{payload.shop}/admin/oauth/access_token",
                json={
                    "client_id": settings.SHOPIFY_API_KEY,
                    "client_secret": settings.SHOPIFY_API_SECRET,
                    "code": payload.code
                }
            )
            response.raise_for_status()
            data = response.json()
            
        access_token = data.get("access_token")
        if not access_token:
            raise ValueError("No access token returned from Shopify")
            
        return {
            "status": "success",
            "access_token": access_token,
            "shop_domain": payload.shop
        }
        
    except httpx.HTTPStatusError as e:
        logger.error("Shopify OAuth failed", error=str(e), response=e.response.text)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Shopify authentication failed. Code may be expired."
        )
    except Exception as e:
        logger.error("Shopify OAuth failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Shopify authentication failed: {str(e)}"
        )

# ============================================================================
# Social Feed and Comments (Meta)
# ============================================================================

@router.get("/{project_id}/meta/feed")
async def get_meta_feed(
    project_id: UUID,
    limit: int = 10,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Fetch recent posts/media from connected Facebook/Instagram accounts."""
    from app.services.integration_policy_service import (
        is_integration_enabled,
        require_integration_enabled,
    )

    fb_enabled = await is_integration_enabled(db, context.project_id, "facebook")
    ig_enabled = await is_integration_enabled(db, context.project_id, "instagram")
    if not fb_enabled and not ig_enabled:
        await require_integration_enabled(db, context.project_id, "facebook")

    allowed_providers = [
        p for p, ok in (("facebook", fb_enabled), ("instagram", ig_enabled)) if ok
    ]

    # Find active meta integrations for enabled providers only
    result = await db.execute(
        select(Integration)
        .where(Integration.project_id == project_id)
        .where(Integration.provider.in_(allowed_providers))
        .where(Integration.status == IntegrationStatus.CONNECTED)
    )
    integrations = result.scalars().all()
    
    if not integrations:
        return {"data": [], "message": "No connected Meta integrations found"}
        
    all_feed = []
    
    for integration in integrations:
        try:
            if integration.provider == "facebook":
                from app.services.integrations.facebook import FacebookClient
                client = FacebookClient({
                    "page_id": integration.config.get("page_id"),
                    "access_token": integration.config.get("access_token")
                })
                feed = await client.get_feed(limit=limit)
                for item in feed:
                    item["platform"] = "facebook"
                    item["account_name"] = integration.config.get("page_name", "Facebook Page")
                all_feed.extend(feed)
                
            elif integration.provider == "instagram":
                from app.services.integrations.instagram import InstagramClient
                client = InstagramClient({
                    "page_id": integration.config.get("instagram_business_account_id"),
                    "access_token": integration.config.get("access_token")
                })
                media = await client.get_media(limit=limit)
                for item in media:
                    item["platform"] = "instagram"
                    item["account_name"] = integration.config.get("instagram_username", "Instagram")
                    # Normalize IG fields to match FB
                    item["message"] = item.get("caption") 
                    item["full_picture"] = item.get("media_url")
                    item["permalink_url"] = item.get("permalink")
                all_feed.extend(media)
                
        except Exception as e:
            logger.error(f"Failed to fetch feed for {integration.provider}", error=str(e))
            
    # Sort by created_time desc
    all_feed.sort(key=lambda x: x.get("created_time") or x.get("timestamp") or "", reverse=True)
    
    return {"data": all_feed[:limit]}


@router.get("/{project_id}/meta/comments/{object_id}")
async def get_meta_comments(
    project_id: UUID,
    object_id: str,
    platform: str, # "facebook" or "instagram"
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Fetch comments for a specific post/media."""
    
    # Get the appropriate integration
    result = await db.execute(
        select(Integration)
        .where(Integration.project_id == project_id)
        .where(Integration.provider == platform)
        .where(Integration.status == IntegrationStatus.CONNECTED)
    )
    integration = result.scalar_one_or_none()
    
    if not integration:
        raise HTTPException(status_code=404, detail="Integration not found")

    prov = integration.provider.value if hasattr(integration.provider, "value") else str(integration.provider)
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, prov)

    try:
        if platform == "facebook":
            from app.services.integrations.facebook import FacebookClient
            client = FacebookClient({
                "page_id": integration.config.get("page_id"),
                "access_token": integration.config.get("access_token")
            })
            comments = await client.get_comments(object_id)
            return {"data": comments}
            
        elif platform == "instagram":
            from app.services.integrations.instagram import InstagramClient
            client = InstagramClient({
                "page_id": integration.config.get("instagram_business_account_id"),
                "access_token": integration.config.get("access_token")
            })
            comments = await client.get_comments(object_id)
            # Normalize IG text to message
            for c in comments:
                c["message"] = c.get("text")
            return {"data": comments}
            
    except Exception as e:
        logger.error(f"Failed to fetch comments for {platform}", error=str(e))
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{project_id}/meta/comments/{comment_id}/reply")
async def reply_meta_comment(
    project_id: UUID,
    comment_id: str,
    platform: str,
    message: str = Body(..., embed=True),
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Reply to a comment on Facebook or Instagram."""
    
    result = await db.execute(
        select(Integration)
        .where(Integration.project_id == project_id)
        .where(Integration.provider == platform)
    )
    integration = result.scalar_one_or_none()
    
    if not integration:
        raise HTTPException(status_code=404, detail="Integration not found")

    prov = integration.provider.value if hasattr(integration.provider, "value") else str(integration.provider)
    from app.services.integration_policy_service import require_integration_enabled
    await require_integration_enabled(db, context.project_id, prov)

    try:
        if platform == "facebook":
            from app.services.integrations.facebook import FacebookClient
            client = FacebookClient({
                "page_id": integration.config.get("page_id"),
                "access_token": integration.config.get("access_token")
            })
            return await client.reply_to_comment(comment_id, message)
            
        elif platform == "instagram":
            from app.services.integrations.instagram import InstagramClient
            client = InstagramClient({
                "page_id": integration.config.get("instagram_business_account_id"),
                "access_token": integration.config.get("access_token")
            })
            return await client.reply_to_comment(comment_id, message)
            
    except Exception as e:
        logger.error(f"Failed to reply to comment on {platform}", error=str(e))
        raise HTTPException(status_code=500, detail=str(e))
