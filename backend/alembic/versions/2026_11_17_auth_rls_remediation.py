"""Implement narrowly scoped RLS policies for refresh_tokens and oauth_states.

Revision ID: 2026_11_17_auth_rls_remediation
Revises: 2026_11_17_controlled_runtime_rls
Create Date: 2026-11-17 21:00:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_17_auth_rls_remediation"
down_revision: Union[str, None] = "2026_11_17_controlled_runtime_rls"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Enable RLS and create policy for refresh_tokens
    # Scoped strictly to authenticated user_id via app.current_user_id
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.tables 
                WHERE table_schema = 'public' AND table_name = 'refresh_tokens'
            ) THEN
                ALTER TABLE public.refresh_tokens ENABLE ROW LEVEL SECURITY;
                DROP POLICY IF EXISTS refresh_tokens_user_policy ON public.refresh_tokens;
                CREATE POLICY refresh_tokens_user_policy ON public.refresh_tokens FOR ALL TO automio_app
                    USING (user_id::text = current_setting('app.current_user_id', true))
                    WITH CHECK (user_id::text = current_setting('app.current_user_id', true));
            END IF;
        END $$;
    """)

    # 2. Enable RLS and create policy for oauth_states
    # Scoped to both tenant (app.current_project_id) and user (app.current_user_id)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.tables 
                WHERE table_schema = 'public' AND table_name = 'oauth_states'
            ) THEN
                ALTER TABLE public.oauth_states ENABLE ROW LEVEL SECURITY;
                DROP POLICY IF EXISTS oauth_states_tenant_policy ON public.oauth_states;
                CREATE POLICY oauth_states_tenant_policy ON public.oauth_states FOR ALL TO automio_app
                    USING (
                        project_id::text = current_setting('app.current_project_id', true)
                        AND user_id::text = current_setting('app.current_user_id', true)
                    )
                    WITH CHECK (
                        project_id::text = current_setting('app.current_project_id', true)
                        AND user_id::text = current_setting('app.current_user_id', true)
                    );
            END IF;
        END $$;
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP POLICY IF EXISTS refresh_tokens_user_policy ON public.refresh_tokens;")
    op.execute("DROP POLICY IF EXISTS oauth_states_tenant_policy ON public.oauth_states;")
