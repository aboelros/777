"""Deterministic unit tests for webhook tenant provenance and TenantSession context propagation."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks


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


class _FakeSession:
    def __init__(self) -> None:
        self.guc: str | None = None
        self.events: list[str] = []

    async def execute(self, stmt, params=None, *args, **kwargs):
        raw_text = getattr(stmt, "text", None)
        if raw_text and "set_config('app.current_project_id'" in raw_text:
            self.guc = str((params or {}).get("pid"))
            self.events.append(f"set_config:{self.guc}")
            res = MagicMock()
            res.scalars.return_value.all.return_value = []
            res.scalar_one_or_none.return_value = None
            return res
        if self.guc is None:
            raise PermissionError("missing app.current_project_id")
        self.events.append(f"exec:{self.guc}")
        res = MagicMock()
        res.scalars.return_value.all.return_value = []
        res.scalar_one_or_none.return_value = None
        return res

    def add(self, obj) -> None:
        self.events.append("add")

    async def flush(self) -> None:
        self.events.append("flush")

    async def refresh(self, obj) -> None:
        self.events.append("refresh")

    async def commit(self) -> None:
        self.events.append("commit")
        self.guc = None

    async def rollback(self) -> None:
        self.events.append("rollback")
        self.guc = None


@pytest.mark.asyncio
async def test_webhook_gateway_dispatch_wraps_processor_in_tenant_session(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.tenant_session import TenantSession
    from app.services.webhook_domain import EventType, WebhookEvent
    from app.services.webhook_gateway import WebhookGateway

    raw_db = _FakeSession()
    gateway = WebhookGateway(raw_db, BackgroundTasks())
    captured = {}

    async def fake_process(self, context, data):
        captured["db_type"] = type(self.db)
        captured["project_id"] = self.db.project_id
        return {"status": "processed"}

    monkeypatch.setattr("app.services.webhook_processor.WebhookProcessor.process_message", fake_process)
    pid = uuid4()
    ev = WebhookEvent(
        platform="telegram", channel="telegram", event_type=EventType.MESSAGE_CREATED,
        event_id="e1", timestamp=datetime.now(timezone.utc), project_id=pid,
        sender_id="u1", sender_name="U1", payload={"text": "hi"}, raw_data={},
    )
    await gateway._dispatch(ev)
    assert captured["db_type"] is TenantSession
    assert captured["project_id"] == str(pid)


@pytest.mark.asyncio
async def test_webhook_status_event_uses_tenant_session() -> None:
    from app.services.webhook_domain import EventType, WebhookEvent
    from app.services.webhook_gateway import WebhookGateway

    raw_db = _FakeSession()
    gateway = WebhookGateway(raw_db, BackgroundTasks())
    pid = uuid4()
    ev = WebhookEvent(
        platform="meta", channel="whatsapp", event_type=EventType.MESSAGE_DELIVERED,
        event_id="s1", timestamp=datetime.now(timezone.utc), project_id=pid,
        sender_id="u1", sender_name="U1", payload={"provider_message_id": "wamid.1", "status": "delivered"}, raw_data={},
    )
    await gateway._handle_status_event(ev)
    assert f"set_config:{pid}" in raw_db.events
    assert f"exec:{pid}" in raw_db.events


@pytest.mark.asyncio
async def test_webhook_processor_rebinds_context_after_customer_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.context import ServiceContext
    from app.services.webhook_domain import NormalizedMessage
    from app.services.webhook_processor import WebhookProcessor

    raw_db = _FakeSession()
    proc = WebhookProcessor(raw_db, BackgroundTasks())
    pid = uuid4()

    monkeypatch.setattr("app.services.webhook_processor._is_duplicate", AsyncMock(return_value=False))
    monkeypatch.setattr("app.services.ai_outbox_service.record_ai_outbox_intent", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr("app.services.dispatch_bridge.bridge_create_intent", AsyncMock())
    monkeypatch.setattr(proc, "_trigger_ai_processing", lambda *a, **kw: None)

    ctx = ServiceContext(service_name="webhook_gateway", project_id=pid, operation="process_event")
    msg = NormalizedMessage(external_id=f"m_{uuid4().hex}", content="hello", sender_id="s1", sender_name="S1", platform="telegram", provider="telegram")
    res = await proc.process_message(ctx, msg)

    assert res["status"] == "processed"
    assert raw_db.events.count(f"set_config:{pid}") >= 2
    assert raw_db.events.count("commit") == 2


@pytest.mark.asyncio
async def test_webhook_processor_fails_closed_without_project_id() -> None:
    from app.core.context import ServiceContext
    from app.services.webhook_domain import NormalizedMessage
    from app.services.webhook_processor import WebhookProcessor

    proc = WebhookProcessor(_FakeSession(), BackgroundTasks())
    ctx = ServiceContext(service_name="webhook_gateway", project_id=None, operation="process_event")
    msg = NormalizedMessage(external_id="m1", content="hello", sender_id="s1", sender_name="S1", platform="telegram", provider="telegram")
    with pytest.raises(ValueError, match="resolved context.project_id"):
        await proc.process_message(ctx, msg)


@pytest.mark.asyncio
async def test_resolver_rejects_mismatched_explicit_project_id() -> None:
    from app.services.webhook_domain import EventType, WebhookEvent
    from app.services.webhook_resolver import WebhookProjectResolver

    trusted_pid, untrusted_pid = uuid4(), uuid4()
    fake_res = MagicMock()
    fake_res.scalar_one_or_none.return_value = trusted_pid
    db = MagicMock()
    db.execute = AsyncMock(return_value=fake_res)

    resolver = WebhookProjectResolver(db)
    ev = WebhookEvent(
        platform="telegram", channel="telegram", event_type=EventType.MESSAGE_CREATED,
        event_id="t1", timestamp=datetime.now(timezone.utc), sender_id="u1",
        sender_name="U1", payload={"telegram_secret_hash": "b" * 64}, raw_data={},
    )
    assert await resolver.resolve_project(ev, explicit_project_id=untrusted_pid) is None
    assert await resolver.resolve_project(ev, explicit_project_id=trusted_pid) == str(trusted_pid)
