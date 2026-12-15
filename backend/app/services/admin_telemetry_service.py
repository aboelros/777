"""
Admin telemetry and audit service for monitoring webhook deliveries,
AI model metrics, administrative audit logs, and platform-wide configurations.
"""

from datetime import datetime, timedelta, timezone
import os
import re
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4
from sqlalchemy import func, select, desc
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.admin.models import AdminAuditLog
from app.domains.webhooks.models import WebhookDelivery
from app.domains.ai.models import ModelTraining
from app.domains.analytics.models import APILog

_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|pwd|secret|token|api[_-]?key|authorization|bearer|cookie|session|credential|dsn|private[_-]?key)",
    re.IGNORECASE,
)
_SENSITIVE_VAL_RE = re.compile(
    r"(bearer\s+[a-z0-9._\-]+|basic\s+[a-z0-9+/=]+|eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+|"
    r"sk-[a-z0-9_\-]+|pk_(?:live|test)_[a-z0-9_\-]+|whsec_[a-z0-9_\-]+|AIza[0-9A-Za-z_\-]+|"
    r"ghp_[0-9A-Za-z]+|xox[baprs]-[0-9A-Za-z\-]+|EAAG[0-9A-Za-z]+|"
    r"(?:postgres(?:ql)?|redis|mysql)://[^\s'\"@]+@[^\s'\"]+)",
    re.IGNORECASE,
)
_SENSITIVE_KV_TEXT_RE = re.compile(
    r"((?:password|passwd|pwd|secret|token|api[_-]?key|authorization|cookie)\s*[:=]\s*)([^\s,;]+)",
    re.IGNORECASE,
)


def _redact_text(text_val: Optional[str]) -> str:
    if not text_val:
        return ""
    masked = _SENSITIVE_VAL_RE.sub("[REDACTED]", str(text_val))
    return _SENSITIVE_KV_TEXT_RE.sub(r"\1[REDACTED]", masked)


def _redact_value(val: Any) -> Any:
    if isinstance(val, dict):
        return _redact_metadata(val)
    if isinstance(val, list):
        return [_redact_value(item) for item in val]
    if isinstance(val, str):
        return _redact_text(val)
    return val


