"""Isolate developer credentials with view and verification function.

Revision ID: 2026_11_11_dev_creds_iso
Revises: 2026_11_08_rag_knowledge_engine
Create Date: 2026-11-11 01:30:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_11_dev_creds_iso"
down_revision: Union[str, None] = "2026_11_08_rag_knowledge_engine"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Update SELECT policy on developer_apps
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'developer_apps') THEN
                DROP POLICY IF EXISTS developer_apps_select_policy ON public.developer_apps;
                
                CREATE POLICY developer_apps_select_policy ON public.developer_apps FOR SELECT TO automio_app USING (
                    current_setting('app.current_user_id', true) IS NOT NULL 
                    AND developer_id::text = current_setting('app.current_user_id', true)
                );
            END IF;
        END $$;
    """)

    # 2. Create public catalog view
    op.execute("""
        CREATE OR REPLACE VIEW public.developer_apps_catalog AS
            SELECT 
                id,
                developer_id,
                name,
                description,
                website_url,
                is_active,
                created_at,
                updated_at
            FROM public.developer_apps
            WHERE is_active = true;
    """)

    # 3. Grant access on catalog view to automio_app
    op.execute("GRANT SELECT ON public.developer_apps_catalog TO automio_app;")

    # 4. Create secure key verification function
    op.execute("""
        CREATE OR REPLACE FUNCTION public.verify_developer_app_key(p_api_key text)
        RETURNS TABLE (
            id uuid,
            developer_id uuid,
            name varchar,
            description varchar,
            website_url varchar,
            is_active boolean,
            created_at timestamptz,
            updated_at timestamptz
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public, pg_temp
        AS $$
        BEGIN
            RETURN QUERY
            SELECT 
                d.id,
                d.developer_id,
                d.name,
                d.description,
                d.website_url,
                d.is_active,
                d.created_at,
                d.updated_at
            FROM public.developer_apps d
            WHERE d.api_key = p_api_key 
              AND d.is_active = true;
        END;
        $$;
    """)

    # 5. Privileges on function
    op.execute("REVOKE EXECUTE ON FUNCTION public.verify_developer_app_key(text) FROM PUBLIC;")
    op.execute("GRANT EXECUTE ON FUNCTION public.verify_developer_app_key(text) TO automio_app;")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP FUNCTION IF EXISTS public.verify_developer_app_key(text);")
    op.execute("DROP VIEW IF EXISTS public.developer_apps_catalog;")

    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'developer_apps') THEN
                DROP POLICY IF EXISTS developer_apps_select_policy ON public.developer_apps;
                CREATE POLICY developer_apps_select_policy ON public.developer_apps FOR SELECT TO automio_app USING (
                    (current_setting('app.current_user_id', true) IS NOT NULL AND developer_id::text = current_setting('app.current_user_id', true))
                    OR (is_active = true)
                );
            END IF;
        END $$;
    """)
