-- Recovery Bootstrap (Phase 1: Pre-Restore) for Isolated PostgreSQL 17.6 Drill
-- Execute as bootstrap superuser BEFORE `pg_restore --no-owner --no-acl`.
-- Never embeds passwords; supply role passwords via psql variables or interactive `\password`.

\set ON_ERROR_STOP on

DO $$
BEGIN
    -- 1. Supabase-managed NOLOGIN stub roles required by migrations #5, #20, #21
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        CREATE ROLE anon NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        CREATE ROLE authenticated NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        CREATE ROLE service_role NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;

    -- 2. Non-superuser CREATEROLE migration executor (mirrors Supabase postgres attributes)
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'recovery_dba') THEN
        CREATE ROLE recovery_dba WITH LOGIN NOSUPERUSER BYPASSRLS NOCREATEDB CREATEROLE INHERIT;
    ELSE
        ALTER ROLE recovery_dba WITH LOGIN NOSUPERUSER BYPASSRLS NOCREATEDB CREATEROLE INHERIT;
    END IF;

    -- 3. Pre-provisioned runtime roles (passwords set interactively after bootstrap)
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_app') THEN
        CREATE ROLE automio_app WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
    ELSE
        ALTER ROLE automio_app WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_scheduler') THEN
        CREATE ROLE automio_scheduler WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
    ELSE
        ALTER ROLE automio_scheduler WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;

    -- 4. Grant ADMIN OPTION on runtime roles to recovery_dba (mirrors Supabase postgres)
    --    and ensure automio_webhook_resolver is NOT pre-created (owned by migration #20).
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'automio_webhook_resolver') THEN
        RAISE EXCEPTION 'automio_webhook_resolver must not be pre-created before migration #20';
    END IF;

    GRANT automio_app TO recovery_dba WITH ADMIN OPTION;
    GRANT automio_scheduler TO recovery_dba WITH ADMIN OPTION;
END $$;

-- Fail-loud pre-restore assertions
DO $$
DECLARE
    v_role record;
    v_stub text;
BEGIN
    FOREACH v_stub IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
        SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole
        INTO v_role
        FROM pg_roles WHERE rolname = v_stub;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Required stub role % is missing', v_stub;
        END IF;
        IF v_role.rolcanlogin OR v_role.rolsuper OR v_role.rolbypassrls OR v_role.rolcreatedb OR v_role.rolcreaterole THEN
            RAISE EXCEPTION 'Stub role % has unexpected elevated attributes', v_stub;
        END IF;
    END LOOP;

    SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolinherit
    INTO v_role FROM pg_roles WHERE rolname = 'automio_app';
    IF NOT FOUND OR NOT v_role.rolcanlogin OR v_role.rolsuper OR v_role.rolbypassrls
       OR v_role.rolcreatedb OR v_role.rolcreaterole OR NOT v_role.rolinherit THEN
        RAISE EXCEPTION 'automio_app attributes do not match least-privilege specification';
    END IF;

    SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolinherit
    INTO v_role FROM pg_roles WHERE rolname = 'automio_scheduler';
    IF NOT FOUND OR NOT v_role.rolcanlogin OR v_role.rolsuper OR v_role.rolbypassrls
       OR v_role.rolcreatedb OR v_role.rolcreaterole OR v_role.rolinherit THEN
        RAISE EXCEPTION 'automio_scheduler attributes do not match least-privilege specification';
    END IF;
END $$;
