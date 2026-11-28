"""
Dedicated Scheduler Discovery Database Session Management.
Enforces least-privilege role (automio_scheduler) for global task discovery queries.
"""

import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional
import structlog
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.database import get_connect_args

logger = structlog.get_logger(__name__)

_scheduler_engine = None
_SchedulerSessionLocal = None

_PROTECTED_ENVS = frozenset({"production", "prod", "staging", "pilot"})
_TEST_ENVS = frozenset({"test", "testing"})


def _validate_scheduler_url(raw_url: str) -> str:
    """Validate that a scheduler database URL is well-formed without logging it."""
    url = raw_url.strip()
    if not url:
        raise RuntimeError(
            "FAIL CLOSED: SCHEDULER_DATABASE_URL is not configured for background discovery."
        )
    try:
        parsed = make_url(url)
    except Exception as exc:
        raise RuntimeError("FAIL CLOSED: SCHEDULER_DATABASE_URL is malformed.") from exc

    driver = (parsed.drivername or "").lower()
    if not driver.startswith(("postgresql", "postgres")):
        raise RuntimeError(
            "FAIL CLOSED: SCHEDULER_DATABASE_URL must use a PostgreSQL driver."
        )
    if not parsed.host or not parsed.database or not parsed.username:
        raise RuntimeError(
            "FAIL CLOSED: SCHEDULER_DATABASE_URL is missing required host, database, or username."
        )
    return url


def resolve_scheduler_database_url() -> str:
    """
    Resolve the dedicated database URL for global scheduler discovery.
    Fails closed when missing or malformed in all environments (including pilot,
    staging, production, and local development). Never falls back to APP_DATABASE_URL
    or hardcoded credentials.
    """
    env = (os.getenv("ENVIRONMENT") or settings.ENVIRONMENT or "").strip().lower()
    url = os.getenv("SCHEDULER_DATABASE_URL")
    if url is not None and url.strip():
        return _validate_scheduler_url(url)

    # Protected environments (pilot, staging, production) must always fail closed
    # on missing SCHEDULER_DATABASE_URL without accepting test-only fallbacks.
    if settings.is_production or env in _PROTECTED_ENVS:
        raise RuntimeError(
            "FAIL CLOSED: SCHEDULER_DATABASE_URL is not configured for background discovery."
        )

    # Dedicated test environments may provide an explicit TEST_SCHEDULER_DATABASE_URL.
    if env in _TEST_ENVS or os.getenv("PYTEST_CURRENT_TEST"):
        test_url = os.getenv("TEST_SCHEDULER_DATABASE_URL")
        if test_url is not None and test_url.strip():
            return _validate_scheduler_url(test_url)

    raise RuntimeError(
        "FAIL CLOSED: SCHEDULER_DATABASE_URL is not configured for background discovery."
    )


def get_scheduler_sessionmaker() -> async_sessionmaker:
    """Return singleton sessionmaker for the scheduler discovery role."""
    global _scheduler_engine, _SchedulerSessionLocal
    if _SchedulerSessionLocal is None:
        url = resolve_scheduler_database_url()
        _scheduler_engine = create_async_engine(
            url,
            echo=settings.DB_ECHO,
            poolclass=NullPool,
            connect_args=get_connect_args(url),
        )
        _SchedulerSessionLocal = async_sessionmaker(
            _scheduler_engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )
    return _SchedulerSessionLocal


@asynccontextmanager
async def scheduler_discovery_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Async context manager providing a dedicated read-only discovery session
    under the automio_scheduler role.
    """
    sessionmaker_fn = get_scheduler_sessionmaker()
    session = sessionmaker_fn()
    try:
        yield session
    except Exception as e:
        await session.rollback()
        logger.error("Error in scheduler discovery session", error=str(e))
        raise
    finally:
        await session.close()
