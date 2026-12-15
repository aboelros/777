"""Unit source and contract tests for AUTH-011E webhook resolver ACL remediation."""

from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_DIR = Path(__file__).resolve().parents[2]
VERSIONS_DIR = BACKEND_DIR / "alembic" / "versions"
ORIG_MIG = "2026_11_26_webhook_discovery_fn.py"
REPAIR_MIG = "2026_11_26_webhook_resolver_acl_repair.py"
FN_SIG = "public.resolve_webhook_project_id(text, text, text[])"


@pytest.fixture(autouse=True)
def _isolated_mock_test_env(monkeypatch: pytest.MonkeyPatch):
    if not os.environ.get("TEST_DATABASE_URL"):
        mock_url = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
        monkeypatch.setenv("TEST_DATABASE_URL", mock_url)
        monkeypatch.setenv("APPROVED_TEST_DATABASE_URL", mock_url)
    from app.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _mig_src(filename: str) -> str:
    raw = (VERSIONS_DIR / filename).read_text(encoding="utf-8")
    return re.sub(r'"\s*\n\s*"', "", raw)


def _load_mig_module(filename: str):
    path = VERSIONS_DIR / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_01_original_migration_acl_before_owner_change() -> None:
    src = _mig_src(ORIG_MIG)
    revoke_stmt = f"REVOKE ALL ON FUNCTION {FN_SIG} FROM PUBLIC, anon, authenticated, service_role"
    grant_stmt = f"GRANT EXECUTE ON FUNCTION {FN_SIG} TO automio_app"
    alter_stmt = f"ALTER FUNCTION {FN_SIG} OWNER TO automio_webhook_resolver"
    assert revoke_stmt in src
    assert grant_stmt in src
    assert alter_stmt in src
    alter_idx = src.index(alter_stmt)
    assert src.index(revoke_stmt) < alter_idx
    assert src.index(grant_stmt) < alter_idx


def test_02_forward_migration_revokes_untrusted_principals() -> None:
    src = _mig_src(REPAIR_MIG)
    assert f"REVOKE ALL ON FUNCTION {FN_SIG} FROM PUBLIC, anon, authenticated, service_role" in src


def test_03_forward_migration_grants_execute_to_automio_app() -> None:
    src = _mig_src(REPAIR_MIG)
    assert f"GRANT EXECUTE ON FUNCTION {FN_SIG} TO automio_app" in src


@pytest.mark.parametrize("mig_name", [ORIG_MIG, REPAIR_MIG])
@pytest.mark.parametrize(
    "principal",
    ["public", "anon", "authenticated", "service_role", "automio_scheduler"],
)
def test_04_to_08_verification_blocks_forbidden_execute(mig_name: str, principal: str) -> None:
    src = _mig_src(mig_name)
    assert "has_function_privilege" in src
    assert "RAISE EXCEPTION" in src
    assert re.search(rf"['\"]{re.escape(principal)}['\"]", src)
    assert "'automio_app'" in src or '"automio_app"' in src


def test_09_orig_migration_revokes_set_and_inherit_preserving_admin_for_repair() -> None:
    src = _mig_src(ORIG_MIG)
    grant_role = "GRANT automio_webhook_resolver TO %I WITH INHERIT FALSE, SET TRUE"
    revoke_set = "REVOKE SET OPTION FOR automio_webhook_resolver FROM %I"
    revoke_inherit = "REVOKE INHERIT OPTION FOR automio_webhook_resolver FROM %I"
    assert grant_role in src
    assert revoke_set in src
    assert revoke_inherit in src
    assert src.index(grant_role) < src.index(revoke_set)
    assert src.index(grant_role) < src.index(revoke_inherit)
    assert "REVOKE automio_webhook_resolver FROM %I" not in src
    assert "REVOKE ADMIN OPTION FOR automio_webhook_resolver FROM %I" not in src
    assert "pg_auth_members" in src
    assert "set_option" in src
    assert "inherit_option" in src


def test_10_repair_migration_temp_role_grant_and_full_admin_revoke() -> None:
    src = _mig_src(REPAIR_MIG)
    grant_role = "GRANT automio_webhook_resolver TO %I WITH INHERIT FALSE, SET TRUE"
    revoke_role = "REVOKE automio_webhook_resolver FROM %I"
    assert grant_role in src
    assert revoke_role in src
    assert src.index(grant_role) < src.index(revoke_role)
    assert "pg_auth_members" in src
    assert "set_option" in src
    assert "inherit_option" in src
    assert "admin_option" in src
    assert "grantor" in src
    assert "REVOKE ADMIN OPTION FOR automio_webhook_resolver FROM %I" in src


def test_11_schema_create_privilege_never_granted_in_repair_and_revoked_in_orig() -> None:
    orig = _mig_src(ORIG_MIG)
    repair = _mig_src(REPAIR_MIG)
    assert "GRANT CREATE ON SCHEMA public TO automio_webhook_resolver" not in repair
    assert "has_schema_privilege('automio_webhook_resolver', 'public', 'CREATE')" in orig
    assert "has_schema_privilege('automio_webhook_resolver', 'public', 'CREATE')" in repair
    grant_create = "GRANT CREATE ON SCHEMA public TO automio_webhook_resolver;"
    revoke_create = "REVOKE CREATE ON SCHEMA public FROM automio_webhook_resolver;"
    assert grant_create in orig and revoke_create in orig
    assert orig.index(grant_create) < orig.index(revoke_create)
    assert orig.index(revoke_create) < orig.index(
        "has_schema_privilege('automio_webhook_resolver', 'public', 'CREATE')"
    )


