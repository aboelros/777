"""Unit tests proving test database URL resolution fails closed and isolates module imports."""

from __future__ import annotations

import importlib
import os
import sys

import pytest

from tests.db_test_config import get_test_connect_args, get_test_database_url


def test_missing_test_database_url_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="TEST_DATABASE_URL is not set"):
        get_test_database_url()


def test_empty_test_database_url_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DATABASE_URL", "   ")
    with pytest.raises(RuntimeError, match="TEST_DATABASE_URL is not set"):
        get_test_database_url()


def test_does_not_substitute_app_or_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv(
        "APP_DATABASE_URL",
        "postgresql+asyncpg://automio_app.cigkoowywstooxwonvdk:pw@aws-0-eu-central-1.pooler.supabase.com:6543/postgres",
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://automio_app:pw@127.0.0.1:5433/automio_dev")
    with pytest.raises(RuntimeError, match="TEST_DATABASE_URL is not set"):
        get_test_database_url()


def test_production_project_ref_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "TEST_DATABASE_URL",
        "postgresql+asyncpg://automio_app.ccejhzadokkjssjiwmxt:pw@aws-0-eu-central-1.pooler.supabase.com:6543/postgres",
    )
    with pytest.raises(RuntimeError, match="ccejhzadokkjssjiwmxt"):
        get_test_database_url()


def test_postgres_role_rejected_in_pilot_and_default_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_val in ("pilot", "local", ""):
        if env_val:
            monkeypatch.setenv("ENVIRONMENT", env_val)
        else:
            monkeypatch.delenv("ENVIRONMENT", raising=False)
        monkeypatch.setenv(
            "TEST_DATABASE_URL",
            "postgresql+asyncpg://postgres:pw@127.0.0.1:5433/automio_test",
        )
        with pytest.raises(RuntimeError, match="postgres"):
            get_test_database_url()


def test_explicit_local_non_postgres_url_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    local_url = "postgresql+asyncpg://automio_app:pw@127.0.0.1:5433/automio_test"
    monkeypatch.setenv("TEST_DATABASE_URL", local_url)
    assert get_test_database_url(async_driver=True) == local_url
    assert get_test_database_url(async_driver=False) == "postgresql://automio_app:pw@127.0.0.1:5433/automio_test"


def test_valid_pilot_url_and_pooler_connect_args(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "pilot")
    monkeypatch.setenv(
        "TEST_DATABASE_URL",
        "postgresql+asyncpg://automio_app.cigkoowywstooxwonvdk:pw@aws-0-eu-central-1.pooler.supabase.com:6543/postgres",
    )
    async_url = get_test_database_url(async_driver=True)
    sync_url = get_test_database_url(async_driver=False)
    assert async_url.startswith("postgresql+asyncpg://")
    assert sync_url.startswith("postgresql://")
    assert get_test_connect_args(async_url) == {"statement_cache_size": 0}
    assert get_test_connect_args(async_url, sqlalchemy_async=True) == {
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
    }


def test_importing_bot_activity_model_tests_does_not_poison_env(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = "postgresql+asyncpg://automio_app.cigkoowywstooxwonvdk:pw@aws-0-eu-central-1.pooler.supabase.com:6543/postgres"
    monkeypatch.setenv("TEST_DATABASE_URL", sentinel)
    monkeypatch.setenv("APPROVED_TEST_DATABASE_URL", sentinel)
    sys.modules.pop("tests.test_bot_activity_model", None)
    importlib.import_module("tests.test_bot_activity_model")
    assert os.environ.get("TEST_DATABASE_URL") == sentinel
    assert os.environ.get("APPROVED_TEST_DATABASE_URL") == sentinel
