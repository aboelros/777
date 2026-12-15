"""Create persistent, database-enforced immutable admin_audit_logs table.

Revision ID: 2026_12_03_admin_audit
Revises: 2026_12_02_email_verify
Create Date: 2026-12-03
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "2026_12_03_admin_audit"
down_revision = "2026_12_02_email_verify"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_audit_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("actor_id", sa.String(length=255), nullable=False),
        sa.Column("action", sa.String(length=100), nullable=False),
        sa.Column("target", sa.String(length=255), nullable=True),
        sa.Column("outcome", sa.String(length=32), nullable=False, server_default="success"),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("safe_metadata", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_admin_audit_logs_actor_id", "admin_audit_logs", ["actor_id"])
    op.create_index("ix_admin_audit_logs_action", "admin_audit_logs", ["action"])
    op.create_index("ix_admin_audit_logs_created_at", "admin_audit_logs", ["created_at"])
    op.create_index("idx_admin_audit_logs_created_at_id", "admin_audit_logs", ["created_at", "id"])

    # Database-layer append-only immutability trigger (blocks UPDATE and DELETE for all roles)
    op.execute(
        """
        CREATE OR REPLACE FUNCTION protect_admin_audit_logs_immutability()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'admin_audit_logs is append-only and immutable (operation: %)', TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_protect_admin_audit_logs_immutability
        BEFORE UPDATE OR DELETE ON public.admin_audit_logs
        FOR EACH ROW
        EXECUTE FUNCTION protect_admin_audit_logs_immutability();
        """
    )

    # Row-Level Security & least-privilege grants for automio_app (append-only: SELECT + INSERT only)
    op.execute("ALTER TABLE public.admin_audit_logs ENABLE ROW LEVEL SECURITY;")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_app') THEN
                REVOKE ALL ON TABLE public.admin_audit_logs FROM automio_app;
                GRANT SELECT, INSERT ON TABLE public.admin_audit_logs TO automio_app;

                DROP POLICY IF EXISTS admin_audit_logs_select_app ON public.admin_audit_logs;
                CREATE POLICY admin_audit_logs_select_app
                    ON public.admin_audit_logs
                    FOR SELECT
                    TO automio_app
                    USING (true);

                DROP POLICY IF EXISTS admin_audit_logs_insert_app ON public.admin_audit_logs;
                CREATE POLICY admin_audit_logs_insert_app
                    ON public.admin_audit_logs
                    FOR INSERT
                    TO automio_app
                    WITH CHECK (true);
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    # Deliberate data-destructive operation: never run as part of ordinary application rollback.
    op.execute("DROP TRIGGER IF EXISTS trg_protect_admin_audit_logs_immutability ON public.admin_audit_logs;")
    op.execute("DROP FUNCTION IF EXISTS protect_admin_audit_logs_immutability();")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_app') THEN
                DROP POLICY IF EXISTS admin_audit_logs_select_app ON public.admin_audit_logs;
                DROP POLICY IF EXISTS admin_audit_logs_insert_app ON public.admin_audit_logs;
            END IF;
        END
        $$;
        """
    )
    op.drop_index("idx_admin_audit_logs_created_at_id", table_name="admin_audit_logs")
    op.drop_index("ix_admin_audit_logs_created_at", table_name="admin_audit_logs")
    op.drop_index("ix_admin_audit_logs_action", table_name="admin_audit_logs")
    op.drop_index("ix_admin_audit_logs_actor_id", table_name="admin_audit_logs")
    op.drop_table("admin_audit_logs")
