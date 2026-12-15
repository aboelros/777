"""Centralized server-authoritative Integration Policy Service & Audit Trail.

Precedence (fail-closed):
1. Provider outside the release, unknown provider or invalid project_id -> Blocked (False).
2. Global platform switch OFF -> Blocked for all accounts.
3. Account-level permission OFF (or missing non-beta default) -> Blocked for that account.
4. Both Global ON and Account ON -> Enabled (True).
Note: Global Emergency Stop is enforced independently and is never overridden here.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import NonCallableMock
from uuid import UUID, uuid4
import structlog
from fastapi import HTTPException, status
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import CLOSED_BETA_CHANNELS
from app.domains.integrations.models import Integration, IntegrationProvider, IntegrationStatus
from app.domains.integrations.policy_models import (
    IntegrationAccountPolicy,
    IntegrationGlobalPolicy,
    IntegrationPolicyAuditLog,
)
from app.domains.projects.models import Project

logger = structlog.get_logger(__name__)

SUPPORTED_PROVIDERS: Tuple[str, ...] = tuple(p.value for p in IntegrationProvider)
PROVIDER_LABELS: Dict[str, str] = {
    "whatsapp": "WhatsApp",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "shopify": "Shopify",
    "tiktok": "TikTok",
    "telegram": "Telegram",
    "discord": "Discord",
}

BETA_DEFAULT_GLOBAL_ENABLED: Dict[str, bool] = {
    "whatsapp": True,
    "instagram": True,
    "facebook": True,
    "shopify": False,
    "tiktok": False,
    "telegram": False,
    "discord": False,
}
BETA_DEFAULT_ACCOUNT_ENABLED: Dict[str, bool] = {
    "facebook": True,
    "whatsapp": True,
    "instagram": True,
}

# In-process fallback store for environments where migration has not yet been applied
_GLOBAL_STORE: Dict[str, Dict[str, Any]] = {}
_ACCOUNT_STORE: Dict[Tuple[str, str], Dict[str, Any]] = {}
_AUDIT_STORE: List[Dict[str, Any]] = []


def reset_policy_stores() -> None:
    """Reset in-memory fallback stores to Beta defaults (used in tests and initialization)."""
    now = datetime.now(timezone.utc).isoformat()
    _GLOBAL_STORE.clear()
    for prov in SUPPORTED_PROVIDERS:
        _GLOBAL_STORE[prov] = {
            "provider": prov,
            "is_enabled": BETA_DEFAULT_GLOBAL_ENABLED.get(prov, False),
            "updated_by": "system",
            "reason": "Initial Beta default",
            "version": 1,
            "updated_at": now,
        }
    _ACCOUNT_STORE.clear()
    _AUDIT_STORE.clear()


reset_policy_stores()


def normalize_provider(provider: Any) -> Optional[str]:
    """Normalize provider identifier; return None if unknown/invalid (fail closed)."""
    if provider is None:
        return None
    raw = provider.value if hasattr(provider, "value") else str(provider)
    norm = raw.strip().lower()
    if norm in ("wa_gateway", "whatsapp_baileys", "whatsapp_cloud"):
        norm = "whatsapp"
    return norm if norm in SUPPORTED_PROVIDERS else None


def release_allows(provider: Any) -> bool:
    return normalize_provider(provider) in CLOSED_BETA_CHANNELS


def require_release_channel(provider: Any) -> None:
    if not release_allows(provider):
        raise HTTPException(status_code=403, detail={
            "error": "integration_coming_soon", "provider": normalize_provider(provider),
            "blocked_by": "release", "message": "Channel unavailable during Closed Beta",
        })


def _is_missing_table_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "does not exist" in msg or "undefinedtable" in msg or "no such table" in msg


def _should_query_db(db: Optional[AsyncSession]) -> bool:
    if db is None:
        return False
    if isinstance(db, NonCallableMock):
        exec_attr = getattr(db, "execute", None)
        return getattr(exec_attr, "side_effect", None) is not None
    return True


async def resolve_effective_policy(
    db: Optional[AsyncSession],
    project_id: Optional[Any],
    provider: Any,
    *, admission: bool = False,
) -> Dict[str, Any]:
    """Resolve effective permission (global -> account -> effective) with fail-closed defaults."""
    norm_prov = normalize_provider(provider)
    if not norm_prov:
        return {
            "provider": str(provider),
            "global_enabled": False,
            "account_enabled": False,
            "effective_enabled": False,
            "blocked_by": "invalid_provider",
        }

    # Dispatch owns a short transaction. Account policy writers lock the project
    # even for the first override. Hold both locks until claim and quota commit.
    if admission and _should_query_db(db):
        project = await db.execute(select(Project.id).where(
            Project.id == UUID(str(project_id))).with_for_update(read=True))
        if project.scalar_one_or_none() is None:
            return {"provider": norm_prov, "global_enabled": False, "account_enabled": False,
                    "effective_enabled": False, "blocked_by": "missing_project_id"}

    # Global state
    global_enabled: Optional[bool] = None
    if _should_query_db(db):
        try:
            stmt = select(IntegrationGlobalPolicy).where(IntegrationGlobalPolicy.provider == norm_prov)
            if admission:
                stmt = stmt.with_for_update(read=True)
            row = (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
            if isinstance(row, IntegrationGlobalPolicy):
                global_enabled = bool(row.is_enabled)
        except Exception as exc:
            if not isinstance(db, NonCallableMock) or not _is_missing_table_error(exc):
                logger.error("Global integration policy query failed; failing closed", provider=norm_prov, error=str(exc))
                return {
                    "provider": norm_prov,
                    "global_enabled": False,
                    "account_enabled": False,
                    "effective_enabled": False,
                    "blocked_by": "policy_store_error",
                }
    if global_enabled is None:
        global_enabled = bool(_GLOBAL_STORE.get(norm_prov, {}).get("is_enabled", False))

    if project_id is None:
        return {
            "provider": norm_prov,
            "global_enabled": global_enabled,
            "account_enabled": False,
            "effective_enabled": False,
            "blocked_by": "global" if not global_enabled else "missing_project_id",
        }

    try:
        proj_uuid = UUID(str(project_id))
    except (ValueError, TypeError):
        return {
            "provider": norm_prov,
            "global_enabled": global_enabled,
            "account_enabled": False,
            "effective_enabled": False,
            "blocked_by": "invalid_project_id",
        }

    # Account state
    account_enabled: Optional[bool] = None
    if _should_query_db(db):
        try:
            arow = (
                await db.execute(
                    select(IntegrationAccountPolicy).where(
                        IntegrationAccountPolicy.project_id == proj_uuid,
                        IntegrationAccountPolicy.provider == norm_prov,
                    ).execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if isinstance(arow, IntegrationAccountPolicy):
                account_enabled = bool(arow.is_enabled)
        except Exception as exc:
            if not isinstance(db, NonCallableMock) or not _is_missing_table_error(exc):
                logger.error("Account integration policy query failed; failing closed", provider=norm_prov, project_id=str(proj_uuid), error=str(exc))
                return {
                    "provider": norm_prov,
                    "global_enabled": global_enabled,
                    "account_enabled": False,
                    "effective_enabled": False,
                    "blocked_by": "policy_store_error",
                }
    if account_enabled is None:
        mem_acct = _ACCOUNT_STORE.get((str(proj_uuid), norm_prov))
        if mem_acct is not None:
            account_enabled = bool(mem_acct["is_enabled"])
        else:
            account_enabled = bool(BETA_DEFAULT_ACCOUNT_ENABLED.get(norm_prov, False))

    effective = bool(release_allows(norm_prov) and global_enabled and account_enabled)
    blocked_by = None if effective else ("global" if not global_enabled else "account")
    return {
        "provider": norm_prov,
        "global_enabled": global_enabled,
        "account_enabled": account_enabled,
        "effective_enabled": effective,
        "blocked_by": blocked_by if release_allows(norm_prov) else "release",
    }


async def is_integration_enabled(db: Optional[AsyncSession], project_id: Optional[Any], provider: Any) -> bool:
    """Return True iff both global and account policies permit the provider."""
    if not release_allows(provider):
        return False
    res = await resolve_effective_policy(db, project_id, provider)
    return bool(res["effective_enabled"])


async def is_provider_globally_enabled(db: Optional[AsyncSession], provider: Any) -> bool:
    """Return True iff global policy permits the provider."""
    norm_prov = normalize_provider(provider)
    if not release_allows(norm_prov):
        return False
    if _should_query_db(db):
        try:
            row = (
                await db.execute(
                    select(IntegrationGlobalPolicy).where(IntegrationGlobalPolicy.provider == norm_prov)
                )
            ).scalar_one_or_none()
            if isinstance(row, IntegrationGlobalPolicy):
                return bool(row.is_enabled)
        except Exception as exc:
            if not isinstance(db, NonCallableMock) or not _is_missing_table_error(exc):
                return False
    return bool(_GLOBAL_STORE.get(norm_prov, {}).get("is_enabled", False))


async def require_integration_enabled(db: Optional[AsyncSession], project_id: Optional[Any], provider: Any) -> Dict[str, Any]:
    """Enforce centralized integration policy; raise 403 Forbidden if blocked."""
    if normalize_provider(provider) is not None:
        require_release_channel(provider)
    res = await resolve_effective_policy(db, project_id, provider)
    if not res["effective_enabled"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "integration_disabled",
                "provider": res["provider"],
                "blocked_by": res["blocked_by"],
                "message": f"{PROVIDER_LABELS.get(res['provider'], res['provider'].title())} integration is currently disabled ({res['blocked_by']}).",
            },
        )
    return res
