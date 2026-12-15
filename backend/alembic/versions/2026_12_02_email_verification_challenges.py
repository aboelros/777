"""Add user_email_verifications table for post-manual-invitation email verification.

Revision ID: 2026_12_02_email_verify
Revises: 2026_12_02_invite_delivery_mode
Create Date: 2026-12-02
"""

from alembic import op

revision = "2026_12_02_email_verify"
down_revision = "2026_12_02_invite_delivery_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.user_email_verifications (
            id UUID PRIMARY KEY,
            user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
            email VARCHAR(255) NOT NULL,
            token_hash VARCHAR(64) NOT NULL UNIQUE,
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            expires_at TIMESTAMPTZ NOT NULL,
            consumed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_user_email_verif_user ON public.user_email_verifications (user_id);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_user_email_verif_status ON public.user_email_verifications (status);")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_email_verif_active_user "
        "ON public.user_email_verifications (user_id) WHERE status = 'pending';"
    )
    op.execute("ALTER TABLE public.user_email_verifications ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE public.user_email_verifications FORCE ROW LEVEL SECURITY;")
    op.execute("REVOKE ALL ON TABLE public.user_email_verifications FROM PUBLIC;")
    op.execute(
        """
        DO $$
        DECLARE
            v_role text;
        BEGIN
            FOREACH v_role IN ARRAY ARRAY['automio_scheduler', 'anon', 'authenticated', 'service_role'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
                    EXECUTE format('REVOKE ALL ON TABLE public.user_email_verifications FROM %I', v_role);
                END IF;
            END LOOP;

            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_app') THEN
                GRANT SELECT, INSERT, UPDATE ON TABLE public.user_email_verifications TO automio_app;
                REVOKE DELETE ON TABLE public.user_email_verifications FROM automio_app;
                IF NOT EXISTS (
                    SELECT 1 FROM pg_policies
                    WHERE schemaname = 'public' AND tablename = 'user_email_verifications' AND policyname = 'rls_user_email_verifications_app'
                ) THEN
                    CREATE POLICY rls_user_email_verifications_app ON public.user_email_verifications
                        FOR ALL TO automio_app USING (true) WITH CHECK (true);
                END IF;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS public.user_email_verifications;")