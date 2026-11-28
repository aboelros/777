"""Add SENT to chk_dispatch_intent_status on ai_dispatch_intents.

Revision ID: 2026_11_26_dispatch_intent_sent_chk
Revises: 2026_11_25_quarantine_least_priv
Create Date: 2026-11-26 01:35:00.000000
"""

from typing import Sequence, Union
from alembic import op


revision: str = "2026_11_26_dispatch_intent_sent_chk"
down_revision: Union[str, None] = "2026_11_25_quarantine_least_priv"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Include DispatchIntentStatus.SENT in chk_dispatch_intent_status."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        "ALTER TABLE public.ai_dispatch_intents "
        "DROP CONSTRAINT IF EXISTS chk_dispatch_intent_status"
    )
    op.execute(
        """
        ALTER TABLE public.ai_dispatch_intents
        ADD CONSTRAINT chk_dispatch_intent_status CHECK (
            status IN (
                'PENDING', 'AUTHORIZED', 'DISPATCHING', 'PROVIDER_ACCEPTED',
                'SENT', 'DELIVERY_CONFIRMED', 'DELIVERY_FAILED',
                'SENT_POST_TAKEOVER_RACE', 'FAILED',
                'CANCELLED_TAKEOVER_SUPERSEDED', 'UNCERTAIN',
                'MANUAL_RECONCILIATION_REQUIRED'
            )
        )
        """
    )


def downgrade() -> None:
    """Normalize SENT rows to PROVIDER_ACCEPTED and restore prior CHECK constraint."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        "UPDATE public.ai_dispatch_intents "
        "SET status = 'PROVIDER_ACCEPTED' WHERE status = 'SENT'"
    )
    op.execute(
        "ALTER TABLE public.ai_dispatch_intents "
        "DROP CONSTRAINT IF EXISTS chk_dispatch_intent_status"
    )
    op.execute(
        """
        ALTER TABLE public.ai_dispatch_intents
        ADD CONSTRAINT chk_dispatch_intent_status CHECK (
            status IN (
                'PENDING', 'AUTHORIZED', 'DISPATCHING', 'PROVIDER_ACCEPTED',
                'DELIVERY_CONFIRMED', 'DELIVERY_FAILED',
                'SENT_POST_TAKEOVER_RACE', 'FAILED',
                'CANCELLED_TAKEOVER_SUPERSEDED', 'UNCERTAIN',
                'MANUAL_RECONCILIATION_REQUIRED'
            )
        )
        """
    )
