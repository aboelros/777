"""PROD-RELEASE-025R regression tests for SmartTracker startup gating and Emergency Stop ordering."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.services.smart_tracker import SmartTrackerService


def test_smart_tracker_flag_defaults_to_false():
    s = Settings(_env_file=None)
    assert s.ENABLE_IN_PROCESS_SMART_TRACKER is False


@pytest.mark.asyncio
async def test_lifespan_does_not_launch_smart_tracker_when_unset_or_false(monkeypatch):
    from app.main import app, lifespan

    monkeypatch.delenv("ENABLE_IN_PROCESS_SMART_TRACKER", raising=False)
    with patch("app.services.background_tasks.start_background_tasks", AsyncMock()) as m_bg, \
         patch("app.services.cache_service.cache.connect", AsyncMock()) as m_cache, \
         patch("app.main.close_db", AsyncMock()) as m_close, \
         patch("app.main.settings.GEMINI_API_KEY", None), \
         patch("app.main.settings.ENABLE_IN_PROCESS_SMART_TRACKER", False):
        async with lifespan(app):
            pass
        m_bg.assert_not_awaited()
        m_cache.assert_awaited_once()
        m_close.assert_awaited_once()

    monkeypatch.setenv("ENABLE_IN_PROCESS_SMART_TRACKER", "false")
    with patch("app.services.background_tasks.start_background_tasks", AsyncMock()) as m_bg, \
         patch("app.services.cache_service.cache.connect", AsyncMock()), \
         patch("app.main.close_db", AsyncMock()), \
         patch("app.main.settings.GEMINI_API_KEY", None):
        async with lifespan(app):
            pass
        m_bg.assert_not_awaited()


@pytest.mark.asyncio
async def test_lifespan_launches_smart_tracker_when_explicitly_enabled(monkeypatch):
    from app.main import app, lifespan

    monkeypatch.setenv("ENABLE_IN_PROCESS_SMART_TRACKER", "true")
    with patch("app.services.background_tasks.start_background_tasks", AsyncMock()) as m_bg, \
         patch("app.services.cache_service.cache.connect", AsyncMock()), \
         patch("app.main.close_db", AsyncMock()), \
         patch("app.main.settings.GEMINI_API_KEY", None):
        async with lifespan(app):
            pass
        m_bg.assert_awaited_once()


@pytest.mark.asyncio
async def test_smart_tracker_halts_before_db_insert_or_commit_when_emergency_stop_active():
    db = MagicMock()
    db.execute = AsyncMock()
    tracker = SmartTrackerService(db)

    with patch("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=True)), \
         patch.object(tracker, "_get_active_projects", AsyncMock()) as m_proj:
        await tracker.run_checks()
        m_proj.assert_not_awaited()

    proj = SimpleNamespace(id=uuid4(), name="P1", settings={})
    with patch("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=True)), \
         patch("app.services.smart_tracker.tenant_database_session") as m_tdb:
        await tracker._process_rule(proj, {"trigger_status": "shipped", "delay_hours": 1})
        m_tdb.assert_not_called()


@pytest.mark.asyncio
async def test_smart_tracker_fails_closed_on_redis_error_no_message_commit(monkeypatch):
    monkeypatch.setenv("GLOBAL_EMERGENCY_STOP_FAIL_CLOSED", "1")
    monkeypatch.delenv("GLOBAL_EMERGENCY_STOP", raising=False)
    monkeypatch.setattr("app.services.emergency_stop.settings.REDIS_URL", "redis://unreachable:6379/0")

    db = MagicMock()
    tracker = SmartTrackerService(db)
    proj = SimpleNamespace(id=uuid4(), name="P1", settings={})

    with patch("redis.asyncio.from_url", side_effect=ConnectionError("redis down")), \
         patch("app.services.smart_tracker.tenant_database_session") as m_tdb:
        await tracker._process_rule(proj, {"trigger_status": "shipped", "delay_hours": 1})
        m_tdb.assert_not_called()
