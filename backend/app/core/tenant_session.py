"""
Tenant-Aware Database Session Management.
Guarantees transaction-local RLS context (app.current_project_id) for all database operations.
"""

from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional, Union
from uuid import UUID
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import AsyncSessionLocal

logger = structlog.get_logger(__name__)


class TenantSession:
    """
    Session wrapper that dynamically binds PostgreSQL transaction-local tenant context.
    Automatically re-establishes context on new transactions after commit() or rollback().
    """

    def __init__(self, session: AsyncSession, project_id: Union[UUID, str]):
        self._session = session
        self.project_id = str(project_id)
        self._context_set = False

    async def _ensure_context(self) -> None:
        """Enforce transaction-local set_config before any database interaction."""
        if not self._context_set:
            await self._session.execute(
                text("SELECT set_config('app.current_project_id', :pid, true);"),
                {"pid": self.project_id}
            )
            self._context_set = True

    async def execute(self, statement, *args, **kwargs):
        await self._ensure_context()
        return await self._session.execute(statement, *args, **kwargs)

    async def scalars(self, statement, *args, **kwargs):
        await self._ensure_context()
        return await self._session.scalars(statement, *args, **kwargs)

    async def scalar(self, statement, *args, **kwargs):
        await self._ensure_context()
        return await self._session.scalar(statement, *args, **kwargs)

    async def flush(self, *args, **kwargs):
        await self._ensure_context()
        return await self._session.flush(*args, **kwargs)

    async def refresh(self, *args, **kwargs):
        await self._ensure_context()
        return await self._session.refresh(*args, **kwargs)

    async def get(self, *args, **kwargs):
        await self._ensure_context()
        return await self._session.get(*args, **kwargs)

    def add(self, instance):
        return self._session.add(instance)

    def add_all(self, instances):
        return self._session.add_all(instances)

    async def delete(self, instance):
        await self._ensure_context()
        return await self._session.delete(instance)

    async def commit(self) -> None:
        """Ensure tenant context is bound, commit transaction, and reset context flag."""
        try:
            await self._ensure_context()
            await self._session.commit()
        finally:
            self._context_set = False

    async def rollback(self) -> None:
        """Rollback transaction and reset context flag."""
        try:
            await self._session.rollback()
        finally:
            self._context_set = False

    @asynccontextmanager
    async def begin(self):
        """Start an outer transaction, bind tenant context, and clear flag on exit."""
        try:
            async with self._session.begin() as tx:
                await self._ensure_context()
                yield tx
        finally:
            self._context_set = False

    @asynccontextmanager
    async def begin_nested(self):
        """Bind outer tenant context before opening a savepoint so savepoint rollback preserves it."""
        await self._ensure_context()
        async with self._session.begin_nested() as nested_tx:
            yield nested_tx

    async def close(self) -> None:
        """Close session cleanly."""
        await self._session.close()

    def __getattr__(self, name):
        return getattr(self._session, name)

    async def __aenter__(self):
        await self._ensure_context()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            await self.rollback()
        await self.close()


@asynccontextmanager
async def tenant_database_session(
    project_id: Union[UUID, str],
    session_factory=AsyncSessionLocal
) -> AsyncGenerator[TenantSession, None]:
    """
    Context manager yielding a TenantSession bound to project_id.
    Guarantees cleanup, rollback on exception, and connection return to pool.
    """
    async with session_factory() as raw_session:
        tenant_sess = TenantSession(raw_session, project_id)
        try:
            await tenant_sess._ensure_context()
            yield tenant_sess
        except Exception:
            await tenant_sess.rollback()
            raise
        finally:
            await tenant_sess.close()
