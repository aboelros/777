"""Add ai_dispatch_intents, orphaned_acknowledgements, and audit_log tables.

Revision ID: 2026_11_24_ai_dispatch_intents
Revises: 2026_11_18_auth_lookup_function
Create Date: 2026-11-24 17:00:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "2026_11_24_ai_dispatch_intents"
down_revision: Union[str, None] = "2026_11_18_auth_lookup_function"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    inspector = sa.inspect(bind)
    tables = inspector.get_table_names(schema="public")
    if "ai_dispatch_intents" in tables:
        cols = {c["name"] for c in inspector.get_columns("ai_dispatch_intents", schema="public")}
        required_cols = {
            "intent_id", "token_id", "project_id", "customer_id", "channel",
            "takeover_version", "payload_hash", "status", "idempotency_key",
            "provider_message_id", "worker_id", "lease_expires_at",
            "attempt_count", "max_attempts", "error_details", "created_at", "updated_at",
            "delivery_status", "dispatch_phase", "last_invocation_id", "dispatched_at"
        }
        if not required_cols.issubset(cols):
            missing = required_cols - cols
            raise RuntimeError(f"Pre-existing ai_dispatch_intents missing columns: {missing}.")
        return

    # 1. Table: ai_dispatch_intents (single-statement op.execute calls for asyncpg)
    op.execute("""
        CREATE TABLE public.ai_dispatch_intents (
            intent_id VARCHAR(64) PRIMARY KEY,
            token_id VARCHAR(64) NOT NULL UNIQUE REFERENCES public.ai_consumed_tokens(token_id) ON DELETE RESTRICT,
            project_id UUID NOT NULL REFERENCES public.projects(id) ON DELETE RESTRICT,
            customer_id UUID NOT NULL REFERENCES public.customer_profiles(id) ON DELETE RESTRICT,
            channel VARCHAR(32) NOT NULL,
            takeover_version INT NOT NULL,
            payload_hash VARCHAR(64) NOT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
            delivery_status VARCHAR(32) NULL DEFAULT 'PENDING',
            dispatch_phase VARCHAR(32) NULL DEFAULT 'AUTHORIZED',
            last_invocation_id VARCHAR(64) NULL,
            dispatched_at TIMESTAMP WITH TIME ZONE NULL,
            idempotency_key VARCHAR(128) NOT NULL UNIQUE,
            provider_message_id VARCHAR(128),
            worker_id VARCHAR(64) NULL,
            lease_expires_at TIMESTAMP WITH TIME ZONE NULL,
            attempt_count INT NOT NULL DEFAULT 0,
            max_attempts INT NOT NULL DEFAULT 3,
            error_details TEXT,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
            CONSTRAINT chk_dispatch_intent_status CHECK (
                status IN ('PENDING', 'AUTHORIZED', 'DISPATCHING', 'PROVIDER_ACCEPTED',
                           'DELIVERY_CONFIRMED', 'DELIVERY_FAILED', 'SENT_POST_TAKEOVER_RACE',
                           'FAILED', 'CANCELLED_TAKEOVER_SUPERSEDED', 'UNCERTAIN',
                           'MANUAL_RECONCILIATION_REQUIRED')
            ),
            CONSTRAINT chk_dispatch_delivery_status CHECK (
                delivery_status IS NULL OR delivery_status IN ('CLAIMED', 'DISPATCHED', 'DELIVERED', 'FAILED', 'UNCERTAIN_OUTCOME', 'DELIVERY_CONFIRMED', 'PENDING')
            ),
            CONSTRAINT chk_dispatch_phase CHECK (
                dispatch_phase IS NULL OR dispatch_phase IN ('PREPARING', 'CLAIMING', 'INVOKING', 'COMPLETED', 'UNKNOWN', 'FAILED', 'AUTHORIZED')
            ),
            CONSTRAINT chk_dispatch_lease_consistency CHECK (
                (status = 'DISPATCHING' AND worker_id IS NOT NULL AND lease_expires_at IS NOT NULL) OR
                (status != 'DISPATCHING')
            )
        )
    """)
    op.execute("CREATE INDEX idx_ai_dispatch_intents_proj ON public.ai_dispatch_intents (project_id)")
    op.execute("CREATE INDEX idx_ai_dispatch_intents_cust_status ON public.ai_dispatch_intents (customer_id, status)")
    op.execute("CREATE INDEX idx_ai_dispatch_intents_lease ON public.ai_dispatch_intents (status, lease_expires_at) WHERE status = 'DISPATCHING'")
    op.execute("ALTER TABLE public.ai_dispatch_intents ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.ai_dispatch_intents FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY rls_ai_dispatch_intents_tenant ON public.ai_dispatch_intents FOR ALL TO automio_app
            USING (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
            WITH CHECK (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
    """)
    op.execute("GRANT SELECT, INSERT, UPDATE ON public.ai_dispatch_intents TO automio_app")
    op.execute("REVOKE DELETE ON public.ai_dispatch_intents FROM automio_app")

    # 2. Table: ai_dispatch_orphaned_acknowledgements (AUDIT-001-03)
    op.execute("""
        CREATE TABLE public.ai_dispatch_orphaned_acknowledgements (
            orphan_id VARCHAR(64) PRIMARY KEY,
            project_id UUID NOT NULL REFERENCES public.projects(id) ON DELETE RESTRICT,
            intent_id VARCHAR(64) NULL REFERENCES public.ai_dispatch_intents(intent_id) ON DELETE SET NULL,
            customer_id UUID NULL REFERENCES public.customer_profiles(id) ON DELETE RESTRICT,
            channel VARCHAR(32) NOT NULL,
            provider_message_id VARCHAR(128) NOT NULL,
            last_invocation_id VARCHAR(64) NULL,
            reconciliation_status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
            observed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
            resolved_at TIMESTAMP WITH TIME ZONE NULL,
            raw_payload JSONB NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
            CONSTRAINT chk_orphan_reconciliation_status CHECK (
                reconciliation_status IN ('PENDING', 'RECONCILED', 'UNMATCHED_INTENT_NOT_FOUND',
                                          'MANUAL_CONFLICT', 'STALE_SUPERSEDED',
                                          'DUPLICATE_DIFFERENT_PMID', 'TERMINAL_CONFLICT',
                                          'UNEXPECTED_STATE_CONFLICT')
            )
        )
    """)
    op.execute("CREATE INDEX idx_orphaned_ack_proj ON public.ai_dispatch_orphaned_acknowledgements (project_id)")
    op.execute("CREATE INDEX idx_orphaned_ack_intent_status ON public.ai_dispatch_orphaned_acknowledgements (intent_id, reconciliation_status)")
    op.execute("CREATE INDEX idx_orphaned_ack_proj_pmid ON public.ai_dispatch_orphaned_acknowledgements (project_id, provider_message_id)")
    op.execute("ALTER TABLE public.ai_dispatch_orphaned_acknowledgements ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.ai_dispatch_orphaned_acknowledgements FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY rls_orphaned_ack_tenant ON public.ai_dispatch_orphaned_acknowledgements FOR ALL TO automio_app
            USING (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
            WITH CHECK (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
    """)
    op.execute("GRANT SELECT, INSERT, UPDATE ON public.ai_dispatch_orphaned_acknowledgements TO automio_app")
    op.execute("REVOKE DELETE ON public.ai_dispatch_orphaned_acknowledgements FROM automio_app")

    # 3. Table: ai_dispatch_audit_log (AUDIT-001-03)
    op.execute("""
        CREATE TABLE public.ai_dispatch_audit_log (
            audit_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            project_id UUID NOT NULL REFERENCES public.projects(id) ON DELETE RESTRICT,
            intent_id VARCHAR(64) NULL REFERENCES public.ai_dispatch_intents(intent_id) ON DELETE SET NULL,
            orphan_id VARCHAR(64) NULL REFERENCES public.ai_dispatch_orphaned_acknowledgements(orphan_id) ON DELETE SET NULL,
            event_type VARCHAR(64) NOT NULL,
            previous_state VARCHAR(64) NULL,
            new_state VARCHAR(64) NOT NULL,
            payload_hash VARCHAR(64) NULL,
            provider_message_id VARCHAR(128) NULL,
            metadata JSONB NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX idx_ai_dispatch_audit_log_proj ON public.ai_dispatch_audit_log (project_id)")
    op.execute("CREATE INDEX idx_ai_dispatch_audit_log_intent_created ON public.ai_dispatch_audit_log (intent_id, created_at)")
    op.execute("ALTER TABLE public.ai_dispatch_audit_log ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.ai_dispatch_audit_log FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY rls_ai_dispatch_audit_log_tenant ON public.ai_dispatch_audit_log FOR ALL TO automio_app
            USING (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
            WITH CHECK (project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid)
    """)
    op.execute("GRANT SELECT, INSERT ON public.ai_dispatch_audit_log TO automio_app")
    op.execute("REVOKE UPDATE, DELETE ON public.ai_dispatch_audit_log FROM automio_app")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # Drop in reverse dependency order
    op.execute("DROP POLICY IF EXISTS rls_ai_dispatch_audit_log_tenant ON public.ai_dispatch_audit_log;")
    op.execute("REVOKE ALL ON public.ai_dispatch_audit_log FROM automio_app;")
    op.execute("DROP INDEX IF EXISTS public.idx_ai_dispatch_audit_log_proj;")
    op.execute("DROP INDEX IF EXISTS public.idx_ai_dispatch_audit_log_intent_created;")
    op.execute("DROP TABLE IF EXISTS public.ai_dispatch_audit_log RESTRICT;")

    op.execute("DROP POLICY IF EXISTS rls_orphaned_ack_tenant ON public.ai_dispatch_orphaned_acknowledgements;")
    op.execute("REVOKE ALL ON public.ai_dispatch_orphaned_acknowledgements FROM automio_app;")
    op.execute("DROP INDEX IF EXISTS public.idx_orphaned_ack_proj;")
    op.execute("DROP INDEX IF EXISTS public.idx_orphaned_ack_intent_status;")
    op.execute("DROP INDEX IF EXISTS public.idx_orphaned_ack_proj_pmid;")
    op.execute("DROP TABLE IF EXISTS public.ai_dispatch_orphaned_acknowledgements RESTRICT;")

    op.execute("DROP POLICY IF EXISTS rls_ai_dispatch_intents_tenant ON public.ai_dispatch_intents;")
    op.execute("REVOKE ALL ON public.ai_dispatch_intents FROM automio_app;")
    op.execute("DROP INDEX IF EXISTS public.idx_ai_dispatch_intents_proj;")
    op.execute("DROP INDEX IF EXISTS public.idx_ai_dispatch_intents_cust_status;")
    op.execute("DROP INDEX IF EXISTS public.idx_ai_dispatch_intents_lease;")
    op.execute("DROP TABLE IF EXISTS public.ai_dispatch_intents RESTRICT;")
