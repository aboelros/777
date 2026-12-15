"""Add integration control center policy and audit tables with RLS.

Revision ID: 2026_12_01_integration_ctrl
Revises: 2026_11_27_outbox_rls_hardening
Create Date: 2026-12-01
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "2026_12_01_integration_ctrl"
down_revision = "2026_11_27_outbox_rls_hardening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "integration_global_policies",
        sa.Column("provider", sa.String(length=50), primary_key=True),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("updated_by", sa.String(length=255), nullable=False, server_default="system"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "integration_account_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("updated_by", sa.String(length=255), nullable=False, server_default="system"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("project_id", "provider", name="uq_integration_account_policy_proj_prov"),
    )
    op.create_index("idx_integration_account_policy_proj_prov", "integration_account_policies", ["project_id", "provider"])

    op.create_table(
        "integration_policy_audit_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("admin_actor", sa.String(length=255), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("scope", sa.String(length=32), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True),
        sa.Column("previous_enabled", sa.Boolean(), nullable=True),
        sa.Column("new_enabled", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_integration_policy_audit_logs_provider", "integration_policy_audit_logs", ["provider"])
    op.create_index("ix_integration_policy_audit_logs_project_id", "integration_policy_audit_logs", ["project_id"])
    op.create_index("ix_integration_policy_audit_logs_created_at", "integration_policy_audit_logs", ["created_at"])

    # Enable and force RLS on per-account policies
    op.execute("ALTER TABLE public.integration_account_policies ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE public.integration_account_policies FORCE ROW LEVEL SECURITY;")
    op.execute("""
        CREATE POLICY rls_integration_account_policies_tenant
        ON public.integration_account_policies
        FOR ALL TO automio_app
        USING (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
        WITH CHECK (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid);
    """)

    # Least-privilege ACLs: revoke broad access first, then grant exact operational privileges
    op.execute("""
        REVOKE ALL ON TABLE
            public.integration_global_policies,
            public.integration_account_policies,
            public.integration_policy_audit_logs
        FROM PUBLIC, automio_scheduler;
    """)
    op.execute("""
        DO $$
        DECLARE
            v_role text;
            v_tbl text;
        BEGIN
            FOREACH v_role IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
                    FOREACH v_tbl IN ARRAY ARRAY[
                        'integration_global_policies',
                        'integration_account_policies',
                        'integration_policy_audit_logs'
                    ] LOOP
                        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM %I', v_tbl, v_role);
                    END LOOP;
                END IF;
            END LOOP;
        END $$;
    """)

    # automio_app: CRUD without DELETE on policy tables; append-only (SELECT, INSERT) on audit logs
    op.execute("GRANT SELECT, INSERT, UPDATE ON public.integration_global_policies TO automio_app;")
    op.execute("REVOKE DELETE ON public.integration_global_policies FROM automio_app;")

    op.execute("GRANT SELECT, INSERT, UPDATE ON public.integration_account_policies TO automio_app;")
    op.execute("REVOKE DELETE ON public.integration_account_policies FROM automio_app;")

    op.execute("GRANT SELECT, INSERT ON public.integration_policy_audit_logs TO automio_app;")
    op.execute("REVOKE UPDATE, DELETE ON public.integration_policy_audit_logs FROM automio_app;")

    # automio_scheduler: read-only global policy check for scheduler discovery (e.g., sync_shopify_orders)
    op.execute("GRANT SELECT ON public.integration_global_policies TO automio_scheduler;")

    # Seed initial Beta defaults (WhatsApp & Instagram enabled; others disabled by default)
    op.execute("""
        INSERT INTO public.integration_global_policies (provider, is_enabled, updated_by, reason) VALUES
        ('whatsapp', true, 'system', 'Initial Beta default: enabled'),
        ('instagram', true, 'system', 'Initial Beta default: enabled'),
        ('facebook', false, 'system', 'Initial Beta default: disabled'),
        ('shopify', false, 'system', 'Initial Beta default: disabled'),
        ('tiktok', false, 'system', 'Initial Beta default: disabled'),
        ('telegram', false, 'system', 'Initial Beta default: disabled'),
        ('discord', false, 'system', 'Initial Beta default: disabled')
        ON CONFLICT (provider) DO NOTHING;
    """)


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS rls_integration_account_policies_tenant ON public.integration_account_policies;")
    op.drop_table("integration_policy_audit_logs")
    op.drop_index("idx_integration_account_policy_proj_prov", table_name="integration_account_policies")
    op.drop_table("integration_account_policies")
    op.drop_table("integration_global_policies")
