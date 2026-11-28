"""Provision automio_scheduler role and discovery policies for background tasks.

Revision ID: 2026_11_08_scheduler_role
Revises: 2026_11_07_ai_tokens
Create Date: 2026-11-08 00:50:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_08_scheduler_role"
down_revision: Union[str, None] = "2026_11_07_ai_tokens"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    if is_postgres:
        op.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_scheduler') THEN
                    CREATE ROLE automio_scheduler WITH LOGIN PASSWORD 'scheduler_local_pwd_123' 
                        NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
                ELSE
                    ALTER ROLE automio_scheduler WITH 
                        NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
                END IF;
            END
            $$;
        """)

        op.execute("GRANT USAGE ON SCHEMA public TO automio_scheduler;")

        # Least-privilege column-level discovery grants
        # Explicitly excludes sensitive columns: config, extra_data, settings, credentials
        op.execute("""
            GRANT SELECT (id, name, is_active, project_code) 
            ON public.projects TO automio_scheduler;
        """)
        op.execute("""
            GRANT SELECT (id, project_id, provider, status) 
            ON public.integrations TO automio_scheduler;
        """)

        op.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_policies 
                    WHERE schemaname = 'public' 
                    AND tablename = 'projects' 
                    AND policyname = 'scheduler_discovery_projects'
                ) THEN
                    CREATE POLICY scheduler_discovery_projects ON public.projects
                        FOR SELECT
                        TO automio_scheduler
                        USING (is_active = true);
                END IF;

                IF NOT EXISTS (
                    SELECT 1 FROM pg_policies 
                    WHERE schemaname = 'public' 
                    AND tablename = 'integrations' 
                    AND policyname = 'scheduler_discovery_integrations'
                ) THEN
                    CREATE POLICY scheduler_discovery_integrations ON public.integrations
                        FOR SELECT
                        TO automio_scheduler
                        USING (status = 'CONNECTED');
                END IF;

                IF NOT EXISTS (
                    SELECT 1 FROM pg_policies 
                    WHERE schemaname = 'public' 
                    AND tablename = 'orders' 
                    AND policyname = 'tenant_isolation_policy'
                ) THEN
                    CREATE POLICY tenant_isolation_policy ON public.orders
                        FOR ALL
                        USING (project_id::text = current_setting('app.current_project_id', true));
                END IF;

                IF NOT EXISTS (
                    SELECT 1 FROM pg_policies 
                    WHERE schemaname = 'public' 
                    AND tablename = 'customer_profiles' 
                    AND policyname = 'tenant_isolation_policy'
                ) THEN
                    CREATE POLICY tenant_isolation_policy ON public.customer_profiles
                        FOR ALL
                        USING (project_id::text = current_setting('app.current_project_id', true));
                END IF;
            END
            $$;
        """)


def downgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    if is_postgres:
        op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON public.orders;")
        op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON public.customer_profiles;")
        op.execute("DROP POLICY IF EXISTS scheduler_discovery_projects ON public.projects;")
        op.execute("DROP POLICY IF EXISTS scheduler_discovery_integrations ON public.integrations;")
        op.execute("REVOKE ALL ON public.projects FROM automio_scheduler;")
        op.execute("REVOKE ALL ON public.integrations FROM automio_scheduler;")
        op.execute("REVOKE USAGE ON SCHEMA public FROM automio_scheduler;")
        # Strategy B: Do not drop the cluster-level role automio_scheduler to prevent invalidating
        # DBA-provisioned credentials or breaking poolers during application schema rollbacks.
