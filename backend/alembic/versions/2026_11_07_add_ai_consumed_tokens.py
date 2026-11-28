"""Add ai_consumed_tokens for distributed single-use outbound token guarantees.

Revision ID: 2026_11_07_ai_tokens
Revises: 2026_11_07_hardening
Create Date: 2026-11-07 23:30:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_07_ai_tokens"
down_revision: Union[str, None] = "2026_11_07_hardening"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    if is_postgres:
        op.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'ai_consumed_tokens') THEN
                    CREATE TABLE public.ai_consumed_tokens (
                        token_id VARCHAR(64) PRIMARY KEY,
                        project_id UUID NOT NULL REFERENCES public.projects(id) ON DELETE CASCADE,
                        customer_id UUID NOT NULL REFERENCES public.customer_profiles(id) ON DELETE CASCADE,
                        channel VARCHAR(32) NOT NULL,
                        takeover_version INT NOT NULL,
                        consumed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                        expires_at TIMESTAMP WITH TIME ZONE NOT NULL
                    );
                END IF;
            END
            $$;
        """)

        op.execute("CREATE INDEX IF NOT EXISTS idx_ai_consumed_tokens_proj ON public.ai_consumed_tokens (project_id);")
        op.execute("CREATE INDEX IF NOT EXISTS idx_ai_consumed_tokens_exp ON public.ai_consumed_tokens (expires_at);")

        op.execute("ALTER TABLE public.ai_consumed_tokens ENABLE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE public.ai_consumed_tokens FORCE ROW LEVEL SECURITY;")

        op.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_policies 
                    WHERE schemaname = 'public' 
                    AND tablename = 'ai_consumed_tokens' 
                    AND policyname = 'rls_ai_consumed_tokens_tenant'
                ) THEN
                    CREATE POLICY rls_ai_consumed_tokens_tenant ON public.ai_consumed_tokens
                        FOR ALL
                        TO automio_app
                        USING (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
                        WITH CHECK (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid);
                END IF;
            END
            $$;
        """)

        op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.ai_consumed_tokens TO automio_app;")


def downgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    if is_postgres:
        op.execute("DROP TABLE IF EXISTS public.ai_consumed_tokens CASCADE;")
