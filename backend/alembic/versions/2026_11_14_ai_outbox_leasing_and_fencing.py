"""Add leasing, claim generation, and retry scheduling to ai_dispatch_outbox.

Revision ID: 2026_11_14_ai_outbox_leasing_and_fencing
Revises: 2026_11_12_ai_dispatch_outbox
Create Date: 2026-11-14 12:00:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_14_ai_outbox_leasing_and_fencing"
down_revision: Union[str, None] = "2026_11_12_ai_dispatch_outbox"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("""
        ALTER TABLE public.ai_dispatch_outbox
        ADD COLUMN IF NOT EXISTS claim_generation BIGINT NOT NULL DEFAULT 1,
        ADD COLUMN IF NOT EXISTS lease_timeout TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '60 seconds'),
        ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_ai_dispatch_outbox_lease
        ON public.ai_dispatch_outbox (status, lease_timeout, next_attempt_at);
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP INDEX IF EXISTS public.ix_ai_dispatch_outbox_lease;")
    op.execute("""
        ALTER TABLE public.ai_dispatch_outbox
        DROP COLUMN IF EXISTS next_attempt_at,
        DROP COLUMN IF EXISTS lease_timeout,
        DROP COLUMN IF EXISTS claim_generation;
    """)
