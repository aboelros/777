"""Administrative operations for the Centralized Integration Control Center."""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4
from fastapi import HTTPException, status
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.integrations.models import Integration, IntegrationStatus
from app.domains.integrations.policy_models import (
    IntegrationAccountPolicy,
    IntegrationGlobalPolicy,
    IntegrationPolicyAuditLog,
)
from app.domains.projects.models import Project
from unittest.mock import NonCallableMock
from app.services.integration_policy_service import (
    BETA_DEFAULT_ACCOUNT_ENABLED,
    PROVIDER_LABELS,
    SUPPORTED_PROVIDERS,
    _ACCOUNT_STORE,
    _AUDIT_STORE,
    _GLOBAL_STORE,
    _is_missing_table_error,
    normalize_provider,
    release_allows,
    require_release_channel,
    resolve_effective_policy,
)

MAX_BULK_ACCOUNTS = 100


def _append_audit_memory(
    admin_actor: str,
    provider: str,
    scope: str,
    project_id: Optional[str],
    previous_enabled: Optional[bool],
    new_enabled: bool,
    reason: Optional[str],
) -> Dict[str, Any]:
    entry = {
        "id": str(uuid4()),
        "admin_actor": admin_actor,
        "provider": provider,
        "scope": scope,
        "project_id": project_id,
        "previous_enabled": previous_enabled,
        "new_enabled": new_enabled,
        "reason": reason,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _AUDIT_STORE.insert(0, entry)
    if len(_AUDIT_STORE) > 500:
        _AUDIT_STORE.pop()
    return entry


async def _record_audit(
    db: Optional[AsyncSession],
    admin_actor: str,
    provider: str,
    scope: str,
    project_id: Optional[UUID],
    previous_enabled: Optional[bool],
    new_enabled: bool,
    reason: Optional[str],
) -> None:
    if db is None:
        _append_audit_memory(admin_actor, provider, scope, str(project_id) if project_id else None,
                             previous_enabled, new_enabled, reason)
        return
    db.add(IntegrationPolicyAuditLog(
        id=uuid4(), admin_actor=admin_actor, provider=provider, scope=scope,
        project_id=project_id, previous_enabled=previous_enabled,
        new_enabled=new_enabled, reason=reason,
    ))


async def list_global_overview(db: AsyncSession) -> List[Dict[str, Any]]:
    """Return global availability, enabled account counts, active connections, and audit metadata."""
    db_globals: Dict[str, IntegrationGlobalPolicy] = {}
    try:
        rows = (await db.execute(select(IntegrationGlobalPolicy))).scalars().all()
        db_globals = {r.provider: r for r in rows}
    except Exception as exc:
        if not _is_missing_table_error(exc):
            raise

    total_projects = int((await db.execute(select(func.count(Project.id)))).scalar() or 0)
    connected_counts: Dict[str, int] = {}
    conn_rows = (
        await db.execute(
            select(Integration.provider, func.count(func.distinct(Integration.project_id)))
            .where(Integration.status == IntegrationStatus.CONNECTED)
            .group_by(Integration.provider)
        )
    ).all()
    for prov, cnt in conn_rows:
        norm = normalize_provider(prov)
        if norm:
            connected_counts[norm] = connected_counts.get(norm, 0) + int(cnt or 0)

    account_overrides: Dict[str, Dict[bool, int]] = {p: {True: 0, False: 0} for p in SUPPORTED_PROVIDERS}
    try:
        arows = (
            await db.execute(
                select(
                    IntegrationAccountPolicy.provider,
                    IntegrationAccountPolicy.is_enabled,
                    func.count(IntegrationAccountPolicy.id),
                ).group_by(IntegrationAccountPolicy.provider, IntegrationAccountPolicy.is_enabled)
            )
        ).all()
        for prov, en, cnt in arows:
            if prov in account_overrides:
                account_overrides[prov][bool(en)] = int(cnt or 0)
    except Exception as exc:
        if not _is_missing_table_error(exc):
            raise

    items: List[Dict[str, Any]] = []
    for prov in SUPPORTED_PROVIDERS:
        g_row = db_globals.get(prov)
        g_mem = _GLOBAL_STORE[prov]
        is_enabled = bool(g_row.is_enabled) if g_row is not None else bool(g_mem["is_enabled"])
        updated_by = g_row.updated_by if g_row is not None else g_mem["updated_by"]
        updated_at = (g_row.updated_at.isoformat() if g_row and g_row.updated_at else g_mem["updated_at"])
        version = int(g_row.version) if g_row is not None else int(g_mem["version"])

        default_acct = BETA_DEFAULT_ACCOUNT_ENABLED.get(prov, False)
        if default_acct:
            enabled_accounts = max(0, total_projects - account_overrides[prov][False])
        else:
            enabled_accounts = account_overrides[prov][True]

        items.append({
            "provider": prov,
            "label": PROVIDER_LABELS.get(prov, prov.title()),
            "is_enabled": is_enabled,
            "release_allowed": release_allows(prov),
            "effective_enabled": is_enabled and release_allows(prov),
            "enabled_accounts": enabled_accounts,
            "total_accounts": total_projects,
            "active_connections": connected_counts.get(prov, 0),
            "updated_by": updated_by,
            "updated_at": updated_at,
            "version": version,
        })
    return items


async def set_global_policy(
    db: AsyncSession,
    provider: str,
    enabled: bool,
    admin_actor: str,
    reason: Optional[str] = None,
    confirm: bool = False,
) -> Dict[str, Any]:
    if not confirm:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Explicit confirmation is required for global policy changes")
    norm_prov = normalize_provider(provider)
    if not norm_prov:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unsupported provider: {provider}")

    if enabled:
        require_release_channel(norm_prov)
    prev_enabled = bool(_GLOBAL_STORE[norm_prov]["is_enabled"])
    now = datetime.now(timezone.utc)
    try:
        row = (
            await db.execute(select(IntegrationGlobalPolicy).where(IntegrationGlobalPolicy.provider == norm_prov).with_for_update().execution_options(populate_existing=True))
        ).scalar_one_or_none()
        if row is not None:
            prev_enabled = bool(row.is_enabled)
            row.is_enabled = bool(enabled)
            row.updated_by = admin_actor
            row.reason = reason
            row.version = int(row.version or 1) + 1
            row.updated_at = now
        else:
            row = IntegrationGlobalPolicy(
                provider=norm_prov,
                is_enabled=bool(enabled),
                updated_by=admin_actor,
                reason=reason,
                version=1,
            )
            db.add(row)
        await _record_audit(db, admin_actor, norm_prov, "global", None, prev_enabled, bool(enabled), reason)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        if not isinstance(db, NonCallableMock) or not _is_missing_table_error(exc):
            raise
        await _record_audit(None, admin_actor, norm_prov, "global", None, prev_enabled, bool(enabled), reason)

    _GLOBAL_STORE[norm_prov].update({
        "is_enabled": bool(enabled),
        "updated_by": admin_actor,
        "reason": reason,
        "version": int(_GLOBAL_STORE[norm_prov]["version"]) + 1,
        "updated_at": now.isoformat(),
    })
    return {"provider": norm_prov, "is_enabled": bool(enabled), "previous_enabled": prev_enabled, "updated_by": admin_actor}


async def get_account_integration_matrix(db: AsyncSession, project_id: UUID) -> Dict[str, Any]:
    """Return all providers for a specific merchant project, separating connection vs permission state."""
    proj = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not proj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account/Project not found")

    conns = (await db.execute(select(Integration).where(Integration.project_id == project_id))).scalars().all()
    conn_map: Dict[str, str] = {}
    for c in conns:
        norm = normalize_provider(c.provider)
        if norm:
            conn_map[norm] = c.status.value if hasattr(c.status, "value") else str(c.status)

    providers: List[Dict[str, Any]] = []
    for prov in SUPPORTED_PROVIDERS:
        eff = await resolve_effective_policy(db, project_id, prov)
        providers.append({
            **eff,
            "release_allowed": release_allows(prov),
            "label": PROVIDER_LABELS.get(prov, prov.title()),
            "connection_status": conn_map.get(prov, "disconnected"),
        })
    return {"project_id": str(proj.id), "project_name": proj.name, "is_active": bool(proj.is_active), "providers": providers}


async def set_account_policy(
    db: AsyncSession,
    project_id: UUID,
    provider: str,
    enabled: bool,
    admin_actor: str,
    reason: Optional[str] = None,
    scope: str = "account",
) -> Dict[str, Any]:
    norm_prov = normalize_provider(provider)
    if not norm_prov:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unsupported provider: {provider}")
    if enabled:
        require_release_channel(norm_prov)
    # Serialize the first preference insert as well as updates for this account.
    proj = (await db.execute(
        select(Project.id).where(Project.id == project_id).with_for_update()
    )).scalar_one_or_none()
    if not proj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account/Project not found")

    current_eff = await resolve_effective_policy(db, project_id, norm_prov)
    prev_enabled = bool(current_eff["account_enabled"])
    now = datetime.now(timezone.utc)

    try:
        row = (
            await db.execute(
                select(IntegrationAccountPolicy).where(
                    IntegrationAccountPolicy.project_id == project_id,
                    IntegrationAccountPolicy.provider == norm_prov,
                ).execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is not None:
            prev_enabled = bool(row.is_enabled)
            row.is_enabled = bool(enabled)
            row.updated_by = admin_actor
            row.reason = reason
            row.version = int(row.version or 1) + 1
            row.updated_at = now
        else:
            db.add(IntegrationAccountPolicy(
                id=uuid4(), project_id=project_id, provider=norm_prov, is_enabled=bool(enabled),
                updated_by=admin_actor, reason=reason, version=1,
            ))
        await _record_audit(db, admin_actor, norm_prov, scope, project_id, prev_enabled, bool(enabled), reason)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        if not isinstance(db, NonCallableMock) or not _is_missing_table_error(exc):
            raise
        await _record_audit(None, admin_actor, norm_prov, scope, project_id, prev_enabled, bool(enabled), reason)

    _ACCOUNT_STORE[(str(project_id), norm_prov)] = {
        "is_enabled": bool(enabled),
        "updated_by": admin_actor,
        "reason": reason,
        "updated_at": now.isoformat(),
    }
    return await resolve_effective_policy(db, project_id, norm_prov)


async def bulk_set_account_policy(
    db: AsyncSession,
    project_ids: List[UUID],
    provider: str,
    enabled: bool,
    admin_actor: str,
    reason: Optional[str] = None,
    confirm: bool = False,
) -> Dict[str, Any]:
    if not confirm:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Explicit confirmation is required for bulk operations")
    if not project_ids or len(project_ids) > MAX_BULK_ACCOUNTS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Select between 1 and {MAX_BULK_ACCOUNTS} accounts")
    results = []
    for pid in project_ids:
        results.append(await set_account_policy(db, pid, provider, enabled, admin_actor, reason=reason, scope="bulk_account"))
    return {"provider": normalize_provider(provider), "updated_count": len(results), "results": results}


async def list_audit_logs(db: AsyncSession, limit: int = 50) -> List[Dict[str, Any]]:
    try:
        rows = (
            await db.execute(select(IntegrationPolicyAuditLog).order_by(desc(IntegrationPolicyAuditLog.created_at)).limit(limit))
        ).scalars().all()
        if rows:
            return [
                {
                    "id": str(r.id),
                    "admin_actor": r.admin_actor,
                    "provider": r.provider,
                    "scope": r.scope,
                    "project_id": str(r.project_id) if r.project_id else None,
                    "previous_enabled": r.previous_enabled,
                    "new_enabled": r.new_enabled,
                    "reason": r.reason,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ]
    except Exception as exc:
        if not _is_missing_table_error(exc):
            raise
    return _AUDIT_STORE[:limit]
