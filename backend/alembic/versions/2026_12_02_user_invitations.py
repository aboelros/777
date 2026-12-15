"""Add user_invitations table for admin-controlled invitation onboarding.

Revision ID: 2026_12_02_user_invitations
Revises: 2026_12_01_integration_ctrl
Create Date: 2026-12-02
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "2026_12_02_user_invitations"
down_revision = "2026_12_01_integration_ctrl"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS user_invitations (
            id UUID PRIMARY KEY,
            email VARCHAR(255) NOT NULL,
            name VARCHAR(255),
            role VARCHAR(50) NOT NULL DEFAULT 'user',
            token_hash VARCHAR(64) NOT NULL UNIQUE,
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            created_by_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
            consumed_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            consumed_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_user_invitations_email ON user_invitations (lower(email));")
    op.execute("CREATE INDEX IF NOT EXISTS idx_user_invitations_status ON user_invitations (status);")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_invitations_active_email "
        "ON user_invitations (lower(email)) WHERE status = 'pending';"
    )
    op.execute("ALTER TABLE public.user_invitations ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE public.user_invitations FORCE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS user_invitations_app_policy ON public.user_invitations;")
    op.execute("REVOKE ALL ON TABLE public.user_invitations FROM PUBLIC;")
    op.execute(
        """
        DO $$
        DECLARE
            v_role text;
        BEGIN
            FOREACH v_role IN ARRAY ARRAY['automio_scheduler', 'anon', 'authenticated', 'service_role'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
                    EXECUTE format('REVOKE ALL ON TABLE public.user_invitations FROM %I', v_role);
                END IF;
            END LOOP;

            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_app') THEN
                GRANT SELECT, INSERT, UPDATE ON TABLE public.user_invitations TO automio_app;
                REVOKE DELETE ON TABLE public.user_invitations FROM automio_app;
                IF NOT EXISTS (
                    SELECT 1 FROM pg_policies
                    WHERE schemaname = 'public' AND tablename = 'user_invitations' AND policyname = 'rls_user_invitations_app'
                ) THEN
                    CREATE POLICY rls_user_invitations_app ON public.user_invitations
                        FOR ALL TO automio_app USING (true) WITH CHECK (true);
                END IF;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS user_invitations;")
