"""Create narrow SECURITY DEFINER function for pre-tenant webhook integration discovery.

Revision ID: 2026_11_26_webhook_discovery_fn
Revises: 2026_11_26_dispatch_intent_sent_chk
Create Date: 2026-11-26 19:55:00.000000
"""

from typing import Sequence, Union
from alembic import op

revision: str = "2026_11_26_webhook_discovery_fn"
down_revision: Union[str, None] = "2026_11_26_dispatch_intent_sent_chk"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_webhook_resolver') THEN
                CREATE ROLE automio_webhook_resolver NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
            END IF;
        END $$;
    """)

    op.execute("GRANT USAGE ON SCHEMA public TO automio_webhook_resolver;")
    op.execute(
        "GRANT SELECT (id, project_id, provider, status, config, extra_data) "
        "ON public.integrations TO automio_webhook_resolver;"
    )
    op.execute("DROP POLICY IF EXISTS rls_integrations_resolver_lookup ON public.integrations;")
    op.execute("""
        CREATE POLICY rls_integrations_resolver_lookup
        ON public.integrations
        FOR SELECT
        TO automio_webhook_resolver
        USING (status IN ('CONNECTED'::public.integrationstatus, 'PENDING'::public.integrationstatus));
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION public.resolve_webhook_project_id(
            p_platform text,
            p_channel text,
            p_identifiers text[]
        )
        RETURNS uuid
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path TO 'pg_catalog', 'public', 'pg_temp'
        AS $$
        DECLARE
            v_row_count integer := 0;
            v_proj_count integer := 0;
            v_project_id uuid;
        BEGIN
            IF p_platform IS NULL OR p_identifiers IS NULL OR coalesce(array_length(p_identifiers, 1), 0) = 0 THEN
                RETURN NULL;
            END IF;

            IF p_platform = 'meta' AND p_channel = 'whatsapp' THEN
                SELECT count(*), count(DISTINCT i.project_id), min(i.project_id::text)::uuid
                INTO v_row_count, v_proj_count, v_project_id
                FROM public.integrations i
                WHERE i.provider = 'whatsapp'
                  AND i.status = 'CONNECTED'::public.integrationstatus
                  AND (
                    nullif(trim(i.extra_data->>'phone_number_id'), '') = ANY(p_identifiers)
                    OR nullif(trim(i.config->>'phone_number_id'), '') = ANY(p_identifiers)
                  );

            ELSIF p_platform = 'meta' AND p_channel IN ('instagram', 'facebook') THEN
                SELECT count(*), count(DISTINCT i.project_id), min(i.project_id::text)::uuid
                INTO v_row_count, v_proj_count, v_project_id
                FROM public.integrations i
                WHERE i.provider = ANY(
                    CASE WHEN p_channel = 'instagram'
                         THEN ARRAY['instagram', 'facebook', 'meta']
                         ELSE ARRAY['facebook', 'meta']
                    END
                )
                  AND i.status = 'CONNECTED'::public.integrationstatus
                  AND (
                    nullif(trim(i.config->>'instagram_business_account_id'), '') = ANY(p_identifiers)
                    OR nullif(trim(i.extra_data->>'instagram_business_account_id'), '') = ANY(p_identifiers)
                    OR nullif(trim(i.config->>'page_id'), '') = ANY(p_identifiers)
                    OR nullif(trim(i.extra_data->>'page_id'), '') = ANY(p_identifiers)
                    OR EXISTS (
                        SELECT 1 FROM jsonb_array_elements_text(
                            CASE WHEN jsonb_typeof(i.config->'linked_account_ids') = 'array'
                                 THEN i.config->'linked_account_ids' ELSE '[]'::jsonb END
                        ) AS x(val)
                        WHERE nullif(trim(x.val), '') = ANY(p_identifiers)
                    )
                    OR EXISTS (
                        SELECT 1 FROM jsonb_array_elements_text(
                            CASE WHEN jsonb_typeof(i.extra_data->'linked_account_ids') = 'array'
                                 THEN i.extra_data->'linked_account_ids' ELSE '[]'::jsonb END
                        ) AS y(val)
                        WHERE nullif(trim(y.val), '') = ANY(p_identifiers)
                    )
                  );

            ELSIF p_platform = 'wa_gateway' THEN
                SELECT count(*), count(DISTINCT i.project_id), min(i.project_id::text)::uuid
                INTO v_row_count, v_proj_count, v_project_id
                FROM public.integrations i
                WHERE i.provider = 'whatsapp'
                  AND i.status IN ('CONNECTED'::public.integrationstatus, 'PENDING'::public.integrationstatus)
                  AND (
                    i.extra_data->>'provider' IN ('wa_gateway', 'baileys', 'go_whatsapp')
                    OR i.config->>'whatsapp_provider' IN ('wa_gateway', 'baileys', 'go_whatsapp')
                  )
                  AND coalesce(
                    nullif(trim(i.extra_data->>'session_id'), ''),
                    nullif(trim(i.config->>'session_id'), ''),
                    i.id::text
                  ) = ANY(p_identifiers);

            ELSIF p_platform = 'telegram' THEN
                SELECT count(*), count(DISTINCT i.project_id), min(i.project_id::text)::uuid
                INTO v_row_count, v_proj_count, v_project_id
                FROM public.integrations i
                WHERE i.provider = 'telegram'
                  AND i.status = 'CONNECTED'::public.integrationstatus
                  AND lower(nullif(trim(coalesce(i.config->>'webhook_secret_hash', '')), '')) = ANY(p_identifiers);

            ELSIF p_platform = 'shopify' THEN
                SELECT count(*), count(DISTINCT i.project_id), min(i.project_id::text)::uuid
                INTO v_row_count, v_proj_count, v_project_id
                FROM public.integrations i
                WHERE i.provider = 'shopify'
                  AND i.status = 'CONNECTED'::public.integrationstatus
                  AND lower(nullif(trim(coalesce(i.config->>'shop_domain', '')), '')) = ANY(p_identifiers);

            ELSIF p_platform = 'tiktok' THEN
                SELECT count(*), count(DISTINCT i.project_id), min(i.project_id::text)::uuid
                INTO v_row_count, v_proj_count, v_project_id
                FROM public.integrations i
                WHERE i.provider = 'tiktok'
                  AND i.status = 'CONNECTED'::public.integrationstatus
                  AND (
                    nullif(trim(i.config->>'shop_id'), '') = ANY(p_identifiers)
                    OR nullif(trim(i.extra_data->>'shop_id'), '') = ANY(p_identifiers)
                  );
            ELSE
                RETURN NULL;
            END IF;

            IF v_row_count <> 1 OR v_proj_count <> 1 THEN
                RETURN NULL;
            END IF;

            RETURN v_project_id;
        END;
        $$;
    """)

    op.execute(
        "REVOKE ALL ON FUNCTION public.resolve_webhook_project_id(text, text, text[]) "
        "FROM PUBLIC, anon, authenticated, service_role;"
    )
    op.execute("GRANT EXECUTE ON FUNCTION public.resolve_webhook_project_id(text, text, text[]) TO automio_app;")
    op.execute("""
        DO $$
        DECLARE
            v_fn text := 'public.resolve_webhook_project_id(text, text, text[])';
            v_role text;
        BEGIN
            IF has_function_privilege('public', v_fn, 'EXECUTE') THEN
                RAISE EXCEPTION 'PUBLIC must not have EXECUTE on %', v_fn;
            END IF;
            FOREACH v_role IN ARRAY ARRAY['anon', 'authenticated', 'service_role', 'automio_scheduler'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role)
                   AND has_function_privilege(v_role, v_fn, 'EXECUTE') THEN
                    RAISE EXCEPTION 'Role % must not have EXECUTE on %', v_role, v_fn;
                END IF;
            END LOOP;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_app')
               OR NOT has_function_privilege('automio_app', v_fn, 'EXECUTE') THEN
                RAISE EXCEPTION 'Role automio_app must have EXECUTE on %', v_fn;
            END IF;
        END $$;
    """)

    op.execute("GRANT CREATE ON SCHEMA public TO automio_webhook_resolver;")
    op.execute(
        "DO $$ BEGIN "
        "EXECUTE format('GRANT automio_webhook_resolver TO %I WITH INHERIT FALSE, SET TRUE', current_user); "
        "END $$;"
    )
    op.execute("ALTER FUNCTION public.resolve_webhook_project_id(text, text, text[]) OWNER TO automio_webhook_resolver;")
    op.execute("""
        DO $$
        DECLARE
            v_cu_oid oid := (SELECT oid FROM pg_roles WHERE rolname = current_user);
        BEGIN
            EXECUTE format('REVOKE automio_webhook_resolver FROM %I', current_user);
            IF EXISTS (
                SELECT 1
                FROM pg_auth_members
                WHERE roleid = 'automio_webhook_resolver'::regrole
                  AND member = v_cu_oid
                  AND grantor = v_cu_oid
                  AND admin_option = true
            ) THEN
                EXECUTE format('REVOKE ADMIN OPTION FOR automio_webhook_resolver FROM %I', current_user);
            END IF;
        END $$;
    """)
    op.execute("REVOKE CREATE ON SCHEMA public FROM automio_webhook_resolver;")
    op.execute("""
        DO $$
        DECLARE
            v_cu_oid oid := (SELECT oid FROM pg_roles WHERE rolname = current_user);
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_auth_members
                WHERE roleid = 'automio_webhook_resolver'::regrole
                  AND member = v_cu_oid
                  AND (set_option OR inherit_option)
            ) THEN
                RAISE EXCEPTION 'Residual automio_webhook_resolver membership options remain for %', current_user;
            END IF;
            IF has_schema_privilege('automio_webhook_resolver', 'public', 'CREATE') THEN
                RAISE EXCEPTION 'automio_webhook_resolver must not retain CREATE on schema public';
            END IF;
        END $$;
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("REVOKE ALL ON FUNCTION public.resolve_webhook_project_id(text, text, text[]) FROM automio_app;")
    op.execute("DROP FUNCTION IF EXISTS public.resolve_webhook_project_id(text, text, text[]);")
    op.execute("DROP POLICY IF EXISTS rls_integrations_resolver_lookup ON public.integrations;")
    op.execute("REVOKE ALL ON public.integrations FROM automio_webhook_resolver;")
    op.execute("REVOKE USAGE ON SCHEMA public FROM automio_webhook_resolver;")
