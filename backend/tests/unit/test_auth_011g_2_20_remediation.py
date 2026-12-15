"""
Regression tests for AUTH-011G.2.20:
1. Scheduler runtime fail-closed behavior across pilot, staging, production, development, and test.
2. No hardcoded credentials or APP_DATABASE_URL fallback in scheduler_session.
3. Hardened secret scanner detection, redaction, and classification.
"""

from pathlib import Path
import pytest

from app.core import scheduler_session
from app.core.config import settings
from scripts.secret_scan import scan_text


@pytest.mark.parametrize("env_name", ["pilot", "staging", "production", "development", ""])
def test_scheduler_fails_closed_without_url_in_all_non_test_envs(monkeypatch, env_name):
    monkeypatch.delenv("SCHEDULER_DATABASE_URL", raising=False)
    monkeypatch.delenv("TEST_SCHEDULER_DATABASE_URL", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("ENVIRONMENT", env_name)
    monkeypatch.setenv("APP_DATABASE_URL", "postgresql+asyncpg://automio_app:app_secret@db.example:6543/postgres")
    monkeypatch.setattr(settings, "ENVIRONMENT", env_name)

    with pytest.raises(RuntimeError, match="FAIL CLOSED: SCHEDULER_DATABASE_URL"):
        scheduler_session.resolve_scheduler_database_url()


@pytest.mark.parametrize("env_name", ["pilot", "staging", "production"])
def test_protected_envs_reject_test_scheduler_url_fallback(monkeypatch, env_name):
    monkeypatch.delenv("SCHEDULER_DATABASE_URL", raising=False)
    monkeypatch.setenv("TEST_SCHEDULER_DATABASE_URL", "postgresql+asyncpg://sched:testpass@127.0.0.1:5433/automio_test")
    monkeypatch.setenv("ENVIRONMENT", env_name)
    monkeypatch.setattr(settings, "ENVIRONMENT", env_name)

    with pytest.raises(RuntimeError, match="FAIL CLOSED: SCHEDULER_DATABASE_URL"):
        scheduler_session.resolve_scheduler_database_url()


@pytest.mark.parametrize("env_name", ["pilot", "staging", "production", "development"])
def test_explicit_scheduler_url_works(monkeypatch, env_name):
    expected = "postgresql+asyncpg://automio_scheduler:rot_secret@db.internal:6543/postgres"
    monkeypatch.setenv("SCHEDULER_DATABASE_URL", expected)
    monkeypatch.setenv("ENVIRONMENT", env_name)
    monkeypatch.setattr(settings, "ENVIRONMENT", env_name)

    assert scheduler_session.resolve_scheduler_database_url() == expected


def test_test_env_accepts_dedicated_test_scheduler_url(monkeypatch):
    expected = "postgresql+asyncpg://automio_scheduler:test_only@127.0.0.1:5433/automio_test"
    monkeypatch.delenv("SCHEDULER_DATABASE_URL", raising=False)
    monkeypatch.setenv("TEST_SCHEDULER_DATABASE_URL", expected)
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")

    assert scheduler_session.resolve_scheduler_database_url() == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "not-a-url",
        "sqlite+aiosqlite:///./local.db",
        "postgresql+asyncpg://127.0.0.1:5433/automio_test",
        "postgresql+asyncpg://automio_scheduler:secret@/automio_test",
    ],
)
def test_malformed_scheduler_url_fails_closed_without_leaking_secret(monkeypatch, bad_url):
    monkeypatch.setenv("SCHEDULER_DATABASE_URL", bad_url)
    monkeypatch.setenv("ENVIRONMENT", "pilot")
    monkeypatch.setattr(settings, "ENVIRONMENT", "pilot")

    with pytest.raises(RuntimeError, match="FAIL CLOSED: SCHEDULER_DATABASE_URL") as exc_info:
        scheduler_session.resolve_scheduler_database_url()
    assert "secret" not in str(exc_info.value)


