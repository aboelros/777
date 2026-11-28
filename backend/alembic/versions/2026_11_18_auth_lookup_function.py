"""Create narrow SECURITY DEFINER function for unauthenticated user login lookup.

Revision ID: 2026_11_18_auth_lookup_function
Revises: 2026_11_17_auth_rls_remediation
Create Date: 2026-11-18 02:30:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_18_auth_lookup_function"
down_revision: Union[str, None] = "2026_11_17_auth_rls_remediation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Create narrow SECURITY DEFINER function
    op.execute("""
        CREATE OR REPLACE FUNCTION public.auth_lookup_user_by_email(p_email text)
        RETURNS TABLE (
            id uuid,
            email character varying,
            password_hash character varying,
            role public.userrole,
            is_active boolean
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path TO 'pg_catalog', 'public', 'pg_temp'
        AS $$
        DECLARE
            v_clean_email text;
            v_count integer;
        BEGIN
            IF p_email IS NULL THEN
                RETURN;
            END IF;

            v_clean_email := lower(trim(p_email));
            IF v_clean_email = '' THEN
                RETURN;
            END IF;

            -- Fail closed if ambiguous duplicates exist
            SELECT count(*) INTO v_count
            FROM public.users u
            WHERE lower(trim(u.email)) = v_clean_email;

            IF v_count <> 1 THEN
                RETURN;
            END IF;

            RETURN QUERY
            SELECT 
                u.id,
                u.email,
                u.password_hash,
                u.role,
                u.is_active
            FROM public.users u
            WHERE lower(trim(u.email)) = v_clean_email;
        END;
        $$;
    """)

    # 2. Revoke from public and unprivileged roles, grant strictly to automio_app and postgres
    op.execute("REVOKE ALL ON FUNCTION public.auth_lookup_user_by_email(text) FROM PUBLIC;")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                REVOKE ALL ON FUNCTION public.auth_lookup_user_by_email(text) FROM anon;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                REVOKE ALL ON FUNCTION public.auth_lookup_user_by_email(text) FROM authenticated;
            END IF;
        END $$;
    """)
    op.execute("GRANT EXECUTE ON FUNCTION public.auth_lookup_user_by_email(text) TO automio_app;")
    op.execute("GRANT EXECUTE ON FUNCTION public.auth_lookup_user_by_email(text) TO postgres;")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("REVOKE EXECUTE ON FUNCTION public.auth_lookup_user_by_email(text) FROM automio_app;")
    op.execute("REVOKE EXECUTE ON FUNCTION public.auth_lookup_user_by_email(text) TO postgres;" if False else "REVOKE EXECUTE ON FUNCTION public.auth_lookup_user_by_email(text) FROM postgres;")
    op.execute("DROP FUNCTION IF EXISTS public.auth_lookup_user_by_email(text);")
