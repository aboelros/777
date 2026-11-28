"""Repair EXECUTE ACLs on resolve_webhook_project_id under owner role.

Revision ID: 2026_11_26_webhook_resolver_acl_repair
Revises: 2026_11_26_webhook_discovery_fn
Create Date: 2026-11-26 20:20:00.000000
"""

from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_26_webhook_resolver_acl_repair"
down_revision: Union[str, None] = "2026_11_26_webhook_discovery_fn"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("""
        DO $$
        DECLARE
            v_fn_oid oid := to_regprocedure('public.resolve_webhook_project_id(text, text, text[])');
            v_owner regrole;
            v_secdef boolean;
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_webhook_resolver') THEN
                RAISE EXCEPTION 'Required role automio_webhook_resolver does not exist';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_app') THEN
                RAISE EXCEPTION 'Required role automio_app does not exist';
            END IF;
            IF v_fn_oid IS NULL THEN
                RAISE EXCEPTION 'Required function public.resolve_webhook_project_id(text, text, text[]) does not exist';
            END IF;
            SELECT proowner::regrole, prosecdef
            INTO v_owner, v_secdef
            FROM pg_proc
            WHERE oid = v_fn_oid;
            IF v_owner <> 'automio_webhook_resolver'::regrole THEN
                RAISE EXCEPTION 'Function owner is %, expected automio_webhook_resolver', v_owner;
            END IF;
            IF NOT v_secdef THEN
                RAISE EXCEPTION 'Function public.resolve_webhook_project_id(text, text, text[]) is not SECURITY DEFINER';
            END IF;
        END $$;
    """)

    op.execute(
        "DO $$ BEGIN "
        "EXECUTE format('GRANT automio_webhook_resolver TO %I WITH INHERIT FALSE, SET TRUE', current_user); "
        "END $$;"
    )
    op.execute("SET LOCAL ROLE automio_webhook_resolver;")
    op.execute(
        "REVOKE ALL ON FUNCTION public.resolve_webhook_project_id(text, text, text[]) "
        "FROM PUBLIC, anon, authenticated, service_role, automio_scheduler;"
    )
    op.execute("GRANT EXECUTE ON FUNCTION public.resolve_webhook_project_id(text, text, text[]) TO automio_app;")
    op.execute("RESET ROLE;")
    op.execute("""
        DO $$
        DECLARE
            v_cu_oid oid := (SELECT oid FROM pg_roles WHERE rolname = current_user);
        BEGIN
            EXECUTE format('REVOKE automio_webhook_resolver FROM %I', current_user);
            IF EXISTS (
                SELECT 1
                FROM pg_auth_members
                WHERE roleid = 'automio_webhook_resolver'::regrole
                  AND member = v_cu_oid
                  AND grantor = v_cu_oid
                  AND admin_option = true
            ) THEN
                EXECUTE format('REVOKE ADMIN OPTION FOR automio_webhook_resolver FROM %I', current_user);
            END IF;
        END $$;
    """)

    op.execute("""
        DO $$
        DECLARE
            v_fn text := 'public.resolve_webhook_project_id(text, text, text[])';
            v_fn_oid oid := to_regprocedure('public.resolve_webhook_project_id(text, text, text[])');
            v_cu_oid oid := (SELECT oid FROM pg_roles WHERE rolname = current_user);
            v_owner regrole;
            v_secdef boolean;
            v_role text;
        BEGIN
            IF NOT has_function_privilege('automio_app', v_fn, 'EXECUTE') THEN
                RAISE EXCEPTION 'Role automio_app must have EXECUTE on %', v_fn;
            END IF;
            IF has_function_privilege('public', v_fn, 'EXECUTE') THEN
                RAISE EXCEPTION 'PUBLIC must not have EXECUTE on %', v_fn;
            END IF;
            FOREACH v_role IN ARRAY ARRAY['anon', 'authenticated', 'service_role', 'automio_scheduler'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role)
                   AND has_function_privilege(v_role, v_fn, 'EXECUTE') THEN
                    RAISE EXCEPTION 'Role % must not have EXECUTE on %', v_role, v_fn;
                END IF;
            END LOOP;
            SELECT proowner::regrole, prosecdef
            INTO v_owner, v_secdef
            FROM pg_proc
            WHERE oid = v_fn_oid;
            IF NOT v_secdef OR v_owner <> 'automio_webhook_resolver'::regrole THEN
                RAISE EXCEPTION 'Invalid function metadata: owner=%, prosecdef=%', v_owner, v_secdef;
            END IF;
            IF has_schema_privilege('automio_webhook_resolver', 'public', 'CREATE') THEN
                RAISE EXCEPTION 'automio_webhook_resolver must not have CREATE on schema public';
            END IF;
            IF EXISTS (
                SELECT 1
                FROM pg_auth_members
                WHERE roleid = 'automio_webhook_resolver'::regrole
                  AND member = v_cu_oid
                  AND (set_option OR inherit_option)
            ) THEN
                RAISE EXCEPTION 'Residual automio_webhook_resolver membership options remain for %', current_user;
            END IF;
            IF EXISTS (
                SELECT 1
                FROM pg_auth_members m
                JOIN pg_roles r ON r.oid = m.member
                WHERE m.roleid = 'automio_webhook_resolver'::regrole
                  AND r.rolname IN ('automio_app', 'automio_scheduler', 'anon', 'authenticated', 'service_role')
            ) THEN
                RAISE EXCEPTION 'Runtime or API role must not hold membership in automio_webhook_resolver';
            END IF;
        END $$;
    """)


def downgrade() -> None:
    """Fail closed: never restore broad PUBLIC/anon/authenticated EXECUTE on SECURITY DEFINER resolver."""
    raise NotImplementedError(
        "Downgrade of 2026_11_26_webhook_resolver_acl_repair is prohibited: "
        "restoring PUBLIC/anon/authenticated/service_role EXECUTE on "
        "public.resolve_webhook_project_id would reopen cross-tenant discovery."
    )
