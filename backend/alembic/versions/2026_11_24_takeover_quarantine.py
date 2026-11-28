"""Add customer_profiles_migration_quarantine and normalize takeover_version in extra_data.

Revision ID: 2026_11_24_takeover_quarantine
Revises: 2026_11_24_ai_dispatch_intents
Create Date: 2026-11-24 17:15:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "2026_11_24_takeover_quarantine"
down_revision: Union[str, None] = "2026_11_24_ai_dispatch_intents"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Create dedicated quarantine audit table (single-statement op.execute calls for asyncpg)
    op.execute("""
        CREATE TABLE IF NOT EXISTS public.customer_profiles_migration_quarantine (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            customer_profile_id UUID NOT NULL REFERENCES public.customer_profiles(id) ON DELETE CASCADE,
            project_id UUID NOT NULL REFERENCES public.projects(id) ON DELETE CASCADE,
            migration_id VARCHAR(64) NOT NULL,
            original_extra_data JSONB,
            quarantine_reason VARCHAR(64) NOT NULL,
            quarantined_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT uq_customer_quarantine UNIQUE (customer_profile_id, migration_id)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_customer_quarantine_proj ON public.customer_profiles_migration_quarantine (project_id)")
    op.execute("ALTER TABLE public.customer_profiles_migration_quarantine ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.customer_profiles_migration_quarantine FORCE ROW LEVEL SECURITY")

    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_policies 
                WHERE schemaname = 'public' 
                AND tablename = 'customer_profiles_migration_quarantine' 
                AND policyname = 'rls_customer_quarantine_tenant'
            ) THEN
                CREATE POLICY rls_customer_quarantine_tenant 
                    ON public.customer_profiles_migration_quarantine
                    FOR ALL TO automio_app
                    USING (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
                    WITH CHECK (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid);
            END IF;
        END
        $$;
    """)
    op.execute("GRANT SELECT, INSERT ON public.customer_profiles_migration_quarantine TO automio_app")

    # 2. Step 1: Quarantine malformed or non-object extra_data rows
    op.execute("""
        INSERT INTO public.customer_profiles_migration_quarantine (
            customer_profile_id, project_id, migration_id, original_extra_data, quarantine_reason
        )
        SELECT 
            id, project_id, '2026_11_24_takeover_quarantine', extra_data,
            CASE 
                WHEN extra_data IS NULL THEN 'SQL_NULL'
                WHEN jsonb_typeof(extra_data) != 'object' THEN 'NON_OBJECT_JSONB'
                WHEN jsonb_typeof(extra_data->'takeover_version') = 'string' THEN 'STRING_TAKEOVER_VERSION'
                WHEN jsonb_typeof(extra_data->'takeover_version') = 'boolean' THEN 'BOOLEAN_TAKEOVER_VERSION'
                WHEN jsonb_typeof(extra_data->'takeover_version') = 'number' 
                     AND NOT ((extra_data->>'takeover_version') ~ '^[1-9][0-9]{0,9}$') THEN 'NON_INTEGER_NUMBER'
                ELSE 'INVALID_NUMERIC_RANGE'
            END
        FROM public.customer_profiles
        WHERE extra_data IS NULL
           OR jsonb_typeof(extra_data) != 'object'
           OR NOT (extra_data ? 'takeover_version')
           OR NOT (
               jsonb_typeof(extra_data->'takeover_version') = 'number'
               AND (extra_data->>'takeover_version') ~ '^[1-9][0-9]{0,9}$'
               AND LENGTH(extra_data->>'takeover_version') <= 10
               AND (extra_data->>'takeover_version')::BIGINT <= 2147483647
           )
        ON CONFLICT (customer_profile_id, migration_id) DO NOTHING;
    """)

    # 3. Step 2: Cleanly normalize customer_profiles.extra_data
    op.execute("""
        UPDATE public.customer_profiles
        SET extra_data = CASE
            WHEN extra_data IS NULL OR jsonb_typeof(extra_data) != 'object' THEN 
                jsonb_build_object('takeover_version', 1)
            WHEN jsonb_typeof(extra_data->'takeover_version') = 'number'
             AND (extra_data->>'takeover_version') ~ '^[1-9][0-9]{0,9}$'
             AND LENGTH(extra_data->>'takeover_version') <= 10
             AND (extra_data->>'takeover_version')::BIGINT <= 2147483647
            THEN extra_data
            ELSE extra_data || jsonb_build_object('takeover_version', 1)
        END
        WHERE extra_data IS NULL 
           OR jsonb_typeof(extra_data) != 'object'
           OR NOT (extra_data ? 'takeover_version')
           OR NOT (
               jsonb_typeof(extra_data->'takeover_version') = 'number'
               AND (extra_data->>'takeover_version') ~ '^[1-9][0-9]{0,9}$'
               AND LENGTH(extra_data->>'takeover_version') <= 10
               AND (extra_data->>'takeover_version')::BIGINT <= 2147483647
           );
    """)


def downgrade() -> None:
    # AUDIT-001-04: Full two-phase preflight and restoration rollback
    # Precondition: System write-quiescence enforced prior to running downgrade.
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    mig_id = "2026_11_24_takeover_quarantine"

    # Preflight 1: Detect migrated profiles missing quarantine record (unexpected unquarantined mutated state)
    q1 = sa.text("""
        SELECT count(*) FROM public.customer_profiles cp
        WHERE (cp.extra_data ? 'takeover_version')
          AND (cp.extra_data->>'takeover_version' = '1')
          AND jsonb_typeof(cp.extra_data) = 'object'
          AND NOT EXISTS (
              SELECT 1 FROM public.customer_profiles_migration_quarantine q
              WHERE q.customer_profile_id = cp.id AND q.migration_id = :mig_id
          )
          AND EXISTS (
              SELECT 1 FROM public.customer_profiles_migration_quarantine q2
              WHERE q2.migration_id = :mig_id
          );
    """)
    cnt_unquarantined = bind.execute(q1, {"mig_id": mig_id}).scalar() or 0
    if cnt_unquarantined > 0:
        raise RuntimeError(f"Downgrade preflight 1 failed: {cnt_unquarantined} unquarantined migrated profiles detected.")

    # Preflight 2: Detect quarantine records whose profile is missing or missing takeover marker
    q2 = sa.text("""
        SELECT count(*) FROM public.customer_profiles_migration_quarantine q
        WHERE q.migration_id = :mig_id
          AND NOT EXISTS (
              SELECT 1 FROM public.customer_profiles cp 
              WHERE cp.id = q.customer_profile_id AND (cp.extra_data ? 'takeover_version')
          );
    """)
    cnt_orphan_q = bind.execute(q2, {"mig_id": mig_id}).scalar() or 0
    if cnt_orphan_q > 0:
        raise RuntimeError(f"Downgrade preflight 2 failed: {cnt_orphan_q} quarantine records missing customer_profiles.")

    # Preflight 3: Detect duplicate quarantine records
    q3 = sa.text("""
        SELECT count(*) FROM (
            SELECT customer_profile_id FROM public.customer_profiles_migration_quarantine
            WHERE migration_id = :mig_id GROUP BY customer_profile_id HAVING count(*) > 1
        ) d;
    """)
    cnt_dup = bind.execute(q3, {"mig_id": mig_id}).scalar() or 0
    if cnt_dup > 0:
        raise RuntimeError(f"Downgrade preflight 3 failed: {cnt_dup} duplicate quarantine records found.")

    # Preflight 4: Detect post-migration mutations via IS DISTINCT FROM
    q4 = sa.text("""
        SELECT count(*) FROM public.customer_profiles cp
        JOIN public.customer_profiles_migration_quarantine q ON cp.id = q.customer_profile_id
        WHERE q.migration_id = :mig_id
          AND cp.extra_data IS DISTINCT FROM (
              CASE
                  WHEN q.original_extra_data IS NULL OR jsonb_typeof(q.original_extra_data) != 'object' THEN 
                      jsonb_build_object('takeover_version', 1)
                  ELSE q.original_extra_data || jsonb_build_object('takeover_version', 1)
              END
          );
    """)
    cnt_mutated = bind.execute(q4, {"mig_id": mig_id}).scalar() or 0
    if cnt_mutated > 0:
        raise RuntimeError(f"Downgrade preflight 4 failed: {cnt_mutated} records mutated post-migration.")

    # Expected count from quarantine table
    cnt_expected = bind.execute(
        sa.text("SELECT count(*) FROM public.customer_profiles_migration_quarantine WHERE migration_id = :mig_id;"),
        {"mig_id": mig_id}
    ).scalar() or 0

    # Restoration UPDATE: Restore original_extra_data
    if cnt_expected > 0:
        res_update = bind.execute(sa.text("""
            UPDATE public.customer_profiles cp
            SET extra_data = q.original_extra_data
            FROM public.customer_profiles_migration_quarantine q
            WHERE cp.id = q.customer_profile_id AND q.migration_id = :mig_id;
        """), {"mig_id": mig_id})
        if res_update.rowcount != cnt_expected:
            raise RuntimeError(f"Restoration rowcount mismatch: expected {cnt_expected}, updated {res_update.rowcount}.")

        # Delete quarantine rows
        res_del = bind.execute(sa.text("""
            DELETE FROM public.customer_profiles_migration_quarantine WHERE migration_id = :mig_id;
        """), {"mig_id": mig_id})
        if res_del.rowcount != cnt_expected:
            raise RuntimeError(f"Quarantine delete mismatch: expected {cnt_expected}, deleted {res_del.rowcount}.")

    # Drop policies and table
    op.execute("DROP POLICY IF EXISTS rls_customer_quarantine_tenant ON public.customer_profiles_migration_quarantine;")
    op.execute("REVOKE ALL ON public.customer_profiles_migration_quarantine FROM automio_app;")
    op.execute("DROP INDEX IF EXISTS public.idx_customer_quarantine_proj;")
    op.execute("DROP TABLE IF EXISTS public.customer_profiles_migration_quarantine RESTRICT;")