def test_scheduler_session_source_has_no_hardcoded_credentials():
    src = Path("app/core/scheduler_session.py").read_text(encoding="utf-8")
    assert "scheduler_local_pwd_123" not in src
    assert 'os.getenv("APP_DATABASE_URL")' not in src
    assert "settings.APP_DATABASE_URL" not in src
    assert scan_text(src, "backend/app/core/scheduler_session.py") == []


def test_secret_scanner_detects_and_redacts_all_target_patterns():
    samples = [
        ("check_deploy.py", "Authorization: Bearer vcp_123456789012345678901234", "vercel_api_token", "runtime_credential", "vcp_123456789012345678901234"),
        ("backend/app/init.sql", "CREATE ROLE svc_user WITH LOGIN PASSWORD 'top_secret_sql_pw';", "sql_role_password", "runtime_credential", "top_secret_sql_pw"),
        ("backend/app/alter.sql", "ALTER ROLE svc_user WITH PASSWORD 'rotated_secret_pw';", "sql_role_password", "runtime_credential", "rotated_secret_pw"),
        ("backend/app/cfg.py", 'URL = "postgresql+asyncpg://user:dsn_secret_pw@db.internal:6543/postgres"', "dsn_embedded_credential", "runtime_credential", "dsn_secret_pw"),
        ("backend/deploy/cfg.yml", "admin_password: yaml_secret_value", "hardcoded_service_password", "runtime_credential", "yaml_secret_value"),
        ("backend/deploy/cfg.json", '{"redis_password": "json_secret_value"}', "hardcoded_service_password", "runtime_credential", "json_secret_value"),
        ("backend/scripts/run.sh", 'DB_PASSWORD="shell_secret_value"', "hardcoded_service_password", "runtime_credential", "shell_secret_value"),
        ("backend/tests/test_sample.py", 'URL = "postgresql+asyncpg://u:fixture_pw@localhost:5432/t"', "dsn_embedded_credential", "test_fixture", "fixture_pw"),
        ("backend/alembic/versions/2026_11_08_add_scheduler_role_and_policies.py", "CREATE ROLE automio_scheduler WITH LOGIN PASSWORD 'scheduler_local_pwd_123'", "sql_role_password", "immutable_historical_migration", "scheduler_local_pwd_123"),
    ]
    for path, content, expected_rule, expected_class, secret_val in samples:
        findings = scan_text(content, path)
        assert findings, f"Expected finding for {path}"
        assert any(f.rule == expected_rule and f.classification == expected_class for f in findings)
        for f in findings:
            assert secret_val not in f.redacted_preview
            assert "<REDACTED>" in f.redacted_preview


def test_secret_scanner_scans_frontend_source_files(tmp_path):
    from scripts.secret_scan import scan_paths

    source = tmp_path / "frontend" / "src" / "config.tsx"
    source.parent.mkdir(parents=True)
    source.write_text('const token = "vcp_123456789012345678901234";\n', encoding="utf-8")
    findings = scan_paths([source], root=tmp_path)

    assert len(findings) == 1
    assert findings[0].rule == "vercel_api_token"
    assert "123456789012345678901234" not in findings[0].redacted_preview


def test_secret_scanner_distinguishes_rejected_placeholder_from_default():
    rejected = "const FORBIDDEN_SECRETS = new Set([\n  'password123',\n]);\n"
    assigned = "const apiKey = 'password123';\n"

    assert scan_text(rejected, "whatsapp-gateway/src/middleware/auth.js") == []
    findings = scan_text(assigned, "whatsapp-gateway/src/middleware/auth.js")
    assert len(findings) == 1
    assert findings[0].rule == "default_placeholder_credential"


def test_secret_scanner_treats_only_local_ci_database_url_as_fixture():
    local = scan_text('DATABASE_URL="postgresql://u:local_ci_pw@127.0.0.1:5432/test"', ".github/workflows/backend-ci.yml")
    remote = scan_text('DATABASE_URL="postgresql://u:remote_pw@remote.example.org:5432/app"', ".github/workflows/backend-ci.yml")

    assert len(local) == len(remote) == 1
    assert local[0].classification == "test_fixture"
    assert remote[0].classification == "runtime_credential"
