-- Recovery Bootstrap (Phase 2: Post-Restore) for Isolated PostgreSQL 17.6 Drill
-- Execute as recovery_dba AFTER `pg_restore --no-owner --no-acl` and BEFORE `alembic upgrade head`.

\set ON_ERROR_STOP on

-- 1. Harden public schema and grant baseline USAGE to automio_app (matches Prod 2026_11_07_wa_sessions)
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO automio_app;
GRANT USAGE ON SCHEMA public TO automio_scheduler;

-- 2. Reconstruct pre-#1 table/sequence privileges stripped by `pg_restore --no-acl`
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO automio_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO automio_app;

-- 3. Widen alembic_version.version_num AFTER pg_restore (migrations #10-#22 use >32-char IDs)
ALTER TABLE public.alembic_version ALTER COLUMN version_num TYPE VARCHAR(64);

-- 4. Fail-loud post-restore security assertions
DO $$
DECLARE
    v_role text;
    v_bad_owner_count integer;
    v_bad_priv_count integer;
BEGIN
    -- No runtime or stub role may hold BYPASSRLS or SUPERUSER
    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname IN ('automio_app', 'automio_scheduler', 'anon', 'authenticated', 'service_role')
          AND (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole)
    ) THEN
        RAISE EXCEPTION 'Elevated attribute detected on runtime or stub role';
    END IF;

    -- No runtime role may be a member of recovery_dba or any superuser/stub role
    IF EXISTS (
        SELECT 1
        FROM pg_auth_members am
        JOIN pg_roles r ON r.oid = am.roleid
        JOIN pg_roles m ON m.oid = am.member
        WHERE m.rolname IN ('automio_app', 'automio_scheduler')
          AND (r.rolsuper OR r.rolbypassrls OR r.rolname IN ('recovery_dba', 'anon', 'authenticated', 'service_role'))
    ) THEN
        RAISE EXCEPTION 'Unexpected elevated membership detected for runtime role';
    END IF;

    -- No public object may be owned by automio_app or automio_scheduler
    SELECT count(*) INTO v_bad_owner_count
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public'
      AND pg_get_userbyid(c.relowner) IN ('automio_app', 'automio_scheduler');
    IF v_bad_owner_count > 0 THEN
        RAISE EXCEPTION 'Found % public objects owned by runtime roles', v_bad_owner_count;
    END IF;

    -- Stub roles and PUBLIC must have zero CREATE on public and zero table privileges
    IF has_schema_privilege('public', 'public', 'CREATE') THEN
        RAISE EXCEPTION 'PUBLIC must not retain CREATE on schema public';
    END IF;

    FOREACH v_role IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
        IF has_schema_privilege(v_role, 'public', 'USAGE')
           OR has_schema_privilege(v_role, 'public', 'CREATE') THEN
            RAISE EXCEPTION 'Stub role % must not hold schema privileges on public', v_role;
        END IF;
        SELECT count(*) INTO v_bad_priv_count
        FROM information_schema.role_table_grants
        WHERE grantee = v_role AND table_schema = 'public';
        IF v_bad_priv_count > 0 THEN
            RAISE EXCEPTION 'Stub role % holds % unexpected table grants', v_role, v_bad_priv_count;
        END IF;
    END LOOP;
END $$;
