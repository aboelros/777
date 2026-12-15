-- Read-only preflight: enumerates every supported webhook identifier independently
-- across config and extra_data for CONNECTED/PENDING integrations, handling malformed
-- JSONB arrays safely and detecting intra-project, cross-project, and cross-field collisions.

WITH expanded AS (
    -- 1. Meta WhatsApp: extra_data.phone_number_id and config.phone_number_id
    SELECT i.id AS integration_id, i.project_id, i.provider, i.status::text AS status,
           'meta_whatsapp' AS namespace, 'phone_number_id' AS id_type,
           'extra_data.phone_number_id' AS source_path,
           nullif(trim(i.extra_data->>'phone_number_id'), '') AS canonical_id
    FROM public.integrations i
    WHERE i.provider = 'whatsapp' AND i.status = 'CONNECTED'::public.integrationstatus
    UNION ALL
    SELECT i.id, i.project_id, i.provider, i.status::text,
           'meta_whatsapp', 'phone_number_id', 'config.phone_number_id',
           nullif(trim(i.config->>'phone_number_id'), '')
    FROM public.integrations i
    WHERE i.provider = 'whatsapp' AND i.status = 'CONNECTED'::public.integrationstatus

    UNION ALL
    -- 2. Meta Social (Instagram/Facebook): page_id, instagram_business_account_id, linked_account_ids
    SELECT i.id, i.project_id, i.provider, i.status::text,
           'meta_social', v.id_type, v.source_path, nullif(trim(v.val), '')
    FROM public.integrations i,
         LATERAL (VALUES
             ('page_id', 'config.page_id', i.config->>'page_id'),
             ('page_id', 'extra_data.page_id', i.extra_data->>'page_id'),
             ('instagram_business_account_id', 'config.instagram_business_account_id', i.config->>'instagram_business_account_id'),
             ('instagram_business_account_id', 'extra_data.instagram_business_account_id', i.extra_data->>'instagram_business_account_id')
         ) AS v(id_type, source_path, val)
    WHERE i.provider IN ('instagram', 'facebook', 'meta') AND i.status = 'CONNECTED'::public.integrationstatus
    UNION ALL
    SELECT i.id, i.project_id, i.provider, i.status::text,
           'meta_social', 'linked_account_ids', 'config.linked_account_ids', nullif(trim(val), '')
    FROM public.integrations i,
         LATERAL jsonb_array_elements_text(
             CASE WHEN jsonb_typeof(i.config->'linked_account_ids') = 'array' THEN i.config->'linked_account_ids' ELSE '[]'::jsonb END
         ) AS val
    WHERE i.provider IN ('instagram', 'facebook', 'meta') AND i.status = 'CONNECTED'::public.integrationstatus
    UNION ALL
    SELECT i.id, i.project_id, i.provider, i.status::text,
           'meta_social', 'linked_account_ids', 'extra_data.linked_account_ids', nullif(trim(val), '')
    FROM public.integrations i,
         LATERAL jsonb_array_elements_text(
             CASE WHEN jsonb_typeof(i.extra_data->'linked_account_ids') = 'array' THEN i.extra_data->'linked_account_ids' ELSE '[]'::jsonb END
         ) AS val
    WHERE i.provider IN ('instagram', 'facebook', 'meta') AND i.status = 'CONNECTED'::public.integrationstatus

    UNION ALL
    -- 3. WA Gateway / Baileys: extra_data.session_id, config.session_id, and fallback integration.id
    SELECT i.id, i.project_id, i.provider, i.status::text,
           'wa_gateway', v.id_type, v.source_path, nullif(trim(v.val), '')
    FROM public.integrations i,
         LATERAL (VALUES
             ('session_id', 'extra_data.session_id', i.extra_data->>'session_id'),
             ('session_id', 'config.session_id', i.config->>'session_id'),
             ('integration_id_fallback', 'integrations.id', i.id::text)
         ) AS v(id_type, source_path, val)
    WHERE i.provider = 'whatsapp' AND i.status IN ('CONNECTED'::public.integrationstatus, 'PENDING'::public.integrationstatus)
      AND (i.extra_data->>'provider' IN ('wa_gateway', 'baileys', 'go_whatsapp')
           OR i.config->>'whatsapp_provider' IN ('wa_gateway', 'baileys', 'go_whatsapp'))

    UNION ALL
    -- 4. Telegram: lower(trim(config.bot_username))
    SELECT i.id, i.project_id, i.provider, i.status::text,
           'telegram', 'bot_username', 'config.bot_username',
           lower(trim(nullif(i.config->>'bot_username', '')))
    FROM public.integrations i
    WHERE i.provider = 'telegram' AND i.status = 'CONNECTED'::public.integrationstatus

    UNION ALL
    -- 5. Shopify: lower(trim(config.shop_domain))
    SELECT i.id, i.project_id, i.provider, i.status::text,
           'shopify', 'shop_domain', 'config.shop_domain',
           lower(trim(nullif(i.config->>'shop_domain', '')))
    FROM public.integrations i
    WHERE i.provider = 'shopify' AND i.status = 'CONNECTED'::public.integrationstatus

    UNION ALL
    -- 6. TikTok Shop: config.shop_id / extra_data.shop_id
    SELECT i.id, i.project_id, i.provider, i.status::text,
           'tiktok', v.id_type, v.source_path, nullif(trim(v.val), '')
    FROM public.integrations i,
         LATERAL (VALUES
             ('shop_id', 'config.shop_id', i.config->>'shop_id'),
             ('shop_id', 'extra_data.shop_id', i.extra_data->>'shop_id')
         ) AS v(id_type, source_path, val)
    WHERE i.provider = 'tiktok' AND i.status IN ('CONNECTED'::public.integrationstatus, 'PENDING'::public.integrationstatus)
)
SELECT namespace,
       canonical_id,
       array_agg(DISTINCT id_type) AS identifier_types,
       array_agg(DISTINCT source_path) AS source_paths,
       array_agg(DISTINCT provider) AS providers,
       array_agg(DISTINCT status) AS statuses,
       array_agg(DISTINCT integration_id) AS integration_ids,
       array_agg(DISTINCT project_id) AS project_ids,
       count(DISTINCT integration_id) AS row_count,
       count(DISTINCT project_id) AS project_count
