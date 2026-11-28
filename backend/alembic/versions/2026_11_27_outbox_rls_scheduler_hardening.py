"""Harden ai_dispatch_outbox RLS and grant least-privilege scheduler discovery.

Revision ID: 2026_11_27_outbox_rls_hardening
Revises: 2026_11_26_webhook_resolver_acl_repair
Create Date: 2026-11-27 01:50:00.000000
"""

from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_27_outbox_rls_hardening"
down_revision: Union[str, None] = "2026_11_26_webhook_resolver_acl_repair"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TENANT_PREDICATE = (
    "project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid"
)


def upgrade() -> None:
    """Enforce tenant-scoped RLS for automio_app and least-privilege discovery for automio_scheduler."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("""
        DO $$
        DECLARE
            v_role text;
            v_super boolean;
            v_bypass boolean;
            v_table_oid oid;
            v_owner text;
        BEGIN
            FOREACH v_role IN ARRAY ARRAY['automio_app', 'automio_scheduler'] LOOP
                SELECT rolsuper, rolbypassrls
                INTO v_super, v_bypass
                FROM pg_roles
                WHERE rolname = v_role;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Required role % does not exist', v_role;
                END IF;
                IF v_super OR v_bypass THEN
                    RAISE EXCEPTION 'Role % must not have rolsuper or rolbypassrls', v_role;
                END IF;
            END LOOP;

            SELECT c.oid, r.rolname
            INTO v_table_oid, v_owner
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_roles r ON r.oid = c.relowner
            WHERE n.nspname = 'public'
              AND c.relname = 'ai_dispatch_outbox'
              AND c.relkind IN ('r', 'p');
            IF v_table_oid IS NULL THEN
                RAISE EXCEPTION 'Required table public.ai_dispatch_outbox does not exist';
            END IF;
            IF v_owner IN ('automio_app', 'automio_scheduler') THEN
                RAISE EXCEPTION 'Table public.ai_dispatch_outbox owner (%) must not be automio_app or automio_scheduler', v_owner;
            END IF;

            IF NOT EXISTS (
                SELECT 1
                FROM pg_policies
                WHERE schemaname = 'public'
                  AND tablename = 'ai_dispatch_outbox'
                  AND policyname = 'ai_dispatch_outbox_app_policy'
            ) THEN
                RAISE EXCEPTION 'Expected policy ai_dispatch_outbox_app_policy on public.ai_dispatch_outbox does not exist';
            END IF;
        END $$;
    """)

    op.execute("DROP POLICY ai_dispatch_outbox_app_policy ON public.ai_dispatch_outbox;")
    op.execute("ALTER TABLE public.ai_dispatch_outbox ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE public.ai_dispatch_outbox FORCE ROW LEVEL SECURITY;")

    op.execute(
        f"CREATE POLICY rls_ai_dispatch_outbox_app_select ON public.ai_dispatch_outbox "
        f"FOR SELECT TO automio_app USING ({_TENANT_PREDICATE});"
    )
    op.execute(
        f"CREATE POLICY rls_ai_dispatch_outbox_app_insert ON public.ai_dispatch_outbox "
        f"FOR INSERT TO automio_app WITH CHECK ({_TENANT_PREDICATE});"
    )
    op.execute(
        f"CREATE POLICY rls_ai_dispatch_outbox_app_update ON public.ai_dispatch_outbox "
        f"FOR UPDATE TO automio_app USING ({_TENANT_PREDICATE}) WITH CHECK ({_TENANT_PREDICATE});"
    )
    op.execute(
        f"CREATE POLICY rls_ai_dispatch_outbox_app_delete ON public.ai_dispatch_outbox "
        f"FOR DELETE TO automio_app USING ({_TENANT_PREDICATE});"
    )

    op.execute("REVOKE ALL ON TABLE public.ai_dispatch_outbox FROM PUBLIC, automio_scheduler;")
    op.execute("""
        DO $$
        DECLARE
            v_role text;
        BEGIN
            FOREACH v_role IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
                    EXECUTE format('REVOKE ALL ON TABLE public.ai_dispatch_outbox FROM %I', v_role);
                END IF;
            END LOOP;
        END $$;
    """)

    op.execute(
        "GRANT SELECT (id, project_id, message_id, dedup_key, status, next_attempt_at) "
        "ON public.ai_dispatch_outbox TO automio_scheduler;"
    )
    op.execute(
        "GRANT UPDATE (next_attempt_at, updated_at) "
        "ON public.ai_dispatch_outbox TO automio_scheduler;"
    )

    op.execute(
        "CREATE POLICY rls_ai_dispatch_outbox_scheduler_select ON public.ai_dispatch_outbox "
        "FOR SELECT TO automio_scheduler USING (status IN ('PENDING', 'RETRYABLE'));"
    )
    op.execute(
        "CREATE POLICY rls_ai_dispatch_outbox_scheduler_update ON public.ai_dispatch_outbox "
        "FOR UPDATE TO automio_scheduler "
        "USING (status IN ('PENDING', 'RETRYABLE') AND next_attempt_at <= NOW()) "
        "WITH CHECK (status IN ('PENDING', 'RETRYABLE'));"
    )

    op.execute("""
        DO $$
        DECLARE
            v_rls boolean;
            v_force boolean;
            v_pol text;
            v_expected_policies text[] := ARRAY[
                'rls_ai_dispatch_outbox_app_select',
                'rls_ai_dispatch_outbox_app_insert',
                'rls_ai_dispatch_outbox_app_update',
                'rls_ai_dispatch_outbox_app_delete',
                'rls_ai_dispatch_outbox_scheduler_select',
                'rls_ai_dispatch_outbox_scheduler_update'
            ];
        BEGIN
            SELECT c.relrowsecurity, c.relforcerowsecurity
            INTO v_rls, v_force
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = 'ai_dispatch_outbox';

            IF NOT (v_rls AND v_force) THEN
                RAISE EXCEPTION 'Expected relrowsecurity=true and relforcerowsecurity=true, got %, %', v_rls, v_force;
            END IF;

            IF EXISTS (
                SELECT 1 FROM pg_policies
                WHERE schemaname = 'public'
                  AND tablename = 'ai_dispatch_outbox'
                  AND policyname = 'ai_dispatch_outbox_app_policy'
            ) THEN
                RAISE EXCEPTION 'Legacy policy ai_dispatch_outbox_app_policy still exists';
            END IF;

            FOREACH v_pol IN ARRAY v_expected_policies LOOP
                IF NOT EXISTS (
                    SELECT 1 FROM pg_policies
                    WHERE schemaname = 'public'
                      AND tablename = 'ai_dispatch_outbox'
                      AND policyname = v_pol
                ) THEN
                    RAISE EXCEPTION 'Expected policy % missing on public.ai_dispatch_outbox', v_pol;
                END IF;
            END LOOP;

            IF has_table_privilege('automio_scheduler', 'public.ai_dispatch_outbox', 'INSERT')
               OR has_table_privilege('automio_scheduler', 'public.ai_dispatch_outbox', 'DELETE') THEN
                RAISE EXCEPTION 'automio_scheduler must not have INSERT or DELETE on public.ai_dispatch_outbox';
            END IF;
            IF has_column_privilege('automio_scheduler', 'public.ai_dispatch_outbox', 'status', 'UPDATE')
               OR has_column_privilege('automio_scheduler', 'public.ai_dispatch_outbox', 'project_id', 'UPDATE') THEN
                RAISE EXCEPTION 'automio_scheduler must not have UPDATE on status or project_id';
            END IF;
        END $$;
    """)


def downgrade() -> None:
    """Fail closed: never restore unrestricted ai_dispatch_outbox_app_policy."""
    raise RuntimeError(
        "FAIL CLOSED: Downgrade cannot restore unrestricted ai_dispatch_outbox_app_policy; "
        "manual security authorization required."
    )
