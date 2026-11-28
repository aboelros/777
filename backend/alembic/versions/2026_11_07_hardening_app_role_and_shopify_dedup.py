"""Dedicated Application Role and Shopify Webhook Deduplication.

Revision ID: 2026_11_07_hardening
Revises: 2026_11_07_wa_sessions
Create Date: 2026-11-07 16:30:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_07_hardening"
down_revision: Union[str, None] = "2026_11_07_wa_sessions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    if is_postgres:
        # 1. Provision dedicated non-superuser application role automio_app
        op.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_app') THEN
                    CREATE ROLE automio_app WITH LOGIN PASSWORD 'automio_app_secure_pass'
                        NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
                ELSE
                    ALTER ROLE automio_app WITH
                        NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
                END IF;
            END
            $$;
        """)

        # 2. Grant least-privilege permissions on schema public
        op.execute("GRANT USAGE ON SCHEMA public TO automio_app;")
        op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO automio_app;")
        op.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO automio_app;")
        op.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO automio_app;")
        op.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO automio_app;")
        op.execute("""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'supabase_admin') THEN
                    BEGIN
                        ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO automio_app;
                        ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO automio_app;
                    EXCEPTION WHEN OTHERS THEN
                        NULL;
                    END;
                END IF;
            END
            $$;
        """)

        # 3. Create or restore durable shopify_webhook_deliveries table
        op.execute("""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'shopify_webhook_deliveries_archived') THEN
                    ALTER TABLE public.shopify_webhook_deliveries_archived RENAME TO shopify_webhook_deliveries;
                ELSIF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'shopify_webhook_deliveries') THEN
                    CREATE TABLE public.shopify_webhook_deliveries (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        project_id UUID NOT NULL REFERENCES public.projects(id) ON DELETE CASCADE,
                        delivery_id VARCHAR(255) NOT NULL,
                        topic VARCHAR(100),
                        created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                        CONSTRAINT uq_shopify_webhook_project_delivery UNIQUE (project_id, delivery_id)
                    );
                END IF;
            END
            $$;
        """)
        op.execute("CREATE INDEX IF NOT EXISTS idx_shopify_delivery_proj ON public.shopify_webhook_deliveries (project_id);")

        # 4. Enforce Row-Level Security on shopify_webhook_deliveries
        op.execute("ALTER TABLE public.shopify_webhook_deliveries ENABLE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE public.shopify_webhook_deliveries FORCE ROW LEVEL SECURITY;")
        op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON public.shopify_webhook_deliveries;")
        op.execute("""
            CREATE POLICY tenant_isolation_policy ON public.shopify_webhook_deliveries
                FOR ALL USING (project_id::text = current_setting('app.current_project_id', true));
        """)

        # 5. Grant DML on shopify_webhook_deliveries to automio_app
        op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.shopify_webhook_deliveries TO automio_app;")


def downgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    if is_postgres:
        # Non-destructive archive: preserve delivery history and replay protection
        op.execute("""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'shopify_webhook_deliveries') THEN
                    ALTER TABLE public.shopify_webhook_deliveries RENAME TO shopify_webhook_deliveries_archived;
                END IF;
            END
            $$;
        """)
        op.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM automio_app;")
        op.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE USAGE, SELECT ON SEQUENCES FROM automio_app;")
        op.execute("""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'supabase_admin') THEN
                    BEGIN
                        ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA public REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM automio_app;
                        ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA public REVOKE USAGE, SELECT ON SEQUENCES FROM automio_app;
                    EXCEPTION WHEN OTHERS THEN
                        NULL;
                    END;
                END IF;
            END
            $$;
        """)
