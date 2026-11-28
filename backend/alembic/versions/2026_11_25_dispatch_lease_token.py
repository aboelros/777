"""Add lease_token column and align status default on ai_dispatch_intents.

Revision ID: 2026_11_25_dispatch_lease_token
Revises: 2026_11_24_takeover_quarantine
Create Date: 2026-11-25 19:40:00.000000
"""

from typing import Sequence, Union
from alembic import op


revision: str = "2026_11_25_dispatch_lease_token"
down_revision: Union[str, None] = "2026_11_24_takeover_quarantine"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add nullable lease_token VARCHAR(64) and reconcile status default to AUTHORIZED."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        "ALTER TABLE public.ai_dispatch_intents "
        "ADD COLUMN IF NOT EXISTS lease_token VARCHAR(64) NULL"
    )
    op.execute(
        "ALTER TABLE public.ai_dispatch_intents "
        "ALTER COLUMN status SET DEFAULT 'AUTHORIZED'"
    )


def downgrade() -> None:
    """Restore status default to PENDING and remove lease_token column."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        "ALTER TABLE public.ai_dispatch_intents "
        "ALTER COLUMN status SET DEFAULT 'PENDING'"
    )
    op.execute(
        "ALTER TABLE public.ai_dispatch_intents "
        "DROP COLUMN IF EXISTS lease_token"
    )
