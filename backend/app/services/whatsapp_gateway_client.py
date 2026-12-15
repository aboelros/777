"""
HTTP client for WhatsApp Baileys Gateway microservice.
"""

import base64
from dataclasses import dataclass
from enum import Enum
import hashlib
import hmac
import json
import os
import time
from typing import Dict, Any, Optional, Tuple
import httpx
import structlog
from app.core.config import settings
from app.services.integrations.whatsapp import extract_provider_message_id

logger = structlog.get_logger(__name__)

# In-memory TTL cache to prevent rapid polling from hammering the gateway
_STATUS_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
CACHE_TTL_SECONDS = 4.0


def resolve_gateway_url(configured_url: Optional[str] = None) -> str:
    """Resolve gateway URL prioritizing remote endpoints over localhost in cloud deployments."""
    env_url = (
        getattr(settings, "WA_GATEWAY_BASE_URL", None)
        or getattr(settings, "WHATSAPP_BAILEYS_URL", None)
        or getattr(settings, "WA_GATEWAY_URL", None)
    )
    is_cloud = bool(
        os.getenv("RENDER")
        or os.getenv("RENDER_SERVICE_ID")
        or getattr(settings, "ENVIRONMENT", "").lower() in ("production", "staging")
    )
    if is_cloud:
        if env_url and "localhost" not in env_url and "127.0.0.1" not in env_url:
            return env_url.rstrip("/")
        if configured_url and "localhost" not in configured_url and "127.0.0.1" not in configured_url:
            return configured_url.rstrip("/")
        return "https://ai-sales-bot-whatsapp-vdr6.onrender.com"
    return (configured_url or env_url or "http://localhost:3000").rstrip("/")


def resolve_gateway_api_key(configured_key: Optional[str] = None) -> Optional[str]:
    """Resolve gateway API key falling back to environment settings."""
    return (
        configured_key
        or getattr(settings, "WA_GATEWAY_API_KEY", None)
        or getattr(settings, "WHATSAPP_BAILEYS_API_KEY", None)
        or None
    )


class WhatsAppGatewayError(Exception):
    """Base exception for WhatsApp Gateway client errors."""
    pass


class GatewayDispatchStatus(str, Enum):
    """Explicit typed outcomes for Gateway dispatch-status lookups."""
    FOUND_SENT = "found_sent"
    FOUND_IN_PROGRESS = "found_in_progress"
    FOUND_UNCERTAIN = "found_uncertain"
    FOUND_FAILED = "found_failed"
    CONFIRMED_NOT_FOUND = "confirmed_not_found"
    GATEWAY_UNAVAILABLE = "gateway_unavailable"
    GATEWAY_ERROR = "gateway_error"
    INVALID_RESPONSE = "invalid_response"


@dataclass(frozen=True)
class GatewayDispatchLookupResult:
    """Structured result of querying Gateway dispatch deduplication state."""
    status: GatewayDispatchStatus
    dispatch_id: str
    provider_message_id: Optional[str] = None
    http_status: Optional[int] = None
    error_code: Optional[str] = None
    error_detail: Optional[str] = None
    raw_dispatch: Optional[Dict[str, Any]] = None


INTERNAL_GATEWAY_SECRET = os.getenv("INTERNAL_GATEWAY_SECRET") or os.getenv("WHATSAPP_GATEWAY_CALLBACK_SECRET") or ""


def build_dispatch_auth_token(
    project_id: Any,
    message_id: Any,
    dispatch_id: str,
    fencing_token: int,
    lease_expires_at_ms: int,
    secret: Optional[str] = None,
) -> Optional[str]:
    """Build a short-lived HMAC-SHA256 dispatch authorization token for Gateway verification."""
    signing_secret = (
        secret
        or os.getenv("INTERNAL_GATEWAY_SECRET")
        or os.getenv("WHATSAPP_GATEWAY_CALLBACK_SECRET")
        or resolve_gateway_api_key()
        or ""
    ).strip()
    if not signing_secret:
        return None
    payload = {
        "project_id": str(project_id),
        "message_id": str(message_id),
        "dispatch_id": dispatch_id,
        "fencing_token": int(fencing_token),
        "lease_expires_at": int(lease_expires_at_ms),
    }
    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw_json).decode("ascii").rstrip("=")
    sig_hex = hmac.new(signing_secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig_hex}"


