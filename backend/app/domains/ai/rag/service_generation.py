"""
Database operations for Tenant RAG generation tracking.
Provides atomic retrieval generation lookup and increment functions.
"""
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text


async def get_tenant_retrieval_generation(session: AsyncSession, project_id: UUID) -> int:
    """Returns the current monotonically increasing generation number for a project."""
    stmt = text("""
        SELECT retrieval_generation
        FROM public.tenant_rag_metadata
        WHERE project_id = :pid
    """)
    res = await session.execute(stmt, {"pid": str(project_id)})
    row = res.fetchone()
    if row is not None:
        return int(row[0])
    return 1


async def increment_tenant_retrieval_generation(session: AsyncSession, project_id: UUID) -> int:
    """Atomically increments the tenant generation on any document mutation."""
    stmt = text("""
        INSERT INTO public.tenant_rag_metadata (project_id, retrieval_generation, last_invalidation_at)
        VALUES (:pid, 2, NOW())
        ON CONFLICT (project_id) DO UPDATE
        SET retrieval_generation = public.tenant_rag_metadata.retrieval_generation + 1,
            last_invalidation_at = NOW()
        RETURNING retrieval_generation;
    """)
    res = await session.execute(stmt, {"pid": str(project_id)})
    val = res.scalar_one()
    return int(val)
