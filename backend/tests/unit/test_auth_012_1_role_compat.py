"""
Regression tests for AUTH-012.1:
1. Qualified and unqualified privileged role rejection in runtime_url_resolver.py.
2. Valid automio_app and automio_app.<project_ref> acceptance.
3. Rejection of empty, malformed, and ambiguous usernames without leaking secrets.
"""

from types import SimpleNamespace
import pytest

from app.core.runtime_url_resolver import resolve_runtime_database_url


@pytest.mark.parametrize("env_name", ["production", "staging", "pilot"])
@pytest.mark.parametrize(
    "priv_user",
    [
        "postgres",
        "postgres.ccejhzadokkjssjiwmxt",
        "POSTGRES.cigkoowywstooxwonvdk",
        "supabase_admin",
        "supabase_admin.ccejhzadokkjssjiwmxt",
        "root",
        "root.ccejhzadokkjssjiwmxt",
        "admin",
        "admin.ccejhzadokkjssjiwmxt",
    ],
)
def test_protected_envs_reject_privileged_base_and_qualified_roles(env_name, priv_user):
    secret = "super_secret_pw_999"
    url = f"postgresql+asyncpg://{priv_user}:{secret}@aws-0-eu-central-1.pooler.supabase.com:6543/postgres"
    settings_obj = SimpleNamespace(
        ENVIRONMENT=env_name,
        is_production=(env_name == "production"),
        APP_DATABASE_URL=url,
    )
    with pytest.raises(RuntimeError, match="privileged database role") as exc_info:
        resolve_runtime_database_url(settings_obj, is_test_active=False)
    assert secret not in str(exc_info.value)


@pytest.mark.parametrize("env_name", ["production", "staging", "pilot"])
@pytest.mark.parametrize(
    "valid_user",
    [
        "automio_app",
        "automio_app.ccejhzadokkjssjiwmxt",
        "automio_app.cigkoowywstooxwonvdk",
    ],
)
def test_protected_envs_accept_automio_app_with_or_without_project_ref(env_name, valid_user):
    url = f"postgresql+asyncpg://{valid_user}:app_secret@aws-0-eu-central-1.pooler.supabase.com:6543/postgres"
    settings_obj = SimpleNamespace(
        ENVIRONMENT=env_name,
        is_production=(env_name == "production"),
        APP_DATABASE_URL=url,
    )
    assert resolve_runtime_database_url(settings_obj, is_test_active=False) == url


@pytest.mark.parametrize(
    "bad_user_segment",
    [
        "",
        ".ccejhzadokkjssjiwmxt",
        "automio_app.",
        "automio_app..ccejhzadokkjssjiwmxt",
        "automio_app.a.b",
        "automio app",
    ],
)
def test_malformed_or_ambiguous_usernames_fail_closed_without_leaking_secret(bad_user_segment):
    secret = "secret_leak_check_123"
    url = f"postgresql+asyncpg://{bad_user_segment}:{secret}@aws-0-eu-central-1.pooler.supabase.com:6543/postgres"
    settings_obj = SimpleNamespace(
        ENVIRONMENT="production",
        is_production=True,
        APP_DATABASE_URL=url,
    )
    with pytest.raises(RuntimeError, match="FAIL CLOSED") as exc_info:
        resolve_runtime_database_url(settings_obj, is_test_active=False)
    assert secret not in str(exc_info.value)
