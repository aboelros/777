"""Unit tests for AUTH-010G.0.3 event identity, unknown-ID removal, TikTok disablement, and concurrent idempotency."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks
from sqlalchemy.exc import IntegrityError


@pytest.fixture(autouse=True)
def _isolated_mock_test_env(monkeypatch: pytest.MonkeyPatch):
    if not os.environ.get("TEST_DATABASE_URL"):
        mock_url = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
        monkeypatch.setenv("TEST_DATABASE_URL", mock_url)
        monkeypatch.setenv("APPROVED_TEST_DATABASE_URL", mock_url)
    from app.core.config import get_settings
    get_settings.cache_clear()
    import app.db.models  # noqa: F401
    yield
    get_settings.cache_clear()


def test_unknown_event_id_fallbacks_removed() -> None:
    from app.services.webhook_adapters import MetaAdapter, TikTokAdapter, WAGatewayAdapter

    meta = MetaAdapter()
    assert meta.normalize({"object": "instagram", "entry": [{"id": "ig1", "changes": [{"field": "comments", "value": {"from": {"id": "u1"}, "text": "hi"}}]}]}) is None
    assert meta.normalize({"object": "instagram", "entry": [{"id": "ig1", "messaging": [{"sender": {"id": "u1"}, "recipient": {"id": "ig1"}, "timestamp": 1700000000000, "message": {"text": "hi"}}]}]}) is None
    assert meta.normalize({"object": "page", "entry": [{"id": "p1", "changes": [{"field": "feed", "value": {"item": "comment", "from": {"id": "u1"}, "message": "hi"}}]}]}) is None
    assert meta.normalize({"object": "page", "entry": [{"id": "p1", "messaging": [{"sender": {"id": "u1"}, "timestamp": 1700000000000, "message": {"text": "hi"}}]}]}) is None

    wa = WAGatewayAdapter()
    assert wa.normalize({"session_id": "s1", "text": "hi", "from": "123"}) is None

    tt = TikTokAdapter()
    assert tt.normalize({"event": "message.receive", "id": "tt1", "from_user_id": "u1", "content": {"text": "hi"}}) is None


@pytest.mark.asyncio
async def test_webhook_processor_rejects_empty_event_id() -> None:
    from app.core.context import ServiceContext
    from app.services.webhook_domain import NormalizedMessage
    from app.services.webhook_processor import WebhookProcessor

    proc = WebhookProcessor(MagicMock(), BackgroundTasks())
    ctx = ServiceContext(service_name="webhook_gateway", project_id=uuid4(), operation="process_event")
    msg = NormalizedMessage(external_id="   ", content="hi", sender_id="s1", sender_name="S1", platform="telegram", provider="telegram")
    assert await proc.process_message(ctx, msg) == {"status": "skipped", "reason": "missing_event_id"}


@pytest.mark.asyncio
async def test_concurrent_delivery_db_uniqueness_prevents_duplicate_ai_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.context import ServiceContext
    from app.services.webhook_domain import NormalizedMessage
    from app.services.webhook_processor import WebhookProcessor, _fallback_cache

    _fallback_cache.clear()
    pid = uuid4()
    eid = f"evt_{uuid4().hex}"
    dispatches: list[str] = []
    committed_keys: set[str] = set()
    lock = asyncio.Lock()

    class _RaceDB:
        def __init__(self) -> None:
            self.guc = None
            self.pending_msg = False

        async def execute(self, stmt, params=None, *args, **kwargs):
            raw_text = getattr(stmt, "text", None)
            if raw_text and "set_config('app.current_project_id'" in raw_text:
                self.guc = str((params or {}).get("pid"))
            res = MagicMock()
            res.scalar_one_or_none.return_value = None
            return res

        def add(self, obj) -> None:
            if obj.__class__.__name__ == "Message":
                self.pending_msg = True

        async def flush(self) -> None:
            if self.pending_msg:
                async with lock:
                    if eid in committed_keys:
                        raise IntegrityError("dup", {}, Exception("unique violation"))
                    committed_keys.add(eid)
                self.pending_msg = False

        async def commit(self) -> None:
            self.guc = None

        async def rollback(self) -> None:
            self.pending_msg = False
            self.guc = None

        async def refresh(self, obj) -> None:
            pass

    monkeypatch.setattr("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr("app.services.dispatch_bridge.bridge_create_intent", AsyncMock())
    monkeypatch.setattr("app.core.websockets.manager.broadcast_to_project", AsyncMock())

    async def _run_one():
        proc = WebhookProcessor(_RaceDB(), BackgroundTasks())
        monkeypatch.setattr(proc, "_get_or_create_customer", AsyncMock(return_value=SimpleNamespace(id=uuid4(), extra_data={})))
        monkeypatch.setattr(proc, "_trigger_ai_processing", lambda mid, p: dispatches.append(str(p)))
        ctx = ServiceContext(service_name="webhook_gateway", project_id=pid, operation="process_event")
        msg = NormalizedMessage(external_id=eid, content="hi", sender_id="s1", sender_name="S1", platform="telegram", provider="telegram")
        return await proc.process_message(ctx, msg)

    r1, r2 = await asyncio.gather(_run_one(), _run_one())
    statuses = sorted([r1["status"], r2["status"]])
    assert statuses == ["processed", "skipped"]
    assert len(dispatches) == 1
