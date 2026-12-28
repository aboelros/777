"""Project invitations, member directory and account plan change requests."""

from alembic import op

revision = "2026_12_28_team_plans"
down_revision = "2026_12_15_beta_cohort"
branch_labels = None
depends_on = None

ACTOR = "nullif(current_setting('app.current_user_id', true), '')::uuid"
ADMIN = f"""EXISTS (SELECT 1 FROM public.users u WHERE u.id={ACTOR}
                     AND u.is_active AND u.role::text='ADMIN')"""


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        raise RuntimeError("Team and plan requests require PostgreSQL")

    # Fresh installs still start with FREE/BASIC/PRO/ENTERPRISE. Existing
    # legacy records require explicit reconciliation, never guess a paid tier.
    for tier in ("STARTER", "GROWTH", "PROFESSIONAL", "SCALE", "BUSINESS"):
        op.execute(f"ALTER TYPE public.subscriptiontier ADD VALUE IF NOT EXISTS '{tier}'")
    op.execute("ALTER TYPE public.subscriptionstatus ADD VALUE IF NOT EXISTS 'EXPIRED'")

    # This role can project member identities, never credentials. Ordinary users
    # still see only their own users row. Do not grant anyone SET ROLE access.
    op.execute("""
        DO $role$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='automio_workspace_reader') THEN
                BEGIN
                    CREATE ROLE automio_workspace_reader NOLOGIN NOSUPERUSER NOINHERIT
                        NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
                EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL;
                END;
            END IF;
            IF NOT EXISTS (
                SELECT FROM pg_roles r WHERE r.rolname='automio_workspace_reader'
                  AND NOT (r.rolcanlogin OR r.rolsuper OR r.rolinherit OR r.rolbypassrls
                           OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication)
                  AND NOT EXISTS (
                      SELECT FROM pg_auth_members m
                      WHERE m.member=r.oid OR (m.roleid=r.oid AND
                          (m.member<>current_user::regrole OR m.inherit_option OR m.set_option))
                  )
            ) THEN RAISE EXCEPTION 'Incompatible team reader role'; END IF;
        END $role$
    """)
    op.execute("GRANT USAGE, CREATE ON SCHEMA public TO automio_workspace_reader")
    for table, columns in (
        ("users", "id,name,email,role,is_active"),
        ("subscriptions", "id,user_id,tier,status,created_at,expires_at,billing_cycle,limit_messages,"
                          "limit_orders,limit_ai_requests,limit_storage_gb,limit_team_members,total_paid,currency"),
        ("projects", "id,owner_id"),
        ("project_members", "project_id,user_id,role"),
    ):
        op.execute(f"GRANT SELECT ({columns}) ON public.{table} TO automio_workspace_reader")
        op.execute(f"CREATE POLICY team_read ON public.{table} FOR SELECT TO automio_workspace_reader USING (true)")

    op.execute(f"""
        CREATE VIEW public.project_team_directory WITH (security_barrier=true) AS
        SELECT p.id AS project_id, u.id AS user_id, u.name,
               CASE WHEN p.owner_id={ACTOR} OR u.id={ACTOR} THEN u.email END AS email,
               participants.role
        FROM public.projects p
        CROSS JOIN LATERAL (
            SELECT p.owner_id AS user_id, 'owner'::text AS role
            UNION ALL
            SELECT m.user_id, lower(m.role::text) FROM public.project_members m
             WHERE m.project_id=p.id AND m.user_id<>p.owner_id
        ) participants
        JOIN public.users u ON u.id=participants.user_id
        WHERE p.id=nullif(current_setting('app.current_project_id',true),'')::uuid
          AND (p.owner_id={ACTOR} OR EXISTS (
              SELECT 1 FROM public.project_members me
              WHERE me.project_id=p.id AND me.user_id={ACTOR}))
    """)
    op.execute(f"""
        CREATE VIEW public.owner_team_seats WITH (security_barrier=true) AS
        SELECT DISTINCT m.user_id FROM public.projects p
        JOIN public.project_members m ON m.project_id=p.id
        WHERE p.owner_id={ACTOR} AND m.user_id<>p.owner_id
    """)
    # Keep provider identifiers, billing metadata and credentials out of this view.
    # Both the route and the view require an active platform administrator.
    op.execute(f"""
        CREATE VIEW public.admin_subscription_directory WITH (security_barrier=true) AS
        SELECT s.id, s.user_id, u.email AS user_email, u.name AS user_name,
               lower(s.tier::text) AS tier, s.billing_cycle, s.limit_messages,
               s.limit_orders, s.limit_ai_requests, s.limit_storage_gb, s.limit_team_members,
               s.total_paid, s.created_at, s.expires_at, s.currency,
               CASE WHEN s.expires_at<=now() AND s.status::text IN ('ACTIVE','TRIAL')
                    THEN 'expired' ELSE lower(s.status::text) END AS status
        FROM public.subscriptions s JOIN public.users u ON s.user_id=u.id
        WHERE {ADMIN}
    """)
    op.execute("""DO $$ BEGIN
        EXECUTE format('GRANT automio_workspace_reader TO %I WITH INHERIT FALSE, SET TRUE',current_user);
    END $$""")
    op.execute("""
        DO $$ DECLARE r text;
        BEGIN
            FOREACH r IN ARRAY ARRAY['anon','authenticated','service_role','automio_scheduler']
            LOOP
                IF EXISTS (SELECT FROM pg_roles WHERE rolname=r) THEN
                    EXECUTE format('REVOKE ALL ON public.project_team_directory, public.owner_team_seats, public.admin_subscription_directory FROM %I', r);
                END IF;
            END LOOP;
        END $$""")
    for view in ("project_team_directory", "owner_team_seats", "admin_subscription_directory"):
        op.execute(f"REVOKE ALL ON public.{view} FROM PUBLIC, automio_app")
        op.execute(f"GRANT SELECT ON public.{view} TO automio_app")
        op.execute(f"ALTER VIEW public.{view} OWNER TO automio_workspace_reader")
    op.execute("REVOKE CREATE ON SCHEMA public FROM automio_workspace_reader")
    op.execute("""DO $$ BEGIN
        EXECUTE format('REVOKE SET OPTION FOR automio_workspace_reader FROM %I',current_user);
    END $$""")

    op.execute("""
        CREATE TABLE public.team_invitations (
            id uuid PRIMARY KEY,
            project_id uuid NOT NULL REFERENCES public.projects(id) ON DELETE CASCADE,
            project_name text NOT NULL,
            owner_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
            recipient_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
            email varchar(255) NOT NULL,
            role text NOT NULL CHECK (role IN ('admin','moderator','worker')),
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL DEFAULT (now() + interval '7 days'),
            CHECK (owner_id <> recipient_id),
            UNIQUE (project_id, recipient_id)
        )
    """)
    op.execute("CREATE INDEX team_invitations_recipient ON public.team_invitations(recipient_id,expires_at)")
    op.execute("""
        CREATE TABLE public.plan_change_requests (
            id uuid PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
            email varchar(255) NOT NULL,
            tier text NOT NULL CHECK (tier IN ('free','starter','growth','professional','scale','business','enterprise')),
            billing_cycle text NOT NULL CHECK (billing_cycle IN ('monthly','annually')),
            price_usd numeric(12,2) NOT NULL CHECK (price_usd >= 0),
            status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','cancelled','declined','completed')),
            created_at timestamptz NOT NULL DEFAULT now(),
            resolved_at timestamptz,
            CHECK ((status='pending') = (resolved_at IS NULL))
        )
    """)
    op.execute("CREATE UNIQUE INDEX plan_one_pending ON public.plan_change_requests(user_id) WHERE status='pending'")
    op.execute("CREATE INDEX plan_history ON public.plan_change_requests(user_id,created_at DESC)")
    for table in ("team_invitations", "plan_change_requests"):
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON public.{table} FROM PUBLIC, automio_app")
        op.execute(f"GRANT SELECT, INSERT ON public.{table} TO automio_app")
    op.execute("""
        DO $$ DECLARE r text;
        BEGIN
            FOREACH r IN ARRAY ARRAY['anon','authenticated','service_role','automio_scheduler']
            LOOP
                IF EXISTS (SELECT FROM pg_roles WHERE rolname=r) THEN
                    EXECUTE format('REVOKE ALL ON public.team_invitations, public.plan_change_requests FROM %I', r);
                END IF;
            END LOOP;
        END $$""")
    op.execute("GRANT DELETE ON public.team_invitations TO automio_app")
    op.execute(f"""
        CREATE POLICY invitation_parties ON public.team_invitations FOR SELECT TO automio_app
        USING ({ACTOR} IN (owner_id, recipient_id))
    """)
    op.execute(f"""
        CREATE POLICY invitation_remove ON public.team_invitations FOR DELETE TO automio_app
        USING ({ACTOR} IN (owner_id, recipient_id))
    """)
    op.execute(f"""
        CREATE POLICY invitation_owner ON public.team_invitations FOR INSERT TO automio_app
        WITH CHECK (owner_id={ACTOR} AND EXISTS (
            SELECT 1 FROM public.projects p WHERE p.id=team_invitations.project_id AND p.owner_id={ACTOR}))
    """)
    op.execute("GRANT UPDATE (status,resolved_at) ON public.plan_change_requests TO automio_app")
    op.execute(f"""
        CREATE POLICY request_view ON public.plan_change_requests FOR SELECT TO automio_app
        USING (user_id={ACTOR} OR {ADMIN})
    """)
    op.execute(f"""
        CREATE POLICY request_create ON public.plan_change_requests FOR INSERT TO automio_app
        WITH CHECK (user_id={ACTOR} AND status='pending')
    """)
    op.execute(f"""
        CREATE POLICY request_resolve ON public.plan_change_requests FOR UPDATE TO automio_app
        USING (status='pending' AND (user_id={ACTOR} OR {ADMIN}))
        WITH CHECK ((status='cancelled' AND user_id={ACTOR})
                    OR (status IN ('completed','declined') AND {ADMIN} AND user_id<>{ACTOR}))
    """)


def downgrade():
    raise RuntimeError("Forward only: preserve team invitations, request history and plan values")
