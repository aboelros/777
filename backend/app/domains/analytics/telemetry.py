import re
import structlog
import time
from uuid import UUID
from typing import Dict, Any, Optional
from urllib.parse import unquote
from fastapi import BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession
import asyncio

from app.core.database import AsyncSessionLocal
from app.core.tenant_session import tenant_database_session
from app.domains.analytics.models import APILog, AITraceLog

logger = structlog.get_logger(__name__)

SENSITIVE_FIELD_PATTERNS = frozenset({
    "password", "secret", "token", "access_token", "api_key", "api_secret",
    "authorization", "credit_card", "cvv", "pin", "refresh_token", "private_key",
    "webhook_secret", "signature", "jwt", "id_token", "session_token",
    "client_secret", "auth_token", "passcode"
})

BEARER_PATTERN = re.compile(r"^(Bearer|Basic)\s+.+$", re.IGNORECASE)
JWT_LIKE_PATTERN = re.compile(r"ey[A-Za-z0-9_-]{10,}\.ey[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
URL_CRED_PATTERN = re.compile(
    r"([?&](?:key|api_key|token|access_token|secret|client_secret|signature|auth)=)[^&]+",
    re.IGNORECASE
)


def redact_sensitive_payload(payload: Any) -> Any:
    """Recursively mask sensitive keys, bearer tokens, URL creds, and JWTs prior to telemetry."""
    if isinstance(payload, dict):
        sanitized = {}
        for k, v in payload.items():
            key_str = str(k).lower().replace("-", "_").replace(".", "_")
            if any(s in key_str for s in SENSITIVE_FIELD_PATTERNS):
                sanitized[k] = "[REDACTED]"
            else:
                sanitized[k] = redact_sensitive_payload(v)
        return sanitized
    elif isinstance(payload, list):
        return [redact_sensitive_payload(item) for item in payload]
    elif isinstance(payload, str):
        stripped = payload.strip()
        if BEARER_PATTERN.match(stripped):
            auth_type = stripped.split()[0]
            return f"{auth_type} [REDACTED]"
        if JWT_LIKE_PATTERN.search(stripped):
            return JWT_LIKE_PATTERN.sub("[REDACTED_JWT]", stripped)
        if ("?" in payload or "%3F" in payload.upper()) and any(
            p in unquote(payload).lower() for p in ("key=", "token=", "secret=", "auth=")
        ):
            decoded = unquote(payload)
            redacted = URL_CRED_PATTERN.sub(r"\g<1>[REDACTED]", decoded)
            return redacted
        return payload
    return payload


class TelemetryService:
    """Handles logging APILogs and AITraceLogs asynchronously to avoid blocking requests."""

    @staticmethod
    async def log_api_request_async(
        project_id: UUID,
        endpoint: str,
        method: str,
        status_code: int,
        duration_ms: float,
        request_data: Optional[Dict] = None,
        response_data: Optional[Dict] = None,
        user_id: Optional[UUID] = None
    ):
        """Asynchronously insert an APILog with sensitive data redaction."""
        try:
            clean_endpoint = redact_sensitive_payload(endpoint) if endpoint else endpoint
            clean_request = redact_sensitive_payload(request_data) if request_data else None
            clean_response = redact_sensitive_payload(response_data) if response_data else None
            session_ctx = tenant_database_session(project_id) if project_id else AsyncSessionLocal()
            async with session_ctx as session:
                log_entry = APILog(
                    project_id=project_id,
                    endpoint=clean_endpoint,
                    method=method,
                    status_code=status_code,
                    duration_ms=duration_ms,
                    request=clean_request,
                    response=clean_response,
                    user_id=user_id
                )
                session.add(log_entry)
                await session.commit()
        except Exception as e:
            logger.error("failed_to_write_api_telemetry", error=str(e))

    @staticmethod
    async def log_ai_trace_async(
        project_id: UUID,
        trace_id: str,
        provider: str,
        model_version: str,
        system_prompt: str,
        user_prompt: str,
        completion: str,
        prompt_tokens: int,
        completion_tokens: int,
        latency_ms: float,
        estimated_cost: float = 0.0
    ):
        """Asynchronously insert an AITraceLog."""
        try:
            session_ctx = tenant_database_session(project_id) if project_id else AsyncSessionLocal()
            async with session_ctx as session:
                trace_entry = AITraceLog(
                    project_id=project_id,
                    trace_id=trace_id,
                    provider=provider,
                    model_version=model_version,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    completion=completion,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=prompt_tokens + completion_tokens,
                    latency_ms=latency_ms,
                    estimated_cost=estimated_cost
                )
                session.add(trace_entry)
                await session.commit()
        except Exception as e:
            logger.error("failed_to_write_ai_trace", error=str(e))

    @classmethod
    def emit_ai_trace(cls, background_tasks: BackgroundTasks, **kwargs):
        """Helper to cleanly queue an AI trace write in the background."""
        background_tasks.add_task(cls.log_ai_trace_async, **kwargs)
