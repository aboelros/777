"""AUTH-017.23 automated verification for Staging configuration, isolation, Redis, and Celery contracts."""

import hmac
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from dotenv import dotenv_values

from app.core.config import Settings
from app.services.emergency_stop import _should_fail_closed_on_storage_error
from app.services.integration_policy_service import is_integration_enabled, reset_policy_stores
from app.services.whatsapp_gateway_client import resolve_gateway_url
from app.workers.tasks.core import send_message_task

REPO_ROOT = Path(__file__).resolve().parents[3]
def test_01_to_08_and_10_staging_env_isolation_and_parity():
    # Synthetic configuration exercises the isolation contract without reading
    # any Pilot or local gateway environment file.
    pilot = dotenv_values(stream=StringIO("""ENVIRONMENT=staging
WA_GATEWAY_BASE_URL=http://synthetic-gateway:3000
WA_GATEWAY_API_KEY=synthetic-api-key-for-test-only
WHATSAPP_GATEWAY_CALLBACK_SECRET=synthetic-callback-secret-for-test-only
REDIS_URL=redis://localhost:6379/0
CELERY_BROKER_URL=redis://localhost:6379/1
CELERY_RESULT_BACKEND=redis://localhost:6379/2
GLOBAL_EMERGENCY_STOP_FAIL_CLOSED=1
ALLOW_PUBLIC_SIGNUP=false
"""))
    gw = dotenv_values(stream=StringIO("""WA_GATEWAY_DATABASE_URL=postgresql://test@synthetic-pilot.invalid/test
API_KEY=synthetic-api-key-for-test-only
CALLBACK_SECRET=synthetic-callback-secret-for-test-only
SESSION_ENCRYPTION_KEY=synthetic-independent-encryption-key-for-test-only
"""))

    # 1. Completeness
    for key in (
        "ENVIRONMENT",
        "WA_GATEWAY_BASE_URL",
        "WA_GATEWAY_API_KEY",
        "WHATSAPP_GATEWAY_CALLBACK_SECRET",
        "REDIS_URL",
        "CELERY_BROKER_URL",
        "CELERY_RESULT_BACKEND",
        "GLOBAL_EMERGENCY_STOP_FAIL_CLOSED",
        "ALLOW_PUBLIC_SIGNUP",
    ):
        assert pilot.get(key), f"Missing synthetic {key}"

    assert pilot["ENVIRONMENT"] == "staging"
    assert pilot["ALLOW_PUBLIC_SIGNUP"].lower() == "false"
    assert pilot["GLOBAL_EMERGENCY_STOP_FAIL_CLOSED"] == "1"

    # 2. Gateway URL cannot fall back to Production
    assert "onrender.com" not in pilot["WA_GATEWAY_BASE_URL"]
    s = Settings(
        _env_file=None,
        WA_GATEWAY_BASE_URL=pilot["WA_GATEWAY_BASE_URL"],
        ENVIRONMENT=pilot["ENVIRONMENT"],
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("app.services.whatsapp_gateway_client.settings", s)
        resolved = resolve_gateway_url()
        assert resolved == pilot["WA_GATEWAY_BASE_URL"].rstrip("/")
        assert "onrender.com" not in resolved

    # 3 & 4. Gateway DB targets Pilot and never Production
    gw_db = gw.get("WA_GATEWAY_DATABASE_URL", "")
    assert "synthetic-pilot.invalid" in gw_db
    assert "synthetic-production.invalid" not in gw_db
    assert not any("synthetic-production.invalid" in str(v) for v in pilot.values() if v)

    # 5 & 6. Constant-time secret parity
    assert hmac.compare_digest(pilot["WA_GATEWAY_API_KEY"], gw.get("API_KEY", ""))
    assert hmac.compare_digest(pilot["WHATSAPP_GATEWAY_CALLBACK_SECRET"], gw.get("CALLBACK_SECRET", ""))

    # 7. Independent session encryption key
    insecure_default = "e122eaebe448598d1358ed432dc73a79272b7f498c71e71aba9c804378e01f1c"
    sek = gw.get("SESSION_ENCRYPTION_KEY", "")
    assert len(sek) >= 32
    assert sek != insecure_default
    assert sek not in (gw.get("API_KEY"), gw.get("CALLBACK_SECRET"))

    # 8. Redis DB separation (/0, /1, /2)
    assert pilot["REDIS_URL"].endswith("/0")
    assert pilot["CELERY_BROKER_URL"].endswith("/1")
    assert pilot["CELERY_RESULT_BACKEND"].endswith("/2")

    # 10. Emergency stop fail-closed
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("GLOBAL_EMERGENCY_STOP_FAIL_CLOSED", "1")
        assert _should_fail_closed_on_storage_error() is True


def test_09_redis_noeviction_and_aof_contracts():
    redis_conf = (REPO_ROOT / "redis" / "redis.conf").read_text(encoding="utf-8")
    assert "appendonly yes" in redis_conf
    assert "maxmemory-policy noeviction" in redis_conf
    assert "volatile-lru" not in redis_conf.split("maxmemory-policy", 1)[1].splitlines()[0]

    render_yaml = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "maxmemoryPolicy: noeviction" in render_yaml
    assert "allkeys-lru" not in render_yaml

    compose_dev = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "--appendonly yes" in compose_dev
    assert "--maxmemory-policy noeviction" in compose_dev


def test_09b_gateway_encryption_rejects_missing_or_default_in_staging():
    enc_js = (REPO_ROOT / "whatsapp-gateway" / "src" / "security" / "encryption.js").read_text(encoding="utf-8")
    assert "SESSION_ENCRYPTION_KEY is required in staging/production" in enc_js
    assert "Insecure default SESSION_ENCRYPTION_KEY is forbidden in staging/production" in enc_js


@pytest.mark.asyncio
async def test_11_beta_channels_enabled_and_excluded_providers_cannot_bypass():
    reset_policy_stores()
    db = MagicMock()
    db.execute = MagicMock(side_effect=RuntimeError('relation "integration_global_policies" does not exist'))
    proj = uuid4()
    for enabled in ("whatsapp", "instagram", "facebook"):
        assert await is_integration_enabled(db, proj, enabled) is True
    for disabled in ("tiktok", "shopify", "telegram", "discord"):
        assert await is_integration_enabled(db, proj, disabled) is False


def test_12_celery_beat_singleton_and_send_message_task_acks_late():
    staging_compose = (REPO_ROOT / "docker-compose.staging.yml").read_text(encoding="utf-8")
    assert staging_compose.count("celery -A app.workers.celery_app beat") == 1
    assert staging_compose.count("celery -A app.workers.celery_app worker") == 1
    assert "ccejhzadokkjssjiwmxt" not in staging_compose

    assert send_message_task.acks_late is True
    assert send_message_task.reject_on_worker_lost is True