FROM expanded
WHERE canonical_id IS NOT NULL
GROUP BY namespace, canonical_id
HAVING count(DISTINCT integration_id) > 1;

-- Intra-row config vs extra_data conflict check (same integration_id, same id_type, differing values)
WITH row_vals AS (
    SELECT i.id AS integration_id, i.project_id, i.provider, 'phone_number_id' AS id_type,
           nullif(trim(i.config->>'phone_number_id'), '') AS cfg_val,
           nullif(trim(i.extra_data->>'phone_number_id'), '') AS ext_val
    FROM public.integrations i WHERE i.provider = 'whatsapp' AND i.status = 'CONNECTED'::public.integrationstatus
    UNION ALL
    SELECT i.id, i.project_id, i.provider, 'session_id',
           nullif(trim(i.config->>'session_id'), ''), nullif(trim(i.extra_data->>'session_id'), '')
    FROM public.integrations i WHERE i.provider = 'whatsapp' AND i.status IN ('CONNECTED'::public.integrationstatus, 'PENDING'::public.integrationstatus)
    UNION ALL
    SELECT i.id, i.project_id, i.provider, 'shop_id',
           nullif(trim(i.config->>'shop_id'), ''), nullif(trim(i.extra_data->>'shop_id'), '')
    FROM public.integrations i WHERE i.provider = 'tiktok' AND i.status IN ('CONNECTED'::public.integrationstatus, 'PENDING'::public.integrationstatus)
)
SELECT integration_id, project_id, provider, id_type, cfg_val, ext_val
FROM row_vals
WHERE cfg_val IS NOT NULL AND ext_val IS NOT NULL AND cfg_val <> ext_val;
