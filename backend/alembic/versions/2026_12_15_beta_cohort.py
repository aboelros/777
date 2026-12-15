"""Bound the Closed Beta cohort at forty subscriptions. Forward only."""

from alembic import op


revision = "2026_12_15_beta_cohort"
down_revision = "2026_12_15_beta_slots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        raise RuntimeError("Closed Beta admission requires PostgreSQL")

    # The trigger runs in the same transaction as invitation acceptance. The
    # advisory lock serializes admissions across processes and databases sessions;
    # the function owner can count all subscriptions despite app-user RLS.
    op.execute("""
        CREATE FUNCTION public.enforce_beta_cohort_limit()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp SET row_security = off AS $$
        DECLARE cohort_size bigint;
        BEGIN
            IF NEW.extra_data->>'plan' IS DISTINCT FROM 'beta_trial' THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'UPDATE' THEN
                IF OLD.extra_data->>'plan' = 'beta_trial' THEN
                    RETURN NEW;
                END IF;
            END IF;

            PERFORM pg_catalog.pg_advisory_xact_lock(27040001);
            SELECT count(*) INTO cohort_size FROM public.subscriptions
             WHERE extra_data->>'plan' = 'beta_trial';
            IF cohort_size >= 40 THEN
                RAISE EXCEPTION USING ERRCODE = 'P4001',
                    MESSAGE = 'Closed Beta merchant capacity reached';
            END IF;
            RETURN NEW;
        END $$;
    """)
    op.execute("REVOKE ALL ON FUNCTION public.enforce_beta_cohort_limit() FROM PUBLIC")
    op.execute("""
        CREATE TRIGGER subscriptions_beta_cohort_limit
        BEFORE INSERT OR UPDATE OF extra_data ON public.subscriptions
        FOR EACH ROW EXECUTE FUNCTION public.enforce_beta_cohort_limit()
    """)
