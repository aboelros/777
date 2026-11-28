"""Harden RLS on messages, operational tables, and 7 previously unhardened tables.

Revision ID: 2026_11_08_rls_hardening
Revises: 2026_11_08_scheduler_role
Create Date: 2026-11-08 12:00:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_08_rls_hardening"
down_revision: Union[str, None] = "2026_11_08_apps_webhooks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DIRECT_PROJECT_TABLES = [
    "messages", "conversation_history", "bot_activities", "integrations",
    "ai_trace_logs", "app_installations", "webhook_endpoints", "whatsapp_gateway_sessions",
]

UNPROTECTED_TABLES = [
    "ai_trace_logs", "developer_apps", "app_installations", "webhook_endpoints",
    "webhook_deliveries", "whatsapp_gateway_sessions", "whatsapp_gateway_keys",
]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Enable RLS and FORCE RLS on unprotected tables if they exist
    for tbl in UNPROTECTED_TABLES:
        op.execute(f"""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = '{tbl}') THEN
                    ALTER TABLE public.{tbl} ENABLE ROW LEVEL SECURITY;
                    ALTER TABLE public.{tbl} FORCE ROW LEVEL SECURITY;
                    REVOKE ALL ON TABLE public.{tbl} FROM anon, authenticated;
                END IF;
            END $$;
        """)

    # 2. Grant DML permissions on public schema to automio_app
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO automio_app;")

    # 3. Create tenant isolation policy on direct project_id tables
    for tbl in DIRECT_PROJECT_TABLES:
        op.execute(f"""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = '{tbl}') THEN
                    DROP POLICY IF EXISTS tenant_isolation_policy ON public.{tbl};
                    CREATE POLICY tenant_isolation_policy ON public.{tbl} FOR ALL
                        USING (project_id::text = current_setting('app.current_project_id', true))
                        WITH CHECK (project_id::text = current_setting('app.current_project_id', true));
                END IF;
            END $$;
        """)

    # 4. Create tenant and user isolation policies on projects
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'projects') THEN
                DROP POLICY IF EXISTS tenant_isolation_policy ON public.projects;
                DROP POLICY IF EXISTS projects_select_policy ON public.projects;
                DROP POLICY IF EXISTS projects_insert_policy ON public.projects;
                DROP POLICY IF EXISTS projects_update_policy ON public.projects;
                DROP POLICY IF EXISTS projects_delete_policy ON public.projects;

                CREATE POLICY projects_select_policy ON public.projects FOR SELECT TO automio_app USING (
                    current_setting('app.current_user_id', true) IS NOT NULL AND current_setting('app.current_user_id', true) != ''
                    AND (
                        owner_id::text = current_setting('app.current_user_id', true)
                        OR id IN (SELECT project_id FROM public.project_members WHERE user_id::text = current_setting('app.current_user_id', true))
                    )
                    AND (
                        current_setting('app.current_project_id', true) IS NULL OR current_setting('app.current_project_id', true) = ''
                        OR id::text = current_setting('app.current_project_id', true)
                    )
                );
                CREATE POLICY projects_insert_policy ON public.projects FOR INSERT TO automio_app WITH CHECK (
                    owner_id IS NOT NULL AND current_setting('app.current_user_id', true) IS NOT NULL
                    AND owner_id::text = current_setting('app.current_user_id', true)
                );
                CREATE POLICY projects_update_policy ON public.projects FOR UPDATE TO automio_app
                    USING (id::text = current_setting('app.current_project_id', true))
                    WITH CHECK (id::text = current_setting('app.current_project_id', true));
                CREATE POLICY projects_delete_policy ON public.projects FOR DELETE TO automio_app
                    USING (id::text = current_setting('app.current_project_id', true));
            END IF;
        END $$;
    """)

    # 5. Create user and tenant isolation policies on project_members
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'project_members') THEN
                DROP POLICY IF EXISTS project_members_select_policy ON public.project_members;
                DROP POLICY IF EXISTS project_members_insert_policy ON public.project_members;
                DROP POLICY IF EXISTS project_members_update_policy ON public.project_members;
                DROP POLICY IF EXISTS project_members_delete_policy ON public.project_members;

                CREATE POLICY project_members_select_policy ON public.project_members FOR SELECT TO automio_app USING (
                    (current_setting('app.current_user_id', true) IS NOT NULL AND user_id::text = current_setting('app.current_user_id', true))
                    OR (current_setting('app.current_project_id', true) IS NOT NULL AND project_id::text = current_setting('app.current_project_id', true))
                );
                CREATE POLICY project_members_insert_policy ON public.project_members FOR INSERT TO automio_app WITH CHECK (
                    current_setting('app.current_project_id', true) IS NOT NULL AND project_id::text = current_setting('app.current_project_id', true)
                );
                CREATE POLICY project_members_update_policy ON public.project_members FOR UPDATE TO automio_app USING (
                    current_setting('app.current_project_id', true) IS NOT NULL AND project_id::text = current_setting('app.current_project_id', true)
                );
                CREATE POLICY project_members_delete_policy ON public.project_members FOR DELETE TO automio_app USING (
                    current_setting('app.current_project_id', true) IS NOT NULL AND project_id::text = current_setting('app.current_project_id', true)
                );
            END IF;
        END $$;
    """)

    # 6. Relational isolation on webhook_deliveries & whatsapp_gateway_keys, and developer_apps hardening
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'webhook_deliveries') THEN
                DROP POLICY IF EXISTS tenant_isolation_policy ON public.webhook_deliveries;
                CREATE POLICY tenant_isolation_policy ON public.webhook_deliveries FOR ALL
                    USING (endpoint_id IN (SELECT id FROM public.webhook_endpoints WHERE project_id::text = current_setting('app.current_project_id', true)))
                    WITH CHECK (endpoint_id IN (SELECT id FROM public.webhook_endpoints WHERE project_id::text = current_setting('app.current_project_id', true)));
            END IF;

            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'whatsapp_gateway_keys') THEN
                DROP POLICY IF EXISTS tenant_isolation_policy ON public.whatsapp_gateway_keys;
                CREATE POLICY tenant_isolation_policy ON public.whatsapp_gateway_keys FOR ALL
                    USING (session_id IN (SELECT id FROM public.whatsapp_gateway_sessions WHERE project_id::text = current_setting('app.current_project_id', true)))
                    WITH CHECK (session_id IN (SELECT id FROM public.whatsapp_gateway_sessions WHERE project_id::text = current_setting('app.current_project_id', true)));
            END IF;

            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'developer_apps') THEN
                DROP POLICY IF EXISTS developer_apps_service_policy ON public.developer_apps;
                DROP POLICY IF EXISTS developer_apps_select_policy ON public.developer_apps;
                DROP POLICY IF EXISTS developer_apps_insert_policy ON public.developer_apps;
                DROP POLICY IF EXISTS developer_apps_update_policy ON public.developer_apps;
                DROP POLICY IF EXISTS developer_apps_delete_policy ON public.developer_apps;

                CREATE POLICY developer_apps_select_policy ON public.developer_apps FOR SELECT TO automio_app USING (
                    (current_setting('app.current_user_id', true) IS NOT NULL AND developer_id::text = current_setting('app.current_user_id', true))
                    OR (is_active = true)
                );
                CREATE POLICY developer_apps_insert_policy ON public.developer_apps FOR INSERT TO automio_app WITH CHECK (
                    developer_id IS NOT NULL AND current_setting('app.current_user_id', true) IS NOT NULL
                    AND developer_id::text = current_setting('app.current_user_id', true)
                );
                CREATE POLICY developer_apps_update_policy ON public.developer_apps FOR UPDATE TO automio_app USING (
                    current_setting('app.current_user_id', true) IS NOT NULL AND developer_id::text = current_setting('app.current_user_id', true)
                );
                CREATE POLICY developer_apps_delete_policy ON public.developer_apps FOR DELETE TO automio_app USING (
                    current_setting('app.current_user_id', true) IS NOT NULL AND developer_id::text = current_setting('app.current_user_id', true)
                );
            END IF;
        END $$;
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    for tbl in DIRECT_PROJECT_TABLES + ["webhook_deliveries", "whatsapp_gateway_keys"]:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_policy ON public.{tbl};")

    op.execute("""
        DO $$ BEGIN
            DROP POLICY IF EXISTS tenant_isolation_policy ON public.projects;
            DROP POLICY IF EXISTS projects_select_policy ON public.projects;
            DROP POLICY IF EXISTS projects_insert_policy ON public.projects;
            DROP POLICY IF EXISTS projects_update_policy ON public.projects;
            DROP POLICY IF EXISTS projects_delete_policy ON public.projects;

            DROP POLICY IF EXISTS project_members_select_policy ON public.project_members;
            DROP POLICY IF EXISTS project_members_insert_policy ON public.project_members;
            DROP POLICY IF EXISTS project_members_update_policy ON public.project_members;
            DROP POLICY IF EXISTS project_members_delete_policy ON public.project_members;

            DROP POLICY IF EXISTS developer_apps_service_policy ON public.developer_apps;
            DROP POLICY IF EXISTS developer_apps_select_policy ON public.developer_apps;
            DROP POLICY IF EXISTS developer_apps_insert_policy ON public.developer_apps;
            DROP POLICY IF EXISTS developer_apps_update_policy ON public.developer_apps;
            DROP POLICY IF EXISTS developer_apps_delete_policy ON public.developer_apps;
        END $$;
    """)

    for tbl in UNPROTECTED_TABLES:
        op.execute(f"""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = '{tbl}') THEN
                    ALTER TABLE public.{tbl} NO FORCE ROW LEVEL SECURITY;
                    ALTER TABLE public.{tbl} DISABLE ROW LEVEL SECURITY;
                END IF;
            END $$;
        """)
