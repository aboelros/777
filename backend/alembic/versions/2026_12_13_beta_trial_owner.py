"""Support trial provisioning and project-scoped worker billing. Forward only."""

from alembic import op


revision = "2026_12_13_beta_trial_owner"
down_revision = "2026_12_03_admin_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        raise RuntimeError("Beta quota enforcement requires PostgreSQL")

    # The new value is used by the application only after this transaction commits.
    op.execute("ALTER TYPE public.subscriptionstatus ADD VALUE IF NOT EXISTS 'TRIAL'")
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'automio_billing_resolver') THEN
                CREATE ROLE automio_billing_resolver NOLOGIN NOSUPERUSER NOBYPASSRLS
                    NOINHERIT NOCREATEDB NOCREATEROLE NOREPLICATION;
            ELSIF EXISTS (
                SELECT FROM pg_roles WHERE rolname = 'automio_billing_resolver'
                AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolinherit
                     OR rolcreatedb OR rolcreaterole OR rolreplication)
            ) THEN
                RAISE EXCEPTION 'Incompatible billing resolver role';
            END IF;
        END $$;
    """)
    op.execute("GRANT USAGE ON SCHEMA public TO automio_billing_resolver")
    op.execute("GRANT SELECT (id, owner_id) ON public.projects TO automio_billing_resolver")
    op.execute("""
        CREATE POLICY billing_owner_current_project ON public.projects
        FOR SELECT TO automio_billing_resolver
        USING (id::text = current_setting('app.current_project_id', true))
    """)
    # No project argument, no user input, and no access to subscription data.
    op.execute("""
        CREATE FUNCTION public.current_project_billing_owner() RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        SET row_security = on
        AS $fn$
            SELECT p.owner_id FROM public.projects AS p
            WHERE p.id::text = current_setting('app.current_project_id', true)
              AND nullif(current_setting('app.current_user_id', true), '') IS NULL
        $fn$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.current_project_billing_owner() FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.current_project_billing_owner() TO automio_app")
    # PG16+ requires SET membership and schema CREATE for ownership transfer.
    op.execute("GRANT CREATE ON SCHEMA public TO automio_billing_resolver")
    op.execute("""
        DO $$ BEGIN
            EXECUTE format('GRANT automio_billing_resolver TO %I WITH INHERIT FALSE, SET TRUE', current_user);
        END $$;
    """)
    op.execute("ALTER FUNCTION public.current_project_billing_owner() OWNER TO automio_billing_resolver")
    op.execute("REVOKE CREATE ON SCHEMA public FROM automio_billing_resolver")
    op.execute("""
        DO $$ BEGIN
            EXECUTE format('REVOKE SET OPTION FOR automio_billing_resolver FROM %I', current_user);
        END $$;
    """)


def downgrade() -> None:
    raise RuntimeError("Forward-only beta revision: preserve existing TRIAL subscriptions")
