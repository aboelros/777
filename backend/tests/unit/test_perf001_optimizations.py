"""
Regression and correctness tests for PERF-001 / PERF-002 backend optimizations:
- SQL-aggregated message stats (empty datasets, non-empty counts, date boundaries)
- Batch orphan customer prefetching (single query, tenant project_id scoping)
- Consolidated request context & security middleware (headers, request ID, 500 CORS)
- Non-blocking asyncio.to_thread model listing in lifespan
"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.messages import _prefetch_orphan_customers, get_message_stats
from app.core.context import TenantContext
from app.domains.projects.models import ProjectRole
from app.main import app


def _make_context(project_id):
    return TenantContext(
        user_id=uuid4(),
        project_id=project_id,
        role=ProjectRole.OWNER,
    )


@pytest.mark.asyncio
async def test_get_message_stats_empty_dataset():
    project_id = uuid4()
    ctx = _make_context(project_id)

    agg_row = SimpleNamespace(
        total_messages=0,
        inbound_count=0,
        outbound_count=0,
        ai_generated_count=0,
        unread_count=0,
        total_ai_cost=0,
    )
    agg_result = MagicMock()
    agg_result.one.return_value = agg_row

    provider_result = MagicMock()
    provider_result.all.return_value = []

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[agg_result, provider_result])

    res = await get_message_stats(project_id=project_id, days=7, context=ctx, db=db)

    assert res["period_days"] == 7
    assert res["total_messages"] == 0
    assert res["inbound_messages"] == 0
    assert res["outbound_messages"] == 0
    assert res["ai_generated_messages"] == 0
    assert res["unread_messages"] == 0
    assert res["messages_by_provider"] == {}
    assert res["total_ai_cost"] == 0.0
    assert res["automation_rate"] == 0.0
    assert db.execute.await_count == 2

    start_dt = datetime.fromisoformat(res["start_date"])
    end_dt = datetime.fromisoformat(res["end_date"])
    assert timedelta(days=6, hours=23) < (end_dt - start_dt) <= timedelta(days=7, seconds=5)


@pytest.mark.asyncio
async def test_get_message_stats_aggregated_values_and_providers():
    project_id = uuid4()
    ctx = _make_context(project_id)

    agg_row = SimpleNamespace(
        total_messages=10,
        inbound_count=6,
        outbound_count=4,
        ai_generated_count=3,
        unread_count=2,
        total_ai_cost=1.25,
    )
    agg_result = MagicMock()
    agg_result.one.return_value = agg_row

    provider_result = MagicMock()
    provider_result.all.return_value = [("whatsapp", 7), ("instagram", 3)]

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[agg_result, provider_result])

    res = await get_message_stats(project_id=project_id, days=30, context=ctx, db=db)

    assert res["total_messages"] == 10
    assert res["inbound_messages"] == 6
    assert res["outbound_messages"] == 4
    assert res["ai_generated_messages"] == 3
    assert res["unread_messages"] == 2
    assert res["messages_by_provider"] == {"whatsapp": 7, "instagram": 3}
    assert res["total_ai_cost"] == pytest.approx(1.25)
    assert res["automation_rate"] == pytest.approx(75.0)


@pytest.mark.asyncio
async def test_prefetch_orphan_customers_batches_single_query_and_scopes_project():
    project_id = uuid4()
    msg_linked = SimpleNamespace(customer=SimpleNamespace(id=uuid4()), direction="inbound", sender={"id": "linked"}, recipient={}, context={})
    msg_orphan_1 = SimpleNamespace(customer=None, direction="inbound", sender={"id": "wa_111"}, recipient={}, context={})
    msg_orphan_2 = SimpleNamespace(customer=None, direction="inbound", sender={"customer_id": "ig_222"}, recipient={}, context={})

    prof_1 = SimpleNamespace(customer_id="wa_111", phone="+20111", email=None)
    prof_2 = SimpleNamespace(customer_id="ig_222", phone=None, email="ig@example.com")

    scalars_mock = MagicMock()
    scalars_mock.all.return_value = [prof_1, prof_2]
    exec_result = MagicMock()
    exec_result.scalars.return_value = scalars_mock

    db = AsyncMock()
    db.execute = AsyncMock(return_value=exec_result)

    lookup = await _prefetch_orphan_customers(
        db=db,
        project_id=project_id,
        messages=[msg_linked, msg_orphan_1, msg_orphan_2],
        include_email=True,
    )

    assert db.execute.await_count == 1
    assert lookup["wa_111"] is prof_1
    assert lookup["+20111"] is prof_1
    assert lookup["ig_222"] is prof_2
    assert lookup["ig@example.com"] is prof_2

    stmt_str = str(db.execute.call_args.args[0])
    assert "customer_profiles.project_id" in stmt_str


@pytest.mark.asyncio
async def test_prefetch_orphan_customers_skips_db_when_no_orphans():
    db = AsyncMock()
    msg_linked = SimpleNamespace(customer=SimpleNamespace(id=uuid4()), sender={"id": "x"}, context={})

    lookup = await _prefetch_orphan_customers(db=db, project_id=uuid4(), messages=[msg_linked])

    assert lookup == {}
    db.execute.assert_not_awaited()


def test_consolidated_middleware_preserves_headers_and_request_id():
    client = TestClient(app)
    res = client.get("/health")
    assert res.status_code == 200
    assert res.headers.get("x-request-id")
    assert res.headers.get("x-process-time", "").endswith("s")
    assert res.headers.get("x-frame-options") == "DENY"
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert "max-age=31536000" in (res.headers.get("strict-transport-security") or "")
    assert res.headers.get("content-security-policy")


def test_consolidated_middleware_500_cors_handling():
    @app.get("/_test_perf002_boom")
    async def _boom():
        raise RuntimeError("boom")

    client = TestClient(app, raise_server_exceptions=False)
    res = client.get("/_test_perf002_boom", headers={"origin": "http://localhost:5173"})
    assert res.status_code == 500
    assert res.json() == {"detail": "Internal server error"}
    assert res.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert res.headers.get("access-control-allow-credentials") == "true"


@pytest.mark.asyncio
async def test_lifespan_uses_asyncio_to_thread_for_gemini_models():
    from app.main import lifespan

    fake_model = SimpleNamespace(name="models/gemini-2.5-flash", supported_generation_methods=["generateContent"])
    with patch("app.main.settings.GEMINI_API_KEY", "test-key"), \
         patch("google.generativeai.configure"), \
         patch("google.generativeai.list_models", return_value=[fake_model]), \
         patch("asyncio.to_thread", new_callable=AsyncMock, return_value=[fake_model]) as mock_to_thread:
        async with lifespan(FastAPI()):
            pass
        mock_to_thread.assert_awaited_once()
