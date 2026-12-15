"""Authoritative Global Emergency Stop (Kill-Switch) for outbound dispatch.

Precedence & Fail-Closed Contract:
1. `GLOBAL_EMERGENCY_STOP` env override (`1`/`true`/`yes`) -> halted (`True`).
2. Production / Staging (or `GLOBAL_EMERGENCY_STOP_FAIL_CLOSED` / `_FORCE_FAIL_CLOSED_ON_ERROR`):
   - Redis (`automio:global:emergency_stop`) is strictly authoritative; local in-memory
     `_PLATFORM_SETTINGS` never overrides Redis.
   - `'1'` -> halted (`True`); `'0'` -> running (`False`).
   - Absent key, empty value, malformed/unrecognized value, missing `REDIS_URL`, or Redis
     error/timeout -> FAIL CLOSED (`True`).
3. Development / Testing (`TESTING=true` without fail-closed override):
   - Uses injected `redis_client` if provided, else `_PLATFORM_SETTINGS["maintenance_mode"]`.
"""

import os
from typing import Optional
import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)

EMERGENCY_STOP_REDIS_KEY = "automio:global:emergency_stop"
_FORCE_FAIL_CLOSED_ON_ERROR: bool = False


def _should_fail_closed_on_storage_error() -> bool:
    if _FORCE_FAIL_CLOSED_ON_ERROR:
        return True
    if os.getenv("GLOBAL_EMERGENCY_STOP_FAIL_CLOSED", "").strip().lower() in ("1", "true", "yes"):
        return True
    if getattr(settings, "is_production", False):
        return True
    env_name = str(getattr(settings, "ENVIRONMENT", "")).strip().lower()
    return env_name in ("production", "staging")


async def set_emergency_stop(halted: bool, redis_client: Optional[object] = None) -> bool:
    """Persist global emergency stop state to Redis before updating in-memory mirror.

    Propagates Redis persistence errors in production/staging or when a client is supplied.
    """
    from app.services.admin_telemetry_service import _PLATFORM_SETTINGS

    val = "1" if halted else "0"
    redis_url = getattr(settings, "REDIS_URL", None)
    is_test_mode = bool(getattr(settings, "TESTING", False)) or (
        os.getenv("TESTING", "").strip().lower() in ("1", "true", "yes")
    )

    if redis_client is None and (not redis_url or (is_test_mode and not _should_fail_closed_on_storage_error())):
        if _should_fail_closed_on_storage_error():
            raise RuntimeError("REDIS_URL not configured for authoritative emergency stop persistence")
        _PLATFORM_SETTINGS["maintenance_mode"] = bool(halted)
        return True

    client = redis_client
    owns_client = False
    try:
        if client is None:
            import redis.asyncio as aioredis
            client = aioredis.from_url(redis_url, socket_connect_timeout=1.0, socket_timeout=1.0)
            owns_client = True
        await client.set(EMERGENCY_STOP_REDIS_KEY, val)
        _PLATFORM_SETTINGS["maintenance_mode"] = bool(halted)
        return True
    except Exception as exc:
        logger.error("Failed persisting global emergency stop to Redis", halted=halted, error=str(exc))
        raise
    finally:
        if owns_client and client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


async def is_emergency_stop_active(redis_client: Optional[object] = None) -> bool:
    """Check whether outbound dispatch is globally halted.

    In production/staging, Redis is authoritative and any missing/malformed/unreadable
    state fails closed (`True`).
    """
    if os.getenv("GLOBAL_EMERGENCY_STOP", "").strip().lower() in ("1", "true", "yes"):
        return True

    from app.services.admin_telemetry_service import _PLATFORM_SETTINGS

    strict_prod = _should_fail_closed_on_storage_error()
    redis_url = getattr(settings, "REDIS_URL", None)
    is_test_mode = bool(getattr(settings, "TESTING", False)) or (
        os.getenv("TESTING", "").strip().lower() in ("1", "true", "yes")
    )

    if not strict_prod and redis_client is None and (not redis_url or is_test_mode):
        return bool(_PLATFORM_SETTINGS.get("maintenance_mode", False))

    if strict_prod and redis_client is None and not redis_url:
        logger.critical("CRITICAL: REDIS_URL missing under strict emergency-stop policy; failing closed")
        return True

    client = redis_client
    owns_client = False
    try:
        if client is None:
            import redis.asyncio as aioredis
            client = aioredis.from_url(redis_url, socket_connect_timeout=0.5, socket_timeout=0.5)
            owns_client = True
        raw = await client.get(EMERGENCY_STOP_REDIS_KEY)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        norm = str(raw).strip().lower() if raw is not None else ""
        if norm == "1":
            return True
        if norm == "0":
            return False
        if strict_prod:
            logger.critical(
                "CRITICAL: Emergency stop Redis state missing or malformed; failing closed",
                raw_present=raw is not None,
            )
            return True
        return bool(_PLATFORM_SETTINGS.get("maintenance_mode", False))
    except Exception as exc:
        if strict_prod:
            logger.critical("CRITICAL: Global emergency stop state unreadable; failing closed", error=str(exc))
            return True
        logger.warning("Emergency stop Redis check unavailable in non-production mode", error=str(exc))
        return bool(_PLATFORM_SETTINGS.get("maintenance_mode", False))
    finally:
        if owns_client and client is not None:
            try:
                await client.aclose()
            except Exception:
                pass
