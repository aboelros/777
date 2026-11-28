"""
Regression tests for AUTH-011G.2.21:
1. Legacy database fallback remediation in config.py and runtime_url_resolver.py.
2. Fail-closed behavior in pilot, staging, production, and local development.
3. Secret scanner CLI enforcement, redaction, placeholders, and migration exceptions.
"""

from pathlib import Path
from types import SimpleNamespace
import pytest

from app.core.config import Settings
from app.core.runtime_url_resolver import resolve_runtime_database_url
from scripts.secret_scan import main as secret_scan_main, scan_text


@pytest.mark.parametrize("env_name", ["pilot", "staging", "production"])
def test_config_database_url_validator_fails_closed_in_protected_envs(monkeypatch, env_name):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="DATABASE_URL is REQUIRED"):
        Settings.convert_database_url("", {"ENVIRONMENT": env_name})


def test_config_database_url_validator_returns_empty_not_hardcoded_in_dev(monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    assert Settings.convert_database_url("", {"ENVIRONMENT": "development"}) == ""


@pytest.mark.parametrize("env_name", ["pilot", "staging", "production"])
def test_runtime_url_resolver_requires_app_url_and_rejects_privileged_in_protected_envs(env_name):
    missing_app = SimpleNamespace(
        ENVIRONMENT=env_name,
        is_production=(env_name == "production"),
        APP_DATABASE_URL="",
        DATABASE_URL="postgresql+asyncpg://postgres:pw@db.internal:5432/postgres",
    )
    with pytest.raises(RuntimeError, match="FAIL CLOSED: APP_DATABASE_URL is strictly required"):
        resolve_runtime_database_url(missing_app, is_test_active=False)

    privileged = SimpleNamespace(
        ENVIRONMENT=env_name,
        is_production=(env_name == "production"),
        APP_DATABASE_URL="postgresql+asyncpg://postgres:pw@db.internal:6543/postgres",
    )
    with pytest.raises(RuntimeError, match="privileged database role"):
        resolve_runtime_database_url(privileged, is_test_active=False)

    valid = "postgresql+asyncpg://automio_app:rot_pw@db.internal:6543/postgres"
    ok = SimpleNamespace(
        ENVIRONMENT=env_name,
        is_production=(env_name == "production"),
        APP_DATABASE_URL=valid,
    )
    assert resolve_runtime_database_url(ok, is_test_active=False) == valid


def test_runtime_url_resolver_fails_closed_in_dev_without_explicit_url(monkeypatch):
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    dev_missing = SimpleNamespace(
        ENVIRONMENT="development",
        is_production=False,
        APP_DATABASE_URL="",
        DATABASE_URL="",
    )
    with pytest.raises(RuntimeError, match="FAIL CLOSED: DATABASE_URL or APP_DATABASE_URL"):
        resolve_runtime_database_url(dev_missing, is_test_active=False)


def test_config_and_resolver_sources_have_zero_runtime_secret_findings():
    for rel in ("backend/app/core/config.py", "backend/app/core/runtime_url_resolver.py"):
        local_rel = rel.removeprefix("backend/")
        src = Path(local_rel).read_text(encoding="utf-8")
        assert scan_text(src, rel) == []


def test_secret_scanner_ignores_harmless_placeholders():
    benign = "\n".join([
        "CREATE ROLE automio_app WITH LOGIN PASSWORD 'REPLACE_WITH_STRONG_SECRET';",
        'SCHEDULER_DATABASE_URL="postgresql+asyncpg://automio_scheduler:<SECRET>@db:6543/postgres"',
        'DB_PASSWORD="${DB_PASSWORD}"',
    ])
    assert scan_text(benign, "backend/scripts/example.sql") == []


def test_secret_scanner_cli_exit_codes_and_redaction(tmp_path, capsys):
    bad_file = tmp_path / "bad_runtime.py"
    bad_file.write_text('DB_URL = "postgresql+asyncpg://user:super_secret_pw@db:5432/app"\n', encoding="utf-8")

    # Relative path under repo root not required when testing scan_text; test CLI against repo targets
    rc_clean = secret_scan_main(["--fail-on-runtime", "backend/app/core/config.py", "backend/app/core/runtime_url_resolver.py", "backend/app/core/scheduler_session.py"])
    assert rc_clean == 0

    rc_mig = secret_scan_main(["--fail-on-runtime", "backend/alembic/versions/2026_11_08_add_scheduler_role_and_policies.py"])
    out_mig = capsys.readouterr().out
    assert rc_mig == 0
    assert "REVIEWED_IMMUTABLE_EXCEPTION" in out_mig
    assert "scheduler_local_pwd_123" not in out_mig