@pytest.mark.parametrize("mig_name", [ORIG_MIG, REPAIR_MIG])
def test_12_fail_loud_raise_exception_without_swallowed_errors(mig_name: str) -> None:
    src = _mig_src(mig_name)
    assert "RAISE EXCEPTION" in src
    assert not re.search(r"EXCEPTION\s+WHEN\b", src, re.IGNORECASE)


def test_13_forward_migration_uses_set_local_role_inside_transaction() -> None:
    src = _mig_src(REPAIR_MIG)
    assert "SET LOCAL ROLE automio_webhook_resolver" in src
    assert "RESET ROLE" in src
    set_idx = src.index("SET LOCAL ROLE automio_webhook_resolver")
    reset_idx = src.index("RESET ROLE", set_idx)
    revoke_idx = src.index(
        f"REVOKE ALL ON FUNCTION {FN_SIG} FROM PUBLIC, anon, authenticated, service_role, automio_scheduler",
        set_idx,
    )
    grant_idx = src.index(f"GRANT EXECUTE ON FUNCTION {FN_SIG} TO automio_app", set_idx)
    assert set_idx < revoke_idx < grant_idx < reset_idx


def test_14_alembic_revision_chain_is_linear_single_head() -> None:
    orig_mod = _load_mig_module(ORIG_MIG)
    repair_mod = _load_mig_module(REPAIR_MIG)
    assert orig_mod.revision == "2026_11_26_webhook_discovery_fn"
    assert repair_mod.revision == "2026_11_26_webhook_resolver_acl_repair"
    assert repair_mod.down_revision == "2026_11_26_webhook_discovery_fn"

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert len(script.get_heads()) == 1
    assert all(not isinstance(revision.down_revision, tuple) for revision in script.walk_revisions())
    rev = script.get_revision("2026_11_26_webhook_resolver_acl_repair")
    assert rev is not None and rev.down_revision == "2026_11_26_webhook_discovery_fn"


def test_15_original_resolver_body_and_rls_policy_preserved() -> None:
    src = _mig_src(ORIG_MIG)
    for token in (
        "CREATE POLICY rls_integrations_resolver_lookup",
        "ON public.integrations",
        "FOR SELECT",
        "TO automio_webhook_resolver",
        "USING (status IN ('CONNECTED'::public.integrationstatus, 'PENDING'::public.integrationstatus))",
        "SECURITY DEFINER",
        "SET search_path TO 'pg_catalog', 'public', 'pg_temp'",
        "p_platform = 'meta' AND p_channel = 'whatsapp'",
        "p_platform = 'meta' AND p_channel IN ('instagram', 'facebook')",
        "p_platform = 'wa_gateway'",
        "p_platform = 'telegram'",
        "p_platform = 'shopify'",
        "p_platform = 'tiktok'",
        "IF v_row_count <> 1 OR v_proj_count <> 1 THEN",
    ):
        assert token in src


def test_16_repair_downgrade_fails_closed_and_never_reopens_broad_execute() -> None:
    mod = _load_mig_module(REPAIR_MIG)
    src = _mig_src(REPAIR_MIG)
    down_src = src.split("def downgrade()", 1)[1]
    for role in ("PUBLIC", "anon", "authenticated", "service_role"):
        assert not re.search(rf"GRANT\s+EXECUTE.*\b{role}\b", down_src, re.IGNORECASE)
    with pytest.raises(NotImplementedError, match="prohibited"):
        mod.downgrade()


def test_17_no_unintended_role_granted_resolver_membership() -> None:
    for mig in (ORIG_MIG, REPAIR_MIG):
        src = _mig_src(mig)
        for untrusted in ("PUBLIC", "anon", "authenticated", "service_role", "automio_app", "automio_scheduler"):
            assert not re.search(rf"GRANT\s+automio_webhook_resolver\s+TO\s+{untrusted}\b", src, re.IGNORECASE)
    repair_src = _mig_src(REPAIR_MIG)
    assert "Runtime or API role must not hold membership in automio_webhook_resolver" in repair_src


def test_18_resolver_role_least_privilege_and_no_static_passwords_or_role_mutations() -> None:
    orig_src = _mig_src(ORIG_MIG)
    assert "CREATE ROLE automio_webhook_resolver NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS" in orig_src
    for mig_name in (ORIG_MIG, REPAIR_MIG):
        src = _mig_src(mig_name)
        assert not re.search(r"\bPASSWORD\b", src, re.IGNORECASE)
        assert not re.search(r"\bALTER\s+ROLE\s+(automio_app|automio_scheduler)\b", src, re.IGNORECASE)
        assert not re.search(r"\bSUPERUSER\b(?!\s*--)", src) or "NOSUPERUSER" in src
