"""Add delivery_mode column to user_invitations for manual vs email onboarding.

Revision ID: 2026_12_02_invite_delivery_mode
Revises: 2026_12_02_user_invitations
Create Date: 2026-12-02
"""

from alembic import op

revision = "2026_12_02_invite_delivery_mode"
down_revision = "2026_12_02_user_invitations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE public.user_invitations "
        "ADD COLUMN IF NOT EXISTS delivery_mode VARCHAR(16) NOT NULL DEFAULT 'email';"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE public.user_invitations DROP COLUMN IF EXISTS delivery_mode;")
