"""Owner-wide slot totals for authorized project users, including members."""
from alembic import op

revision = "2026_12_15_beta_slots"
down_revision = "2026_12_14_beta_channels"
branch_labels = None
depends_on = None


def upgrade():
    # Dedicated function owner. No application membership or changes to app RLS.
    # The role belongs to the cluster. Policies and ownership belong to each
    # database. Never alter an incompatible role to force an upgrade through.
    op.execute("""
        DO $role$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='automio_slot_reader') THEN
                BEGIN
                    CREATE ROLE automio_slot_reader NOLOGIN NOSUPERUSER NOINHERIT
                        NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
                EXCEPTION WHEN duplicate_object OR unique_violation THEN
                    NULL; -- another database may have just created the role
                END;
            END IF;
            IF NOT EXISTS (
                SELECT FROM pg_catalog.pg_roles r
                WHERE r.rolname='automio_slot_reader'
                  AND NOT (r.rolcanlogin OR r.rolsuper OR r.rolinherit OR r.rolbypassrls
                           OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication)
                  AND NOT EXISTS (
                      SELECT FROM pg_catalog.pg_auth_members m
                      WHERE m.member=r.oid OR (m.roleid=r.oid AND
                          (m.member<>current_user::regrole OR m.inherit_option OR m.set_option))
                  )
            ) THEN
                RAISE EXCEPTION 'Incompatible automio_slot_reader role or membership';
            END IF;
        END $role$
    """)
    op.execute("GRANT USAGE, CREATE ON SCHEMA public TO automio_slot_reader")
    op.execute("GRANT SELECT (id,owner_id) ON public.projects TO automio_slot_reader")
    op.execute("GRANT SELECT (project_id,user_id) ON public.project_members TO automio_slot_reader")
    op.execute("GRANT SELECT (project_id) ON public.integrations TO automio_slot_reader")
    op.execute("""GRANT SELECT (user_id,extra_data,status,started_at,expires_at,trial_ends_at,limit_integrations)
                  ON public.subscriptions TO automio_slot_reader""")
    for table in ("projects", "project_members", "integrations", "subscriptions"):
        op.execute(f"CREATE POLICY slot_reader ON public.{table} FOR SELECT TO automio_slot_reader USING (true)")
    # PostgreSQL requires UPDATE privilege for row locks. No writes permitted.
    op.execute("GRANT UPDATE (limit_integrations) ON public.subscriptions TO automio_slot_reader")
    op.execute("""CREATE POLICY slot_lock ON public.subscriptions FOR UPDATE
                  TO automio_slot_reader USING (true) WITH CHECK (false)""")
    op.execute("""
        CREATE FUNCTION public.project_slot_snapshot(admit boolean)
        RETURNS TABLE (beta boolean, status text, started_at timestamptz, expires_at timestamptz,
                       trial_ends_at timestamptz, slots integer, used bigint, observed timestamptz)
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp SET row_security = on AS $$
        DECLARE
            billing_owner uuid;
            actor uuid := nullif(current_setting('app.current_user_id',true),'')::uuid;
        BEGIN
            SELECT p.owner_id INTO STRICT billing_owner FROM public.projects p
            WHERE p.id = nullif(current_setting('app.current_project_id',true),'')::uuid
              AND (p.owner_id=actor OR EXISTS (
                  SELECT FROM public.project_members m WHERE m.project_id=p.id AND m.user_id=actor));
            IF admit THEN
                PERFORM s.user_id FROM public.subscriptions s
                 WHERE s.user_id=billing_owner FOR UPDATE;
                IF NOT FOUND THEN RETURN; END IF;
            END IF;
            -- Separate statement after the lock wait for a fresh READ COMMITTED snapshot.
            RETURN QUERY SELECT coalesce(s.extra_data->>'plan'='beta_trial',false),
                s.status::text,s.started_at::timestamptz,s.expires_at::timestamptz,
                s.trial_ends_at::timestamptz,s.limit_integrations::integer,
                (SELECT count(i.project_id) FROM public.integrations i
                  JOIN public.projects p ON i.project_id=p.id WHERE p.owner_id=billing_owner),
                clock_timestamp()
            FROM public.subscriptions s WHERE s.user_id=billing_owner;
        END $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.project_slot_snapshot(boolean) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.project_slot_snapshot(boolean) TO automio_app")
    op.execute("""DO $$ BEGIN
        EXECUTE format('GRANT automio_slot_reader TO %I WITH INHERIT FALSE, SET TRUE',current_user);
    END $$""")
    op.execute("ALTER FUNCTION public.project_slot_snapshot(boolean) OWNER TO automio_slot_reader")
    op.execute("REVOKE CREATE ON SCHEMA public FROM automio_slot_reader")
    op.execute("""DO $$ BEGIN
        EXECUTE format('REVOKE SET OPTION FOR automio_slot_reader FROM %I',current_user);
    END $$""")


def downgrade():
    raise RuntimeError("Forward only: integration admission requires project_slot_snapshot")
