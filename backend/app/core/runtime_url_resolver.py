"""Runtime database URL resolver and credential precedence validator."""
import os
from urllib.parse import urlsplit
from sqlalchemy.engine import make_url
from .db_identity import normalize_db_identity

_PRIVILEGED_BASE_ROLES = frozenset({"postgres", "supabase_admin", "root", "admin"})


def _normalize_base_username(raw_username: str) -> str:
    """Validate and extract the base role name before any Supabase project qualifier."""
    if not raw_username or raw_username != raw_username.strip() or any(ch.isspace() for ch in raw_username):
        raise RuntimeError(
            "FAIL CLOSED: Database URL contains a malformed or ambiguous username."
        )
    if raw_username.startswith(".") or raw_username.endswith(".") or ".." in raw_username or raw_username.count(".") > 1:
        raise RuntimeError(
            "FAIL CLOSED: Database URL contains a malformed or ambiguous username."
        )
    base_role, _, qualifier = raw_username.partition(".")
    if not base_role or ("." in raw_username and not qualifier):
        raise RuntimeError(
            "FAIL CLOSED: Database URL contains a malformed or ambiguous username."
        )
    return base_role.lower()


def _validate_database_url(target_url: str, require_non_privileged: bool) -> None:
    """Validate database URL structure and enforce non-privileged role in protected environments."""
    try:
        parsed_url = make_url(target_url)
        parsed = urlsplit(target_url)
    except Exception as exc:
        raise RuntimeError(
            "FAIL CLOSED: Invalid database URL format; cannot parse runtime database URL."
        ) from exc

    if (parsed_url.drivername or parsed.scheme) != "postgresql+asyncpg":
        raise RuntimeError(
            "FAIL CLOSED: Unsupported database URL scheme; 'postgresql+asyncpg' is required."
        )
    if not parsed_url.host or not parsed.hostname:
        raise RuntimeError(
            "FAIL CLOSED: Database URL must include a valid hostname."
        )
    if not parsed_url.username:
        raise RuntimeError(
            "FAIL CLOSED: Database URL must include a username."
        )

    base_role = _normalize_base_username(parsed_url.username)
    if require_non_privileged and base_role in _PRIVILEGED_BASE_ROLES:
        raise RuntimeError(
            f"FAIL CLOSED: Application runtime cannot connect using privileged database role '{base_role}'. "
            "Dedicated non-superuser role (automio_app) is required."
        )


_PROTECTED_ENVS = frozenset({"production", "prod", "staging", "pilot"})


def resolve_runtime_database_url(
    settings_obj,
    is_test_active: bool = False,
    test_reason: str = ""
) -> str:
    """
    Enforces APP_DATABASE_URL precedence for application runtime.
    Rejects privileged roles (postgres/superuser) in pilot, staging, and production.
    Fails closed when configuration is missing or malformed.
    """
    if is_test_active:
        from .database_guard import validate_test_database_isolation
        return validate_test_database_isolation(settings_obj, is_test_active, test_reason)

    env_name = (getattr(settings_obj, "ENVIRONMENT", "") or "").strip().lower()
    is_protected = getattr(settings_obj, "is_production", False) or env_name in _PROTECTED_ENVS

    app_url = getattr(settings_obj, "APP_DATABASE_URL", None)
    if app_url is None and not hasattr(settings_obj, "APP_DATABASE_URL"):
        app_url = os.getenv("APP_DATABASE_URL")

    if is_protected:
        if not app_url or not str(app_url).strip():
            raise RuntimeError(
                "FAIL CLOSED: APP_DATABASE_URL is strictly required for application runtime in pilot, staging, and production."
            )
        target_url = str(app_url).strip()
    else:
        # Development / local explicit configuration: APP_DATABASE_URL -> DATABASE_URL (no hardcoded credentials)
        dev_cand = getattr(settings_obj, "DATABASE_URL", None)
        if dev_cand is None and not hasattr(settings_obj, "DATABASE_URL"):
            dev_cand = os.getenv("DATABASE_URL")
        dev_url = str(app_url).strip() if app_url and str(app_url).strip() else dev_cand
        if not dev_url or not str(dev_url).strip():
            raise RuntimeError(
                "FAIL CLOSED: DATABASE_URL or APP_DATABASE_URL must be explicitly configured."
            )
        target_url = str(dev_url).strip()

    if target_url.startswith("postgres://"):
        target_url = target_url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif target_url.startswith("postgresql://") and "postgresql+asyncpg://" not in target_url:
        target_url = target_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    _validate_database_url(target_url, require_non_privileged=is_protected)

    return target_url
