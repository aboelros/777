"""Create discord_interaction_deliveries table with durable state machine, lease fencing, and RLS.

Revision ID: 2026_11_11_discord_dedup
Revises: 2026_11_11_tenant_rag_metadata
Create Date: 2026-11-11 17:30:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_11_discord_dedup"
down_revision: Union[str, None] = "2026_11_11_tenant_rag_metadata"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # Each DDL statement is executed individually to prevent asyncpg multi-statement failure
    op.execute("""
        CREATE TABLE public.discord_interaction_deliveries (
            interaction_id VARCHAR(64) PRIMARY KEY,
            status VARCHAR(20) NOT NULL DEFAULT 'PROCESSING',
            claim_generation BIGINT NOT NULL DEFAULT 1,
            lease_timeout TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '60 seconds'),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE INDEX ix_discord_interaction_created_at 
        ON public.discord_interaction_deliveries (created_at)
    """)

    op.execute("""
        CREATE INDEX ix_discord_interaction_status_lease 
        ON public.discord_interaction_deliveries (status, lease_timeout)
    """)

    op.execute("""
        ALTER TABLE public.discord_interaction_deliveries ENABLE ROW LEVEL SECURITY
    """)

    op.execute("""
        CREATE POLICY discord_dedup_app_policy ON public.discord_interaction_deliveries 
        FOR ALL TO automio_app 
        USING (true) 
        WITH CHECK (true)
    """)

    op.execute("""
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.discord_interaction_deliveries TO automio_app
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP TABLE IF EXISTS public.discord_interaction_deliveries CASCADE")