class WhatsAppGatewayClient:
    """Client for communicating with the self-hosted WhatsApp Baileys gateway."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = resolve_gateway_url(base_url)
        self.api_key = resolve_gateway_api_key(api_key) or INTERNAL_GATEWAY_SECRET
        self.timeout = timeout

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 AutomioBackend/1.0",
            "X-Internal-Secret": INTERNAL_GATEWAY_SECRET,
            "Authorization": f"Bearer {self.api_key}"
        }

        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            headers=headers
        )

    def _sanitize_message(self, message: str) -> str:
        """Strip internal tokens, secrets, and raw keys from error descriptions."""
        if not message:
            return "Unknown error"
        sanitized = message
        if self.api_key and len(self.api_key) > 4:
            sanitized = sanitized.replace(self.api_key, "[REDACTED]")
        for term in ("Bearer ", "api_key=", "password="):
            if term in sanitized:
                sanitized = "[REDACTED] Error during gateway communication"
        return sanitized

    async def aclose(self) -> None:
        """Close underlying HTTP client connection pool."""
        await self._client.aclose()

    async def __aenter__(self) -> "WhatsAppGatewayClient":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()

    async def get_health(self) -> Dict[str, Any]:
        """Check gateway health status."""
        try:
            resp = await self._client.get(f"{self.base_url}/health")
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.warning("Gateway health check failed", error=self._sanitize_message(str(e)))
            return {"status": "unavailable", "error": self._sanitize_message(str(e))}

    async def create_session(
        self,
        session_id: str,
        project_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Request new or re-opened session with QR generation."""
        payload: Dict[str, Any] = {
            "integration_id": session_id,
            "project_id": project_id,
            "metadata": metadata or {}
        }
        try:
            resp = await self._client.post(f"{self.base_url}/sessions", json=payload)
            if resp.status_code == 429:
                logger.warning("Gateway rate-limit on create_session, cool down", session_id=session_id)
                if session_id in _STATUS_CACHE:
                    return _STATUS_CACHE[session_id][1]
                return {"status": "loading", "message": "Rate limit cool-down"}
            resp.raise_for_status()
            data = resp.json()
            _STATUS_CACHE[session_id] = (time.time(), data)
            return data
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                return {"status": "loading", "message": "Rate limit cool-down"}
            msg = self._sanitize_message(e.response.text)
            logger.error("Failed to create session on gateway", status=e.response.status_code, error=msg)
            raise WhatsAppGatewayError(f"Gateway returned {e.response.status_code}: {msg}") from e
        except Exception as e:
            msg = self._sanitize_message(str(e))
            logger.error("Gateway connection failure", error=msg)
            raise WhatsAppGatewayError(f"Could not connect to WhatsApp Gateway: {msg}") from e

    async def get_session_status(self, session_id: str) -> Dict[str, Any]:
        """Fetch current session pairing/connection status with TTL caching and 429 backoff."""
        now = time.time()
        if session_id in _STATUS_CACHE:
            cached_time, cached_val = _STATUS_CACHE[session_id]
            if now - cached_time < CACHE_TTL_SECONDS:
                return cached_val

        try:
            resp = await self._client.get(f"{self.base_url}/sessions/{session_id}")
            if resp.status_code == 429:
                logger.warning("Gateway rate-limit encountered, cooling down", session_id=session_id)
                if session_id in _STATUS_CACHE:
                    return _STATUS_CACHE[session_id][1]
                return {"status": "loading", "message": "Rate limit cool-down"}
            resp.raise_for_status()
            data = resp.json()
            _STATUS_CACHE[session_id] = (time.time(), data)
            return data
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return {"status": "not_found", "message": "Session not registered"}
            if e.response.status_code == 429:
                if session_id in _STATUS_CACHE:
                    return _STATUS_CACHE[session_id][1]
                return {"status": "loading", "message": "Rate limit cool-down"}
            msg = self._sanitize_message(e.response.text)
            raise WhatsAppGatewayError(f"Failed to query session: {msg}") from e
        except Exception as e:
            msg = self._sanitize_message(str(e))
            raise WhatsAppGatewayError(f"Gateway error: {msg}") from e

    async def send_message(
        self,
        session_id: str,
        to: str,
        message: str,
        message_type: str = "text",
        extra: Optional[Dict[str, Any]] = None,
        dispatch_id: Optional[str] = None,
        dispatch_auth: Optional[str] = None,
        fencing_token: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Send message through active session.

        Response contract (live gateway behavior UNVERIFIED — gateway server unavailable):
        Expected JSON dict with a top-level ``id`` (or nested ``message_id``, ``key.id``,
        ``data.id``, ``data.key.id``). Normalized so ``id`` is present at top level when found.
        """
        from app.services.emergency_stop import is_emergency_stop_active
        if await is_emergency_stop_active():
            raise WhatsAppGatewayError("Outbound dispatch halted by global emergency stop")

        payload = {
            "to": to,
            "message": message,
            "message_type": message_type,
            "extra": extra or {}
        }
        headers = {}
        if dispatch_id:
            payload["dispatch_id"] = dispatch_id
            headers["X-Dispatch-Id"] = dispatch_id
        if dispatch_auth:
            headers["X-Dispatch-Auth"] = dispatch_auth
        if fencing_token is not None:
            headers["X-Fencing-Token"] = str(int(fencing_token))
        try:
            resp = await self._client.post(
                f"{self.base_url}/sessions/{session_id}/messages",
                json=payload,
                headers=headers or None
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict) or not data:
                raise WhatsAppGatewayError("Gateway returned empty or malformed response")
            msg_id = extract_provider_message_id(data)
            if not msg_id:
                raise WhatsAppGatewayError("Gateway response missing message ID")
            if data.get("id") != msg_id:
                data = {**data, "id": msg_id}
            return data
        except WhatsAppGatewayError:
            raise
        except httpx.HTTPStatusError as e:
            msg = self._sanitize_message(e.response.text)
            logger.error("Gateway failed to send message", session_id=session_id, error=msg)
            raise WhatsAppGatewayError(f"Failed sending message: {msg}") from e
        except Exception as e:
            msg = self._sanitize_message(str(e))
            raise WhatsAppGatewayError(f"Gateway send error: {msg}") from e

    async def get_dispatch_status(
        self,
        session_id: str,
        dispatch_id: str
    ) -> GatewayDispatchLookupResult:
        """Query persistent dispatch deduplication status from gateway with explicit typed outcomes."""
        try:
            resp = await self._client.get(f"{self.base_url}/sessions/{session_id}/dispatches/{dispatch_id}")
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError, OSError) as e:
            err = self._sanitize_message(str(e))
            logger.warning("Gateway unavailable during dispatch lookup", session_id=session_id, dispatch_id=dispatch_id, error=err)
            return GatewayDispatchLookupResult(
                status=GatewayDispatchStatus.GATEWAY_UNAVAILABLE,
                dispatch_id=dispatch_id,
                error_code="network_unavailable",
                error_detail=err,
            )
        except Exception as e:
            err = self._sanitize_message(str(e))
            logger.warning("Gateway lookup failed unexpectedly", session_id=session_id, dispatch_id=dispatch_id, error=err)
            return GatewayDispatchLookupResult(
                status=GatewayDispatchStatus.GATEWAY_UNAVAILABLE,
                dispatch_id=dispatch_id,
                error_code="unexpected_client_error",
                error_detail=err,
            )

        if resp.status_code == 404:
            try:
                body = resp.json()
            except Exception:
                body = None
            if (
                isinstance(body, dict)
                and body.get("status") == "not_found"
                and body.get("authoritative") is True
            ):
                return GatewayDispatchLookupResult(
                    status=GatewayDispatchStatus.CONFIRMED_NOT_FOUND,
                    dispatch_id=dispatch_id,
                    http_status=404,
                )
            return GatewayDispatchLookupResult(
                status=GatewayDispatchStatus.INVALID_RESPONSE,
                dispatch_id=dispatch_id,
                http_status=404,
                error_code="non_authoritative_404",
                error_detail="404 response lacked authoritative absence confirmation",
            )

        if resp.status_code in (401, 403):
            return GatewayDispatchLookupResult(
                status=GatewayDispatchStatus.GATEWAY_ERROR,
                dispatch_id=dispatch_id,
                http_status=resp.status_code,
                error_code="gateway_auth_error",
                error_detail=f"Gateway rejected authentication ({resp.status_code})",
            )

        if resp.status_code >= 400:
            return GatewayDispatchLookupResult(
                status=GatewayDispatchStatus.GATEWAY_ERROR,
                dispatch_id=dispatch_id,
                http_status=resp.status_code,
                error_code=f"http_{resp.status_code}",
                error_detail=self._sanitize_message(resp.text[:200]),
            )

        try:
            body = resp.json()
        except Exception:
            return GatewayDispatchLookupResult(
                status=GatewayDispatchStatus.INVALID_RESPONSE,
                dispatch_id=dispatch_id,
                http_status=resp.status_code,
                error_code="invalid_json",
                error_detail="Gateway returned non-JSON 200 response",
            )

        if not isinstance(body, dict) or not isinstance(body.get("dispatch"), dict):
            return GatewayDispatchLookupResult(
                status=GatewayDispatchStatus.INVALID_RESPONSE,
                dispatch_id=dispatch_id,
                http_status=resp.status_code,
                error_code="missing_dispatch_object",
                error_detail="Gateway 200 response missing dispatch payload",
            )

        disp = body["dispatch"]
        disp_status = disp.get("status")
        status_map = {
            "SENT": GatewayDispatchStatus.FOUND_SENT,
            "IN_PROGRESS": GatewayDispatchStatus.FOUND_IN_PROGRESS,
            "UNCERTAIN": GatewayDispatchStatus.FOUND_UNCERTAIN,
            "FAILED": GatewayDispatchStatus.FOUND_FAILED,
        }
        mapped = status_map.get(disp_status)
        if not mapped:
            return GatewayDispatchLookupResult(
                status=GatewayDispatchStatus.INVALID_RESPONSE,
                dispatch_id=dispatch_id,
                http_status=resp.status_code,
                error_code="unknown_dispatch_status",
                error_detail=f"Unrecognized dispatch status: {disp_status}",
            )

        return GatewayDispatchLookupResult(
            status=mapped,
            dispatch_id=dispatch_id,
            provider_message_id=disp.get("providerMessageId"),
            http_status=resp.status_code,
            raw_dispatch=disp,
        )

    async def close_session(self, session_id: str) -> Dict[str, Any]:
        """Terminate and clean up session on gateway."""
        _STATUS_CACHE.pop(session_id, None)
        try:
            resp = await self._client.post(f"{self.base_url}/sessions/{session_id}/close", json={})
            if resp.status_code in (200, 201, 204):
                return resp.json() if resp.content else {"status": "closed"}
            return {"status": "closed"}
        except Exception as e:
            logger.warning("Error during session logout", session_id=session_id, error=self._sanitize_message(str(e)))
            return {"status": "closed", "note": self._sanitize_message(str(e))}