def _redact_metadata(meta: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not meta:
        return None
    cleaned: Dict[str, Any] = {}
    for k, v in meta.items():
        if _SENSITIVE_KEY_RE.search(str(k)):
            cleaned[k] = "[REDACTED]"
        else:
            cleaned[k] = _redact_value(v)
    return cleaned

# In-memory store for global platform settings (backed by defaults)
_PLATFORM_SETTINGS = {
    "maintenance_mode": False,
    "user_registration_enabled": False,
    "default_free_messages": 100,
    "default_free_orders": 10,
    "ai_primary_model": "gemini-2.5-flash",
    "ai_temperature": 0.7,
    "system_announcement": "",
}

# Audit log store
_AUDIT_LOGS: List[Dict[str, Any]] = [
    {
        "id": "init-log-01",
        "action": "SYSTEM_STARTUP",
        "performed_by": "system",
        "details": "Platform admin services initialized",
        "timestamp": datetime.utcnow().isoformat(),
    }
]


class AdminTelemetryService:
    """Service handling AI telemetry, webhook audit records, and platform controls."""

    @staticmethod
    def record_audit_action(
        action: str,
        performed_by: str,
        details: str,
        target: Optional[str] = None,
        outcome: str = "success",
        safe_metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Append a redacted administrative action to the in-memory fallback buffer."""
        log_entry = {
            "id": str(uuid4()),
            "action": action,
            "performed_by": performed_by,
            "actor_id": performed_by,
            "target": target,
            "outcome": outcome,
            "details": _redact_text(details),
            "safe_metadata": _redact_metadata(safe_metadata),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        _AUDIT_LOGS.insert(0, log_entry)
        if len(_AUDIT_LOGS) > 200:
            _AUDIT_LOGS.pop()

    @staticmethod
    async def record_audit_action_db(
        db: Optional[AsyncSession],
        actor_id: str,
        action: str,
        target: Optional[str] = None,
        outcome: str = "success",
        details: str = "",
        safe_metadata: Optional[Dict[str, Any]] = None,
        commit: bool = True,
        raise_on_error: bool = True,
    ) -> None:
        """Persist an append-only redacted administrative audit log entry to PostgreSQL."""
        redacted_details = _redact_text(details)
        redacted_meta = _redact_metadata(safe_metadata)
        AdminTelemetryService.record_audit_action(
            action,
            actor_id,
            redacted_details,
            target=target,
            outcome=outcome,
            safe_metadata=redacted_meta,
        )
        if db is None:
            return
        try:
            row = AdminAuditLog(
                id=uuid4(),
                actor_id=str(actor_id),
                action=action,
                target=target,
                outcome=outcome,
                details=redacted_details,
                safe_metadata=redacted_meta,
            )
            db.add(row)
            if commit:
                await db.commit()
        except Exception:
            if commit:
                await db.rollback()
            if raise_on_error:
                raise

    @staticmethod
    def get_audit_logs(page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        """Fetch paginated audit log entries from fallback buffer."""
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "total": len(_AUDIT_LOGS),
            "page": page,
            "page_size": page_size,
            "items": _AUDIT_LOGS[start:end],
            "persistent": False,
        }

    @staticmethod
    async def get_audit_logs_db(
        db: AsyncSession,
        page: int = 1,
        page_size: int = 20,
        before_ts: Optional[datetime] = None,
        before_id: Optional[UUID] = None,
    ) -> Dict[str, Any]:
        """Fetch paginated persistent audit log entries ordered deterministically newest-first."""
        from sqlalchemy import and_, or_

        try:
            total = int((await db.execute(select(func.count(AdminAuditLog.id)))).scalar_one() or 0)
            stmt = select(AdminAuditLog)
            if before_ts is not None and before_id is not None:
                stmt = stmt.where(
                    or_(
                        AdminAuditLog.created_at < before_ts,
                        and_(AdminAuditLog.created_at == before_ts, AdminAuditLog.id < before_id),
                    )
                )
            else:
                stmt = stmt.offset((page - 1) * page_size)

            rows = (
                await db.execute(
                    stmt.order_by(desc(AdminAuditLog.created_at), desc(AdminAuditLog.id)).limit(page_size)
                )
            ).scalars().all()
            last = rows[-1] if rows else None
            next_cursor = (
                {"before_ts": last.created_at.isoformat(), "before_id": str(last.id)}
                if last and last.created_at
                else None
            )
            return {
                "total": total,
                "page": page,
                "page_size": page_size,
                "persistent": True,
                "next_cursor": next_cursor,
                "items": [
                    {
                        "id": str(r.id),
                        "action": r.action,
                        "performed_by": r.actor_id,
                        "actor_id": r.actor_id,
                        "target": r.target,
                        "outcome": r.outcome,
                        "details": r.details,
                        "safe_metadata": r.safe_metadata,
                        "timestamp": r.created_at.isoformat() if r.created_at else None,
                    }
                    for r in rows
                ],
            }
        except Exception:
            return AdminTelemetryService.get_audit_logs(page, page_size)

    @staticmethod
    def get_settings() -> Dict[str, Any]:
        """Fetch current platform-level configuration toggles (read-only emergency stop metadata)."""
        data = _PLATFORM_SETTINGS.copy()
        data["emergency_stop_env_locked"] = os.getenv("GLOBAL_EMERGENCY_STOP", "").strip().lower() in ("1", "true", "yes")
        return data

    @staticmethod
    async def get_settings_with_emergency_stop() -> Dict[str, Any]:
        """Fetch platform settings together with authoritative emergency-stop state."""
        from app.services.emergency_stop import is_emergency_stop_active
        data = AdminTelemetryService.get_settings()
        data["emergency_stop_active"] = await is_emergency_stop_active()
        return data

    @staticmethod
    async def update_settings(
        updates: Dict[str, Any],
        admin_email: str,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Update non-emergency platform configuration toggles and record a persistent audit log."""
        safe_updates = {k: v for k, v in updates.items() if k != "maintenance_mode" and k in _PLATFORM_SETTINGS}
        for key, value in safe_updates.items():
            _PLATFORM_SETTINGS[key] = value
        await AdminTelemetryService.record_audit_action_db(
            db=db,
            actor_id=admin_email,
            action="UPDATE_PLATFORM_SETTINGS",
            target="platform_settings",
            outcome="success",
            details=f"Updated settings: {sorted(safe_updates.keys())}",
            safe_metadata={"updated_keys": sorted(safe_updates.keys())},
        )
        return await AdminTelemetryService.get_settings_with_emergency_stop()

    @staticmethod
    async def get_ai_telemetry(db: AsyncSession) -> Dict[str, Any]:
        """Aggregate telemetry on AI model usage, training jobs, and efficiency."""
        trainings_res = await db.execute(
            select(ModelTraining.status, func.count(ModelTraining.id)).group_by(ModelTraining.status)
        )
        training_counts = {str(k.value if hasattr(k, "value") else k): v for k, v in trainings_res.all()}

        since_30d = datetime.utcnow() - timedelta(days=30)
        log_res = await db.execute(
            select(
                func.coalesce(func.sum(APILog.ai_tokens_used), 0),
                func.avg(APILog.duration_ms),
                func.count(APILog.id),
                func.count(APILog.id).filter(APILog.status_code < 400),
            ).where(APILog.created_at >= since_30d)
        )
        tok_sum, avg_lat, total_calls, ok_calls = log_res.one()
        success_rate = round((ok_calls / total_calls) * 100, 1) if total_calls else None

        return {
            "primary_model": _PLATFORM_SETTINGS.get("ai_primary_model", "gemini-2.5-flash"),
            "fallback_model": "gemini-2.0-flash",
            "temperature": _PLATFORM_SETTINGS.get("ai_temperature", 0.7),
            "active_training_jobs": training_counts.get("running", 0),
            "completed_jobs": training_counts.get("completed", 0),
            "estimated_token_usage_30d": int(tok_sum or 0),
            "avg_latency_ms": round(float(avg_lat), 1) if avg_lat is not None else None,
            "success_rate": success_rate,
            "telemetry_sample_count_30d": int(total_calls or 0),
        }

    @staticmethod
    async def list_webhook_logs(
        db: AsyncSession, page: int = 1, page_size: int = 20, status_filter: Optional[str] = None
    ) -> Dict[str, Any]:
        """List recent webhook delivery attempts with payload and status codes."""
        try:
            query = select(WebhookDelivery).order_by(desc(WebhookDelivery.created_at))
            if status_filter:
                query = query.where(WebhookDelivery.status == status_filter)

            total_stmt = select(func.count()).select_from(query.subquery())
            total_res = await db.execute(total_stmt)
            total = total_res.scalar_one()

            items_res = await db.execute(query.offset((page - 1) * page_size).limit(page_size))
            deliveries = items_res.scalars().all()

            items = []
            for d in deliveries:
                items.append({
                    "id": str(d.id),
                    "event_type": d.event_type,
                    "status": d.status,
                    "status_code": d.status_code,
                    "response_body": d.response_body[:200] if d.response_body else None,
                    "created_at": d.created_at.isoformat() if d.created_at else None,
                })

            return {"total": total, "page": page, "page_size": page_size, "items": items}
        except Exception:
            return {"total": 0, "page": page, "page_size": page_size, "items": []}

    @staticmethod
    async def retry_webhook_delivery(db: AsyncSession, delivery_id: UUID) -> bool:
        """Mark a webhook delivery for re-dispatch and update status."""
        res = await db.execute(select(WebhookDelivery).where(WebhookDelivery.id == delivery_id))
        delivery = res.scalar_one_or_none()
        if not delivery:
            return False
        delivery.status = "pending"
        await db.commit()
        return True
