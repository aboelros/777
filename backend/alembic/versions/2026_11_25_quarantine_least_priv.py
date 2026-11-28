"""Enforce least-privilege SELECT and INSERT grants on customer_profiles_migration_quarantine.

Revision ID: 2026_11_25_quarantine_least_priv
Revises: 2026_11_25_dispatch_lease_token
Create Date: 2026_11_25 21:05:00.000000
"""

from typing import Sequence, Union
from alembic import op


revision: str = "2026_11_25_quarantine_least_priv"
down_revision: Union[str, None] = "2026_11_25_dispatch_lease_token"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Revoke default UPDATE/DELETE privileges and retain SELECT/INSERT for automio_app."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        "REVOKE UPDATE, DELETE ON public.customer_profiles_migration_quarantine FROM automio_app"
    )
    op.execute(
        "GRANT SELECT, INSERT ON public.customer_profiles_migration_quarantine TO automio_app"
    )


def downgrade() -> None:
    """Restore prior default privileges on customer_profiles_migration_quarantine."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON public.customer_profiles_migration_quarantine TO automio_app"
    )
