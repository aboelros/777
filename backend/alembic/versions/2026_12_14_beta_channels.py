"""Enable Messenger and expand only reviewed legacy beta subscriptions.

Two slots may be an intentional restriction. Review original subscription IDs
against merchant entitlements before upgrading. Pass only confirmed defaults
via Alembic -x beta_slot_ids=<subscription-uuid>,<subscription-uuid>.
Omitting the list preserves all existing entitlements. Use the subscription
admin override for separately reviewed adjustments after this revision.
"""
from uuid import UUID

import sqlalchemy as sa
from alembic import op

revision = "2026_12_14_beta_channels"
down_revision = "2026_12_13_beta_trial_owner"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        WITH changed AS (
            UPDATE public.integration_global_policies
               SET is_enabled = true, version = version + 1, updated_at = now(),
                   reason = 'Closed Beta Messenger default'
             WHERE provider = 'facebook' AND NOT is_enabled AND version = 1
               AND updated_by = 'system' AND reason = 'Initial Beta default: disabled'
            RETURNING provider, reason
        )
        INSERT INTO public.integration_policy_audit_logs
            (id, admin_actor, provider, scope, previous_enabled, new_enabled, reason)
        SELECT gen_random_uuid(), 'system', provider, 'global', false, true, reason FROM changed
    """)
    # A historical admin audit record does not identify the fields edited.
    config = op.get_context().config
    args = getattr(getattr(config, "cmd_opts", None), "x", None) or []
    approved = {UUID(item) for arg in args if arg.startswith("beta_slot_ids=")
                for item in arg.split("=", 1)[1].split(",")}
    if not approved:
        return
    result = op.get_bind().execute(sa.text("""
        UPDATE public.subscriptions SET limit_integrations = 3
         WHERE id IN :approved AND extra_data->>'plan' = 'beta_trial' AND status::text = 'TRIAL'
           AND limit_integrations = 2 AND trial_ends_at > now() AND expires_at > now()
           AND started_at <= now() AND started_at + interval '7 days' > now()
    """).bindparams(sa.bindparam("approved", expanding=True)), {"approved": list(approved)})
    if result.rowcount != len(approved):
        raise RuntimeError("Reviewed beta subscriptions changed or are ineligible. Recheck the list.")


def downgrade():
    raise RuntimeError("Closed Beta channel defaults are forward only")
