"""
Regression tests for AUTH-011G.2.27E / AUTH-011G.2.27E.2:
1. Pilot startup migrations hard-denied (unset, false, and true fails closed) across migration_guard, render_start.sh, and start.sh.
2. Pilot build-time migrations hard-denied.
3. Production, staging, development, and test policies preserved.
4. General Settings no longer loads MIGRATION_DATABASE_URL.
5. Explicit Alembic execution in pilot requires MIGRATION_DATABASE_URL with zero fallback.
6. Scheduler discovery requires SCHEDULER_DATABASE_URL with zero fallback.
"""

from pathlib import Path
from types import SimpleNamespace
import pytest

from app.core.config import Settings
from app.core.database_guard import resolve_alembic_database_url
from app.core.migration_guard import (
    evaluate_build_migration_policy,
    evaluate_startup_migration_policy,
    normalize_environment,
)
from app.core.runtime_url_resolver import resolve_runtime_database_url
from app.core.scheduler_session import resolve_scheduler_database_url


@pytest.mark.parametrize("flag", ["", "false", "0"])
def test_pilot_disables_startup_migrations_when_unset_or_false(flag):
    allowed, reason = evaluate_startup_migration_policy("pilot", flag)
    assert allowed is False
    assert "disabled in pilot" in reason.lower()


@pytest.mark.parametrize("env_name", ["pilot", "PILOT"])
@pytest.mark.parametrize("flag", ["true", "1", "yes"])
def test_pilot_startup_migrations_fail_closed_when_true(env_name, flag):
    allowed, reason = evaluate_startup_migration_policy(env_name, flag)
    assert allowed is False
    assert "FAIL CLOSED" in reason
    assert "prohibited in pilot" in reason.lower()


def test_staging_preserves_disabled_by_default_and_explicit_opt_in():
    assert evaluate_startup_migration_policy("staging", "")[0] is False
    assert evaluate_startup_migration_policy("staging", "true")[0] is True


@pytest.mark.parametrize("env_name", ["production", "prod"])
@pytest.mark.parametrize("flag", ["", "true", "1"])
def test_production_and_prod_always_prohibit_startup_migrations(env_name, flag):
    allowed, _ = evaluate_startup_migration_policy(env_name, flag)
    assert allowed is False


@pytest.mark.parametrize("env_name", ["development", "dev", "local", "test", "testing"])
def test_dev_and_test_remain_compatible(env_name):
    assert evaluate_startup_migration_policy(env_name, "")[0] is True
    assert evaluate_startup_migration_policy(env_name, "false")[0] is False


@pytest.mark.parametrize("ambiguous_env", ["preview", "qa", "unknown_env"])
def test_ambiguous_environment_fails_closed_for_startup_migrations(ambiguous_env):
    allowed, reason = evaluate_startup_migration_policy(ambiguous_env, "true")
    assert allowed is False
    assert "FAIL CLOSED" in reason


def test_build_migration_policy_hard_denies_pilot():
    assert normalize_environment("pilot") == "pilot"
    assert evaluate_build_migration_policy("pilot", "")[0] is False
    allowed, reason = evaluate_build_migration_policy("pilot", "true")
    assert allowed is False
    assert "FAIL CLOSED" in reason


def test_shell_entrypoints_hard_deny_pilot_startup_migrations():
    for rel in ("render_start.sh", "start.sh"):
        txt = Path(rel).read_text(encoding="utf-8")
        assert 'elif [ "$ENVIRONMENT_LOWER" = "pilot" ]; then' in txt
        assert "FAIL CLOSED: RUN_MIGRATIONS_ON_STARTUP=true is strictly PROHIBITED in pilot." in txt
        assert "exit 1" in txt


def test_general_settings_does_not_define_migration_database_url():
    assert "MIGRATION_DATABASE_URL" not in Settings.model_fields


def test_alembic_in_pilot_requires_explicit_migration_url_without_fallback(monkeypatch):
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.setenv("APP_DATABASE_URL", "postgresql+asyncpg://automio_app:pw@aws-0-eu-central-1.pooler.supabase.com:6543/postgres")
    monkeypatch.setenv("SCHEDULER_DATABASE_URL", "postgresql+asyncpg://automio_scheduler:pw@aws-0-eu-central-1.pooler.supabase.com:6543/postgres")

    pilot_settings = SimpleNamespace(
        ENVIRONMENT="pilot",
        is_production=False,
        APP_DATABASE_URL="postgresql+asyncpg://automio_app:pw@aws-0-eu-central-1.pooler.supabase.com:6543/postgres",
        DATABASE_URL="",
    )
    with pytest.raises(RuntimeError, match="FAIL CLOSED: MIGRATION_DATABASE_URL is required"):
        resolve_alembic_database_url(pilot_settings, is_offline=False, is_test_active=False)

    explicit_mig = "postgresql+asyncpg://postgres.cigkoowywstooxwonvdk:dba_pw@aws-0-eu-central-1.pooler.supabase.com:5432/postgres"
    monkeypatch.setenv("MIGRATION_DATABASE_URL", explicit_mig)
    assert resolve_alembic_database_url(pilot_settings, is_offline=False, is_test_active=False) == explicit_mig


def test_runtime_and_scheduler_do_not_require_or_fallback_to_migration_url(monkeypatch):
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.delenv("SCHEDULER_DATABASE_URL", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "pilot")

    app_url = "postgresql+asyncpg://automio_app:app_pw@aws-0-eu-central-1.pooler.supabase.com:6543/postgres"
    ok_settings = SimpleNamespace(ENVIRONMENT="pilot", is_production=False, APP_DATABASE_URL=app_url)
    assert resolve_runtime_database_url(ok_settings, is_test_active=False) == app_url

    monkeypatch.setenv("APP_DATABASE_URL", app_url)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql+asyncpg://postgres:dba_pw@db:5432/postgres")
    with pytest.raises(RuntimeError, match="FAIL CLOSED: SCHEDULER_DATABASE_URL"):
        resolve_scheduler_database_url()
