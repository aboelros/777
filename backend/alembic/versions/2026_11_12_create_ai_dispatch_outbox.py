"""Create ai_dispatch_outbox table for durable AI task execution and RLS.

Revision ID: 2026_11_12_ai_dispatch_outbox
Revises: 2026_11_11_discord_dedup
Create Date: 2026-11-12 10:00:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_12_ai_dispatch_outbox"
down_revision: Union[str, None] = "2026_11_11_discord_dedup"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("CREATE TABLE IF NOT EXISTS public.alembic_version (version_num VARCHAR(64) NOT NULL PRIMARY KEY);")
    op.execute("ALTER TABLE public.alembic_version ALTER COLUMN version_num TYPE VARCHAR(64);")

    op.execute("""
        CREATE TABLE IF NOT EXISTS public.ai_dispatch_outbox (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            project_id UUID NOT NULL,
            message_id UUID NOT NULL,
            dedup_key VARCHAR(128) NOT NULL UNIQUE,
            status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
            attempts INT NOT NULL DEFAULT 0,
            last_error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_ai_dispatch_outbox_status 
        ON public.ai_dispatch_outbox (status, created_at)
    """)

    op.execute("""
        ALTER TABLE public.ai_dispatch_outbox ENABLE ROW LEVEL SECURITY
    """)

    op.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_policies 
                WHERE tablename = 'ai_dispatch_outbox' AND policyname = 'ai_dispatch_outbox_app_policy'
            ) THEN
                CREATE POLICY ai_dispatch_outbox_app_policy ON public.ai_dispatch_outbox 
                FOR ALL TO automio_app 
                USING (true) 
                WITH CHECK (true);
            END IF;
        END $$;
    """)

    op.execute("""
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.ai_dispatch_outbox TO automio_app
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP TABLE IF EXISTS public.ai_dispatch_outbox CASCADE")
