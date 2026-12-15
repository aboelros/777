"""Canonical fail-closed test database configuration and tenant RLS seeding helpers."""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

PROD_PROJECT_REF = "ccejhzadokkjssjiwmxt"


def _validate_test_url(url: str, *, allow_postgres_role: bool = False) -> str:
    """Validate that a test database URL is present, non-production, and non-postgres."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise RuntimeError(
            "TEST_DATABASE_URL is not set; refusing to fall back to hardcoded localhost/postgres."
        )
    if PROD_PROJECT_REF in cleaned:
        raise RuntimeError(
            f"Refusing to run tests against production project reference {PROD_PROJECT_REF}."
        )
    if not allow_postgres_role:
        parsed = urlparse(cleaned.replace("postgresql+asyncpg://", "postgresql://", 1))
        username = (parsed.username or "").lower()
        if username == "postgres" or username.startswith("postgres."):
            raise RuntimeError(
                "Refusing to use privileged 'postgres' role for application test execution."
            )
    return cleaned


def get_test_database_url(async_driver: bool = True, *, allow_postgres_role: bool = False) -> str:
    """Return validated TEST_DATABASE_URL formatted for asyncpg or sync psycopg/psql."""
    url = _validate_test_url(
        os.environ.get("TEST_DATABASE_URL", ""),
        allow_postgres_role=allow_postgres_role,
    )
    if async_driver:
        if url.startswith("postgresql://"):
            return "postgresql+asyncpg://" + url[len("postgresql://") :]
        if url.startswith("postgres://"):
            return "postgresql+asyncpg://" + url[len("postgres://") :]
        return url
    if url.startswith("postgresql+asyncpg://"):
        return "postgresql://" + url[len("postgresql+asyncpg://") :]
    return url


def get_test_connect_args(url: str | None = None, *, sqlalchemy_async: bool = False) -> dict[str, Any]:
    """Return driver connect_args disabling prepared statement cache for PgBouncer (:6543)."""
    target = url or os.environ.get("TEST_DATABASE_URL", "")
    if ":6543" in target or "asyncpg" in target:
        args: dict[str, Any] = {"statement_cache_size": 0}
        if sqlalchemy_async:
            args["prepared_statement_cache_size"] = 0
        return args
    return {}


def create_test_async_engine(url: str | None = None) -> AsyncEngine:
    """Create a NullPool AsyncEngine configured for Pilot PgBouncer and test isolation."""
    resolved = _validate_test_url(url) if url is not None else get_test_database_url(async_driver=True)
    if resolved.startswith("postgresql://"):
        resolved = "postgresql+asyncpg://" + resolved[len("postgresql://") :]
    return create_async_engine(
        resolved,
        poolclass=NullPool,
        connect_args=get_test_connect_args(resolved, sqlalchemy_async=True),
    )


async def set_tenant_seed_context(
    session: AsyncSession,
    *,
    user_id: Any = None,
    project_id: Any = None,
) -> None:
    """Set transaction-local RLS GUC context before seeding tenant-owned rows."""
    if user_id is not None:
        await session.execute(
            text("SELECT set_config('app.current_user_id', :uid, true)"),
            {"uid": str(user_id)},
        )
    if project_id is not None:
        await session.execute(
            text("SELECT set_config('app.current_project_id', :pid, true)"),
            {"pid": str(project_id)},
        )
