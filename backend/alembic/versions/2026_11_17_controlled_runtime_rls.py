"""Implement approved RLS policies for 17 runtime feature tables.

Revision ID: 2026_11_17_controlled_runtime_rls
Revises: 2026_11_14_ai_outbox_leasing_and_fencing
Create Date: 2026-11-17 02:00:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_17_controlled_runtime_rls"
down_revision: Union[str, None] = "2026_11_14_ai_outbox_leasing_and_fencing"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DIRECT_TENANT_TABLES = [
    "business_context",
    "business_personas",
    "persona_versions",
    "auto_response_templates",
    "bot_instructions",
    "deals",
    "pipeline_stages",
    "drip_campaigns",
    "campaign_enrollments",
    "invoices",
    "payment_links",
    "product_images",
    "reports",
]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Direct tenant isolation policies
    for tbl in DIRECT_TENANT_TABLES:
        op.execute(f"""
            DO $$ BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.tables 
                    WHERE table_schema = 'public' AND table_name = '{tbl}'
                ) THEN
                    DROP POLICY IF EXISTS tenant_isolation_policy ON public.{tbl};
                    CREATE POLICY tenant_isolation_policy ON public.{tbl} FOR ALL TO automio_app
                        USING (project_id::text = current_setting('app.current_project_id', true))
                        WITH CHECK (project_id::text = current_setting('app.current_project_id', true));
                END IF;
            END $$;
        """)

    # 2. Indirect tenant isolation policy for drip_steps
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.tables 
                WHERE table_schema = 'public' AND table_name = 'drip_steps'
            ) THEN
                DROP POLICY IF EXISTS tenant_isolation_policy ON public.drip_steps;
                CREATE POLICY tenant_isolation_policy ON public.drip_steps FOR ALL TO automio_app
                    USING (
                        EXISTS (
                            SELECT 1 FROM public.drip_campaigns c
                            WHERE c.id = drip_steps.campaign_id
                              AND c.project_id::text = current_setting('app.current_project_id', true)
                        )
                    )
                    WITH CHECK (
                        EXISTS (
                            SELECT 1 FROM public.drip_campaigns c
                            WHERE c.id = drip_steps.campaign_id
                              AND c.project_id::text = current_setting('app.current_project_id', true)
                        )
                    );
            END IF;
        END $$;
    """)

    # 3. User-scoped identity policies
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.tables 
                WHERE table_schema = 'public' AND table_name = 'users'
            ) THEN
                DROP POLICY IF EXISTS users_user_policy ON public.users;
                CREATE POLICY users_user_policy ON public.users FOR ALL TO automio_app
                    USING (id::text = current_setting('app.current_user_id', true))
                    WITH CHECK (id::text = current_setting('app.current_user_id', true));
            END IF;
        END $$;
    """)

    # 4. User-scoped subscription policy
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.tables 
                WHERE table_schema = 'public' AND table_name = 'subscriptions'
            ) THEN
                DROP POLICY IF EXISTS subscriptions_user_policy ON public.subscriptions;
                CREATE POLICY subscriptions_user_policy ON public.subscriptions FOR ALL TO automio_app
                    USING (user_id::text = current_setting('app.current_user_id', true))
                    WITH CHECK (user_id::text = current_setting('app.current_user_id', true));
            END IF;
        END $$;
    """)

    # 5. User-scoped usage tracking policy
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.tables 
                WHERE table_schema = 'public' AND table_name = 'usage_tracking'
            ) THEN
                DROP POLICY IF EXISTS usage_tracking_user_policy ON public.usage_tracking;
                CREATE POLICY usage_tracking_user_policy ON public.usage_tracking FOR ALL TO automio_app
                    USING (user_id::text = current_setting('app.current_user_id', true))
                    WITH CHECK (user_id::text = current_setting('app.current_user_id', true));
            END IF;
        END $$;
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    for tbl in DIRECT_TENANT_TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_policy ON public.{tbl};")

    op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON public.drip_steps;")
    op.execute("DROP POLICY IF EXISTS users_user_policy ON public.users;")
    op.execute("DROP POLICY IF EXISTS subscriptions_user_policy ON public.subscriptions;")
    op.execute("DROP POLICY IF EXISTS usage_tracking_user_policy ON public.usage_tracking;")
