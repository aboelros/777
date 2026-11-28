"""Create tenant_rag_metadata table with RLS and generation tracking.

Revision ID: 2026_11_11_tenant_rag_metadata
Revises: 2026_11_11_dev_creds_iso
Create Date: 2026-11-11 13:00:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_11_tenant_rag_metadata"
down_revision: Union[str, None] = "2026_11_11_dev_creds_iso"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Create table
    op.execute("""
        CREATE TABLE IF NOT EXISTS public.tenant_rag_metadata (
            project_id UUID PRIMARY KEY REFERENCES public.projects(id) ON DELETE CASCADE,
            retrieval_generation BIGINT NOT NULL DEFAULT 1,
            last_invalidation_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)

    # 2. Enable RLS and Force RLS
    op.execute("ALTER TABLE public.tenant_rag_metadata ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE public.tenant_rag_metadata FORCE ROW LEVEL SECURITY;")

    # 3. Grants for automio_app
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.tenant_rag_metadata TO automio_app;")

    # 4. RLS Policy
    op.execute("DROP POLICY IF EXISTS tenant_isolation_rag_metadata ON public.tenant_rag_metadata;")
    op.execute("""
        CREATE POLICY tenant_isolation_rag_metadata ON public.tenant_rag_metadata
            FOR ALL
            TO automio_app
            USING (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
            WITH CHECK (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid);
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP POLICY IF EXISTS tenant_isolation_rag_metadata ON public.tenant_rag_metadata;")
    op.execute("REVOKE ALL ON public.tenant_rag_metadata FROM automio_app;")
    op.execute("DROP TABLE IF EXISTS public.tenant_rag_metadata CASCADE;")
