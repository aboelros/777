"""Private, disposable PostgreSQL. Never consumes an application database URL."""
import asyncio
import os
import secrets
import shutil
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import NAMESPACE_DNS, uuid4, uuid5

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.services.beta_quota import BetaMeter, QuotaDenied
from app.services.message_dispatch_protocol import (
    atomic_claim_message_dispatch, fenced_complete_message_dispatch, fenced_fail_message_dispatch,
)


@pytest.fixture(scope="module")
def private_cluster(tmp_path_factory):
    if not shutil.which("initdb"):
        pytest.skip("PostgreSQL binaries required")
    root = tmp_path_factory.mktemp("quota")
    data = root / "cluster"
    password = secrets.token_hex(24)
    pw = root / "password"
    pw.write_text(password)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    subprocess.run(["initdb", "-D", str(data), "-U", "quota_test", "-A", "scram-sha-256",
                    "--pwfile", str(pw), "--no-locale", "-E", "UTF8"], check=True)
    pw.unlink()
    ctl = ["pg_ctl", "-D", str(data), "-w"]
    options = f"-h 127.0.0.1 -p {port}"
    if os.name == "posix":
        # Never use the system PostgreSQL socket directory for an unprivileged fixture.
        options += " -c unix_socket_directories=''"
    subprocess.run(ctl + ["-l", str(root / "pg.log"), "-o", options, "start"], check=True)
    try:
        prefix = f"postgresql+asyncpg://quota_test:{password}@127.0.0.1:{port}/"

        async def bootstrap():
            engine = create_async_engine(prefix + "postgres", isolation_level="AUTOCOMMIT")
            try:
                async with engine.connect() as conn:
                    for role in ("service_role", "postgres", "anon", "authenticated", "automio_app", "automio_scheduler"):
                        await conn.exec_driver_sql("CREATE ROLE " + role)
                    for name in ("beta_a", "beta_b"):
                        await conn.exec_driver_sql("CREATE DATABASE " + name)
            finally:
                await engine.dispose()

        asyncio.run(bootstrap())
        yield prefix
    finally:
        subprocess.run(ctl + ["-m", "fast", "stop"], check=True)
        shutil.rmtree(data)


@pytest.fixture(scope="module", params=["beta_a", "beta_b"])
def postgres(private_cluster, request):
    return private_cluster + request.param


def _upgrade(conn):
    """Apply every repository revision to the fixture connection, never the app DSN."""
    from alembic.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from alembic.operations import Operations

    conn.exec_driver_sql("CREATE TABLE public.alembic_version (version_num varchar(64) PRIMARY KEY)")
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "alembic"))
    ctx = MigrationContext.configure(conn, opts={
        "fn": lambda rev, context: scripts._upgrade_revs("heads", rev),
        "script": scripts,
    })
    with Operations.context(ctx):
        ctx.run_migrations()
    assert set(ctx.get_current_heads()) == set(scripts.get_heads())


@pytest.fixture(scope="module")
def schema(postgres):
    async def prepare():
        engine = create_async_engine(postgres)
        try:
            async with engine.begin() as db:
                await db.run_sync(_upgrade)
                trial = await db.scalar(text("""
                    SELECT EXISTS(SELECT FROM pg_enum
                    WHERE enumtypid='subscriptionstatus'::regtype AND enumlabel='TRIAL')
                """))
                return trial
        finally:
            await engine.dispose()
    return asyncio.run(prepare())


def test_unmodified_head_supports_trial(schema):
    assert schema, "Migrated subscriptionstatus is missing TRIAL"


@pytest.mark.asyncio
async def test_beta_cohort_admission_is_atomic_across_connections(postgres, schema):
    """Forty distinct merchants may enter; simultaneous forty-first is denied."""
    from sqlalchemy.exc import DBAPIError

    engine = create_async_engine(postgres)
    cohort_ids = []
    try:
        async with engine.begin() as db:
            for _ in range(39):
                user_id = uuid4()
                cohort_ids.append(user_id)
                await db.execute(text("""INSERT INTO users
                    (id,email,password_hash,role,subscription_status,subscription_tier,created_at)
                    VALUES (:u,:mail,'fixture','USER','ACTIVE','FREE',now())"""),
                    {"u": user_id, "mail": f"cohort-{user_id}@example.invalid"})
                await db.execute(text("""INSERT INTO subscriptions
                    (id,user_id,tier,status,extra_data)
                    VALUES (:id,:u,'FREE','TRIAL',CAST(:extra AS jsonb))"""),
                    {"id": uuid4(), "u": user_id, "extra": '{"plan":"beta_trial"}'})

        async def admit():
            user_id = uuid4()
            try:
                async with engine.begin() as db:
                    await db.execute(text("""INSERT INTO users
                        (id,email,password_hash,role,subscription_status,subscription_tier,created_at)
                        VALUES (:u,:mail,'fixture','USER','ACTIVE','FREE',now())"""),
                        {"u": user_id, "mail": f"cohort-{user_id}@example.invalid"})
                    await db.execute(text("""INSERT INTO subscriptions
                        (id,user_id,tier,status,extra_data)
                        VALUES (:id,:u,'FREE','TRIAL',CAST(:extra AS jsonb))"""),
                        {"id": uuid4(), "u": user_id, "extra": '{"plan":"beta_trial"}'})
                cohort_ids.append(user_id)
                return "admitted"
            except DBAPIError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "P4001"
                return "full"

        assert sorted(await asyncio.gather(admit(), admit())) == ["admitted", "full"]
        async with engine.connect() as db:
            count = await db.scalar(text("""SELECT count(*) FROM subscriptions
                WHERE extra_data->>'plan'='beta_trial'"""))
            assert count == 40
    finally:
        async with engine.begin() as db:
            for user_id in cohort_ids:
                await db.execute(text("DELETE FROM users WHERE id=:u"), {"u": user_id})
        await engine.dispose()


@pytest.fixture
async def store(postgres, schema):
    from app.services.invitation_service import ensure_beta_trial_subscription
    owner, project = uuid4(), uuid4()
    admin = create_async_engine(postgres)
    try:
        async with admin.begin() as seed:
            await seed.execute(text("""INSERT INTO users
                (id,email,password_hash,role,subscription_status,subscription_tier,created_at)
                VALUES (:u,:mail,'fixture','USER','ACTIVE','FREE',now())"""),
                {"u": owner, "mail": f"{owner}@example.invalid"})
            await seed.execute(text("""INSERT INTO projects(id,owner_id,name,project_code,created_at)
                VALUES (:p,:u,'fixture',:code,now())"""),
                {"p": project, "u": owner, "code": project.hex})
    finally:
        await admin.dispose()
    engine = create_async_engine(postgres, connect_args={"server_settings": {
        "role": "automio_app", "app.current_user_id": str(owner), "app.current_project_id": str(project),
    }})
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            assert await session.scalar(text("SELECT current_user")) == "automio_app"
            assert await session.scalar(text("SELECT row_security_active('subscriptions')"))
            sub = await ensure_beta_trial_subscription(session, owner)
            sub.limit_messages = sub.limit_ai_requests = 1
            await session.commit()
            yield session, project
    finally:
        await engine.dispose()
        cleanup = create_async_engine(postgres)
        try:
            async with cleanup.begin() as db:
                await db.execute(text("""UPDATE subscriptions
                    SET extra_data = jsonb_set(extra_data, '{plan}', '"fixture_completed"')
                    WHERE user_id=:u"""), {"u": owner})
        finally:
            await cleanup.dispose()


@pytest.mark.asyncio
async def test_live_ai_catalog_under_tenant_role(store):
    from app.domains.ai.sales_turn import CatalogQuery, catalog_reply
    from app.domains.ai.tools.service_grounding import CatalogGroundingService
    from app.domains.products.models import Product, ProductVariant

    db, project = store
    hoodie = Product(project_id=project, name="Hoodie", price=850, currency="EGP", stock_quantity=20)
    db.add_all([
        hoodie,
        Product(project_id=project, name="أحذية", price=500, currency="EGP", stock_quantity=3),
        Product(project_id=project, name="Archived", status="archived", price=1),
        Product(project_id=project, name="Hidden", is_active=False, price=1),
        Product(project_id=project, name="Unlisted", inventory_tracking=False, price=None),
        Product(project_id=project, name="Jacket", price=10, currency="USD", stock_quantity=3),
    ])
    await db.flush()
    for size, price, reserved in [("XL", 490, 2), ("M", 500, 0)]:
        db.add(ProductVariant(
            product_id=hoodie.id, project_id=project, sku="HD-" + size, title="Black " + size,
            options={"color": "black", "size": size}, price=price, currency="EGP",
            stock_quantity=2, reserved_quantity=reserved,
        ))
    db.add(ProductVariant(product_id=hoodie.id, project_id=project, sku="draft",
                          title="Red", price=1, status="draft"))
    await db.flush()
    service = CatalogGroundingService(db)

    async def search(message, **kwargs):
        return await service.search(project, CatalogQuery.parse(message), **kwargs)

    assert await service.search(uuid4(), CatalogQuery.parse("all")) == []
    assert await search("all", product_id="bad-id") == []
    assert len(await search("all", product_id=str(hoodie.id))) == 2
    catalog = await search("all")
    assert len(catalog) == 5
    unknown = next(p for p in catalog if p["name"] == "Unlisted")
    assert unknown["price"] is None and unknown["availability"] == "unknown"
    assert [p["name"] for p in await search("الاحذيه بكام؟")] == ["أحذية"]
    assert {p["sku"] for p in await search("الهودي الاسود")} == {"HD-XL", "HD-M"}
    assert [p["sku"] for p in await search("under 500 EGP")] == ["HD-XL"]
    assert len(await search("لحد ٥٠٠ جنيه")) == 3
    assert (await search("HD-M"))[0]["price"] == "500.00"
    query = CatalogQuery.for_turn("طب XL بكام؟", [{"role": "user", "content": "عايز الهودي الأسود"}])
    match, = await service.search(project, query)
    assert match["sku"] == "HD-XL" and match["availability"] == "sold_out"
    assert "490.00 EGP" in catalog_reply(query, [match], "Arabic")
    await db.execute(text("UPDATE product_variants SET reserved_quantity=0,price=499.95 WHERE sku='HD-XL'"))
    fresh, = await search("HD-XL")
    assert fresh["price"] == "499.95" and fresh["availability"] == "available"


@pytest.mark.asyncio
async def test_live_sales_history_and_variant_checkout(store):
    from datetime import datetime, timedelta, timezone
    from app.core.context import TenantContext
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime
    from app.domains.customers.models import CustomerProfile
    from app.domains.messages.models import Message, MessageDirection
    from app.domains.products.models import Product, ProductVariant

    db, project = store
    customer = CustomerProfile(project_id=project, customer_id=str(uuid4()))
    product = Product(project_id=project, name="Hoodie", currency="EGP", price=700)
    db.add_all([customer, product])
    await db.flush()
    variant = ProductVariant(project_id=project, product_id=product.id, title="Black XL",
                             sku="HD-XL", stock_quantity=4, reserved_quantity=1, currency="EGP", price=490)
    db.add(variant)
    now = datetime.now(timezone.utc)
    source = uuid4()
    for n, content in enumerate(["old", "/reset", "HD-XL", "private", "failed", "confirm order", "future"]):
        db.add(Message(id=source if n == 5 else uuid4(), project_id=project, customer_id=customer.id,
                       direction=MessageDirection.INBOUND, provider="fixture", content=content,
                       status="failed" if n == 4 else "sent", platform="instagram" if n == 3 else "whatsapp",
                       created_at=now + timedelta(seconds=n)))
    await db.flush()
    runtime = object.__new__(CanonicalAIRuntime)
    runtime.db, runtime.context = db, TenantContext(project_id=project, roles=["system"])
    runtime.clear_turn_context()
    history = await runtime._get_conversation_history(customer.id, channel="whatsapp", source_id=source)
    assert [m["content"] for m in history] == ["HD-XL"]
    fields = dict(customer_id=customer.id, project_id=project, shipping_address="Fixture street",
                  customer_name="Test", customer_phone="000")
    selection = {"product_id": str(product.id), "quantity": 2, "price": 1}
    ambiguous = await runtime._create_order(items=[selection], **fields)
    assert ambiguous["status"] == "error"
    selection["variant_id"] = str(variant.id)
    excessive = await runtime._create_order(items=[{**selection, "quantity": 4}], **fields)
    assert excessive["status"] == "error"
    assert await db.scalar(text("SELECT count(*) FROM orders")) == 0
    result = await runtime._create_order(items=[selection], **fields)
    assert result["status"] == "success", result
    assert result["total"] == 980 and result["currency"] == "EGP"
    assert await db.scalar(text("SELECT stock_quantity FROM product_variants WHERE sku='HD-XL'")) == 2
    assert await db.scalar(text("SELECT customer->>'name' FROM orders")) == "Test"


@pytest.mark.asyncio
async def test_smart_tracker_exhausted_ai_quota_never_calls_provider_or_persists(store):
    from app.services.smart_tracker import SmartTrackerService

    db, project_id = store
    owner_id = await db.scalar(text("SELECT owner_id FROM projects WHERE id=:p"), {"p": project_id})
    await db.execute(text("UPDATE subscriptions SET limit_ai_requests=0 WHERE user_id=:u"), {"u": owner_id})
    await db.commit()

    order_id = uuid4()
    customer_id = uuid4()
    project = SimpleNamespace(id=project_id, owner_id=owner_id, name="quota fixture")
    order = SimpleNamespace(
        id=order_id, project_id=project_id, customer_id=customer_id,
        customer={"name": "Customer"}, provider="whatsapp", status="confirmed",
        items=[], extra_data={},
    )
    rule = {"id": "quota-rule", "trigger_status": "confirmed", "delay_hours": 1}
    runtime = SimpleNamespace(
        gemini=SimpleNamespace(generate_response=AsyncMock(return_value={"text": "Should not send"})),
        openrouter=None, _send_message=AsyncMock(),
    )

    with patch("app.domains.ai.conversation.service_control.ConversationControlService.get_control_state", AsyncMock(return_value={"ai_enabled": True, "is_takeover": False, "takeover_version": 1})):
        await SmartTrackerService(db)._process_order_followup(project, order, rule, runtime, db)

    runtime.gemini.generate_response.assert_not_awaited()
    runtime._send_message.assert_not_awaited()
    message_id = uuid5(NAMESPACE_DNS, f"smart:{project_id}:{order_id}:quota-rule")
    assert await db.scalar(text("SELECT count(*) FROM messages WHERE id=:m"), {"m": message_id}) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_concurrent_last_unit(store, duplicate):
    db, project = store
    meters = [BetaMeter(db, project, "ai_requests", "same" if duplicate else str(i)) for i in range(10)]
    results = await asyncio.gather(*(m.reserve() for m in meters), return_exceptions=True)
    assert sum(isinstance(r, QuotaDenied) for r in results) == 9, results
    winner, = [m for m in meters if m.token]
    await winner.settle("confirmed")
    await winner.settle("confirmed")
    await winner.settle("released")
    data = await db.scalar(text("SELECT extra_data FROM subscriptions"))
    assert data["overage_enabled"] is False
    entries = data["quota_v1"]["ai_requests"]
    assert len(entries) == 1 and next(iter(entries.values()))["state"] == "confirmed"


@pytest.mark.asyncio
async def test_release_and_reconciliation(store):
    db, p = store
    meter = BetaMeter(db, p, "ai_requests", "one")
    await meter.reserve()
    await meter.settle("uncertain")
    other = BetaMeter(db, p, "ai_requests", "two")
    with pytest.raises(QuotaDenied):
        await other.reserve()
    await meter.settle("released")
    await other.reserve()
    await other.settle("confirmed")


@pytest.mark.asyncio
async def test_expired_and_missing(store):
    db, p = store
    for sql in ["UPDATE subscriptions SET started_at=now()-interval '8 days'", "DELETE FROM subscriptions"]:
        await db.execute(text(sql))
        await db.commit()
        with pytest.raises(QuotaDenied):
            await BetaMeter(db, p, "ai_requests", "one").reserve()


@pytest.mark.asyncio
async def test_human_and_ai_share_capacity(store):
    db, p = store
    for success in [False, True]:
        mid = uuid4()
        await db.execute(text("""INSERT INTO messages (id,project_id,direction,status,sender,provider,content,created_at)
            VALUES (:m,:p,'OUTBOUND','queued',jsonb_build_object('type','human','user_id','agent'),'whatsapp','hello',now())"""),
            {"m": mid, "p": p})
        await db.commit()
        ok, row, reason = await atomic_claim_message_dispatch(db, p, mid, "operator")
        assert ok, reason
        media = BetaMeter(db, p, "messages", "media")
        with pytest.raises(QuotaDenied):
            await media.reserve()
        if success:
            assert await fenced_complete_message_dispatch(db, p, mid, row["fencing_token"], "accepted")
        else:
            assert await fenced_fail_message_dispatch(db, p, mid, row["fencing_token"], "rejected")
    with pytest.raises(QuotaDenied):
        await media.reserve()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["instagram", "whatsapp"])
async def test_provider_fallback_and_duplicate_turn(store, channel):
    from unittest.mock import AsyncMock
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    primary, secondary = AsyncMock(), AsyncMock()
    primary.generate_response.return_value = {"error": "model unavailable"}
    secondary.generate_response.return_value = {"text": "accepted"}
    meter = BetaMeter(db, p, "ai_requests", channel)
    client, response = await meter.generate(primary, secondary, owner, prompt="hello")
    assert client is secondary and response["text"] == "accepted"
    for provider in (primary, secondary):
        assert provider.generate_response.await_args.kwargs["quota_meter"] is meter
        assert provider.generate_response.await_args.kwargs["user_id"] == owner
    for key in (channel, "next"):
        with pytest.raises(QuotaDenied):
            await BetaMeter(db, p, "ai_requests", key).generate(secondary, primary, owner)
    primary.generate_response.assert_awaited_once()
    secondary.generate_response.assert_awaited_once()
    data = await db.scalar(text("SELECT extra_data FROM subscriptions"))
    assert len(data["quota_v1"]["ai_requests"]) == 1


@pytest.mark.asyncio
async def test_failure_and_owner_mismatch(store):
    from unittest.mock import AsyncMock
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    provider = AsyncMock()
    provider.generate_response.return_value = {"error": "rejected"}
    for invalid in (None, uuid4()):
        with pytest.raises(QuotaDenied):
            await BetaMeter(db, p, "ai_requests", "turn").generate(provider, None, invalid)
    provider.generate_response.assert_not_awaited()
    _, result = await BetaMeter(db, p, "ai_requests", "turn").generate(provider, None, owner)
    assert result["status"] == "error"
    await BetaMeter(db, p, "ai_requests", "retry").reserve()


@pytest.mark.asyncio
async def test_atomic_rollback_and_no_daily_cap(store):
    from app.services.beta_quota import mutate
    db, p = store
    await db.execute(text("UPDATE subscriptions SET limit_messages=1000"))
    await db.commit()
    await mutate(db, p, "messages", "rollback")
    await db.rollback()
    for n in range(101):
        key = str(n)
        token = await mutate(db, p, "messages", key)
        await mutate(db, p, "messages", key, "confirmed", token=token)
    await db.commit()
    data = await db.scalar(text("SELECT extra_data FROM subscriptions"))
    assert len(data["quota_v1"]["messages"]) == 101


@pytest.mark.asyncio
async def test_ai_and_human_independence(store):
    db, p = store
    ai = BetaMeter(db, p, "ai_requests", "incoming")
    await ai.reserve()
    await ai.settle("confirmed")
    with pytest.raises(QuotaDenied):
        await BetaMeter(db, p, "ai_requests", "other").reserve()
    human = BetaMeter(db, p, "messages", "human")
    await human.reserve()
    await human.settle("confirmed")


@pytest.mark.asyncio
async def test_assistant_and_canonical_turn_share_owner(store):
    from types import SimpleNamespace
    from app.api.v1.assistant_helpers import assistant_turn
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    async with assistant_turn(db, SimpleNamespace(project_id=p, user_id=owner)) as op:
        op["result"] = {"text": "ok"}
    with pytest.raises(QuotaDenied):
        await BetaMeter(db, p, "ai_requests", "webhook").reserve()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["instagram", "whatsapp"])
async def test_canonical_generation_at_capacity_leaves_inbound_intact(store, channel):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.core.context import TenantContext
    from app.domains.ai.orchestrator import AIOrchestrator
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime
    from app.domains.customers.repository import CustomerProfileRepository
    db, p = store
    mid = uuid4()
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.execute(text("INSERT INTO messages(id,project_id,direction,provider,content,created_at) VALUES (:m,:p,'INBOUND','meta','hi',now())"),
                     {"m": mid, "p": p})
    await db.execute(text("UPDATE subscriptions SET limit_ai_requests=0"))
    await db.commit()
    project = SimpleNamespace(id=p, owner_id=owner, name="demo", settings={},
                              personality_prompt="Welcome", bot_name="agent", bot_tone="friendly")
    runtime = object.__new__(CanonicalAIRuntime)
    runtime.db = MagicMock(spec=AsyncSession, bind=db.bind)
    runtime.db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: project))
    runtime.context = TenantContext(project_id=p, roles=["system"])
    runtime.clear_turn_context()
    runtime.bind_dispatch_lease(mid, "lease")
    runtime._get_instructions_context = AsyncMock(return_value="")
    runtime._get_product_catalog = AsyncMock(return_value=[])
    runtime._get_knowledge_context = AsyncMock(return_value="")
    runtime._send_action = AsyncMock()
    runtime.gemini, runtime.openrouter = AsyncMock(), AsyncMock()
    runtime.gemini.api_keys = ["fake"]
    runtime.openrouter.is_configured = True
    with patch.object(CustomerProfileRepository, "get_profile_by_context",
                      AsyncMock(return_value=SimpleNamespace(ai_enabled=True))):
        result = await AIOrchestrator.process_customer_message(runtime, uuid4(), "hi", channel, p)
    runtime.clear_turn_context()
    assert result["status"] == "quota_denied", result
    runtime.gemini.generate_response.assert_not_awaited()
    runtime.openrouter.generate_response.assert_not_awaited()
    assert await db.scalar(text("SELECT count(*) FROM messages WHERE direction='INBOUND'")) == 1


@pytest.mark.asyncio
async def test_separate_text_and_media_then_recovery(store):
    from unittest.mock import AsyncMock
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime
    from app.services.subscription_service import SubscriptionService
    db, p = store
    await db.execute(text("UPDATE subscriptions SET limit_messages=3"))
    await db.commit()
    runtime = object.__new__(CanonicalAIRuntime)
    runtime.db = db
    mid = uuid4()
    runtime.bind_dispatch_lease(mid, "lease")
    try:
        for payload in ({"status": "success", "id": "text"}, {"id": "image"},
                        {"status": "error", "message": "timeout"}):
            await runtime._metered_send(p, AsyncMock(return_value=payload))
    finally:
        runtime.clear_turn_context()
    data = await db.scalar(text("SELECT extra_data FROM subscriptions"))
    entries = data["quota_v1"]["messages"]
    assert sorted(entry["state"] for entry in entries.values()) == ["confirmed", "confirmed", "uncertain"]
    key = f"reply:{mid}:2"
    original = entries[f"{p}:{key}"]["token"]
    await SubscriptionService(db).reconcile_usage(p, "messages", key, original, accepted=False)
    await db.commit()
    await BetaMeter(db, p, "messages", "next").reserve()


@pytest.mark.asyncio
async def test_uncertain_human_retry_fencing(store):
    db, p = store
    mid = uuid4()
    await db.execute(text("""INSERT INTO messages (id,project_id,direction,status,sender,provider,content,created_at)
        VALUES (:m,:p,'OUTBOUND','queued',jsonb_build_object('type','human','user_id','agent'),'whatsapp','hello',now())"""),
        {"m": mid, "p": p})
    await db.commit()
    ok, row, _ = await atomic_claim_message_dispatch(db, p, mid, "first")
    assert ok
    fence = row["fencing_token"]
    assert await fenced_fail_message_dispatch(db, p, mid, fence, "timeout", is_uncertain=True)
    assert not await fenced_complete_message_dispatch(db, p, mid, fence + 1, "stale")
    assert await fenced_complete_message_dispatch(db, p, mid, fence, "accepted")
    data = await db.scalar(text("SELECT extra_data FROM subscriptions"))
    assert data["quota_v1"]["messages"][f"{p}:send:{mid}"]["state"] == "confirmed"


async def approve_history(db, owner, ai, messages):
    from app.services import beta_quota_review as review
    from app.api.v1.admin_beta_quota import OpeningDecision
    actor = str(uuid4())
    report = await review.freeze_opening(db, owner, actor)
    await review.verify_opening(db, owner, actor, OpeningDecision(
        revision=report["revision"], ai_requests=ai, messages=messages, evidence_ref="HIST-101"))
    await db.commit()


@pytest.mark.asyncio
async def test_opening_balances_reporting_and_replay(store):
    from app.services.subscription_service import SubscriptionService
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.execute(text("""UPDATE subscriptions SET started_at=now()-interval '2 days',
                          limit_ai_requests=1000, limit_messages=1000"""))
    await db.execute(text("""INSERT INTO usage_tracking
        (id,subscription_id,user_id,period_start,period_end,created_at,ai_requests,messages_sent)
        SELECT gen_random_uuid(), id,user_id,started_at,trial_ends_at,started_at,7,1 FROM subscriptions"""))
    await db.execute(text("""INSERT INTO messages
        (id,project_id,direction,status,provider,content,created_at)
        SELECT gen_random_uuid(),:p,'OUTBOUND',s,'meta','test',now()-interval '1 hour'
         FROM unnest(ARRAY['sent','delivered','failed','queued']) s"""), {"p": p})
    await db.commit()
    service = SubscriptionService(db)
    preview = await service.beta_usage(owner)
    assert (preview["ai_requests"], preview["messages"]) == (7, 2)
    await db.commit()
    for resource in ("messages", "ai_requests"):
        assert preview["quota"][resource]["remaining"] == 0
        assert preview["quota"][resource]["opening_review_required"]
        with pytest.raises(QuotaDenied, match="opening_review_required"):
            await service.meter(p, resource, "pending").reserve()
    await approve_history(db, owner, 7, 2)
    m1 = service.meter(p, "messages", "test-1")
    await m1.reserve()
    await m1.settle("uncertain")
    await service.meter(p, "messages", "test-2").reserve()
    ai = service.meter(p, "ai_requests", "generation")
    await ai.reserve()
    await ai.settle("confirmed")
    # Late monthly counter edits must never be reapplied as another opening balance.
    await db.execute(text("UPDATE usage_tracking SET ai_requests=100"))
    await db.commit()
    usage = await service.beta_usage(owner)
    assert usage["ai_requests"] == 8
    assert usage["quota"]["messages"] == dict(
        confirmed=2, reserved=1, uncertain=1, occupied=4, remaining=996,
        review_required=1, limit=1000)
    assert (await service.beta_usage(owner)) == usage


@pytest.mark.asyncio
async def test_rejected_claim_is_terminal_even_when_capacity_returns(store):
    db, p = store
    meter = BetaMeter(db, p, "messages", "occupied")
    await meter.reserve()
    mid = uuid4()
    await db.execute(text("""INSERT INTO messages
        (id,project_id,direction,status,sender,provider,content,created_at)
        VALUES (:m,:p,'OUTBOUND','queued',jsonb_build_object('type','human','user_id','operator'),
                'whatsapp','never send',now())"""), {"m": mid, "p": p})
    await db.commit()
    ok, _, reason = await atomic_claim_message_dispatch(db, p, mid, "operator")
    assert not ok and reason == "quota:quota_exhausted"
    await meter.settle("released")
    assert await db.scalar(text("SELECT status FROM messages WHERE id=:m"), {"m": mid}) == "failed"
    assert not (await atomic_claim_message_dispatch(db, p, mid, "queue"))[0]
    assert await db.scalar(text("SELECT count(*) FROM messages WHERE status='queued'")) == 0


@pytest.mark.asyncio
async def test_restart_receipts_and_stale_generation(store):
    from app.services.beta_quota import recover_pending, receipt_id
    from app.services.subscription_service import SubscriptionService
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.execute(text("UPDATE subscriptions SET limit_messages=2"))
    await db.commit()
    ai = BetaMeter(db, p, "ai_requests", "interrupted")
    await ai.reserve()
    text_send = BetaMeter(db, p, "messages", "reply:first:0")
    image_send = BetaMeter(db, p, "messages", "reply:first:1")
    for meter in (text_send, image_send):
        await meter.reserve()
        await meter.settle("uncertain")
    await db.execute(text("""INSERT INTO messages
        (id,project_id,direction,status,provider,content,created_at,extra_data)
        VALUES (gen_random_uuid(),:p,'OUTBOUND','sent','meta','accepted',now(),
                jsonb_build_object('quota_receipt',CAST(:receipt AS text)))"""),
        {"p": p, "receipt": receipt_id(text_send.token)})
    await db.execute(text("""UPDATE subscriptions SET extra_data=jsonb_set(extra_data,
        ARRAY['quota_v1','ai_requests',CAST(:key AS text),'at'],
        to_jsonb(now()-interval '20 minutes'))"""), {"key": f"{p}:interrupted"})
    await db.commit()
    async with AsyncSession(db.bind) as restarted:
        assert await recover_pending(restarted, p) == 1
        await restarted.commit()
        assert await recover_pending(restarted, p) == 0
        report = await SubscriptionService(restarted).beta_usage(owner)
        assert report["quota"]["messages"]["confirmed"] == 1
        assert report["quota"]["messages"]["uncertain"] == 1
        assert report["quota"]["ai_requests"]["review_required"] == 1
        assert report["quota"]["ai_requests"]["remaining"] == 0
        await SubscriptionService(restarted).reconcile_usage(
            p, "ai_requests", "interrupted", ai.token, accepted=False)
        await restarted.commit()
    with pytest.raises(QuotaDenied, match="messages_exhausted"):
        await BetaMeter(db, p, "ai_requests", "next").reserve()
    await SubscriptionService(db).reconcile_usage(
        p, "messages", "reply:first:1", image_send.token, accepted=False)
    await db.commit()
    await BetaMeter(db, p, "ai_requests", "next").reserve()


@pytest.mark.asyncio
async def test_full_ledger_bound_and_last_slot(store):
    import json
    from app.services.beta_quota import MAX_LEDGER_BYTES
    db, p = store
    entries = {f"{p}:{uuid4()}": {"state": "confirmed"} for _ in range(999)}
    ledger = {"ai_requests": entries, "messages": entries, "opening": {"ai_requests": 0, "messages": 0}}
    await db.execute(text("""UPDATE subscriptions SET limit_ai_requests=1000, limit_messages=1000,
        extra_data=jsonb_set(extra_data,'{quota_v1}',CAST(:body AS jsonb))"""),
        {"body": json.dumps(ledger)})
    await db.commit()
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.commit()
    with pytest.raises(QuotaDenied, match="opening_review_required"):
        await BetaMeter(db, p, "ai_requests", "legacy").reserve()
    await approve_history(db, owner, 0, 0)
    for resource in ("ai_requests", "messages"):
        attempts = [BetaMeter(db, p, resource, uuid4().hex) for _ in range(4)]
        results = await asyncio.gather(*(m.reserve() for m in attempts), return_exceptions=True)
        assert sum(isinstance(r, QuotaDenied) for r in results) == 3
        winner, = [m for m in attempts if m.token]
        await winner.settle("confirmed")
    size = await db.scalar(text("SELECT pg_column_size(extra_data) FROM subscriptions"))
    assert 0 < size < MAX_LEDGER_BYTES
    print(f"2000 settled operations: {size} bytes in PostgreSQL")
    data = await db.scalar(text("SELECT extra_data FROM subscriptions"))
    for resource in ("ai_requests", "messages"):
        assert len(data["quota_v1"][resource]) == 1000


@pytest.mark.asyncio
async def test_project_only_worker_can_resolve_billing_owner(store, postgres):
    from app.core.tenant_session import TenantSession
    _, p = store
    engine = create_async_engine(postgres, connect_args={"server_settings": {"role": "automio_app"}})
    try:
        async with AsyncSession(engine) as raw:
            from app.services.beta_quota import bind_worker_billing_owner
            worker = TenantSession(raw, p)
            assert not await worker.scalar(text("SELECT count(*) FROM projects"))
            await bind_worker_billing_owner(worker, p)
            owner = await worker.scalar(text("SELECT owner_id FROM projects WHERE id=:p"), {"p": p})
            assert owner, "Project-only worker cannot establish billing identity under project RLS"
            from app.domains.projects.models import Project
            from sqlalchemy import select
            project = await worker.scalar(select(Project).where(Project.id == p))
            assert project.owner_id == owner
            assert await worker.scalar(text("SELECT count(*) FROM subscriptions")) == 1
            await worker.commit()
            assert not await raw.scalar(text("SELECT current_setting('app.current_user_id', true)"))
            assert not await raw.scalar(text("SELECT current_setting('app.current_project_id', true)"))
            assert await raw.scalar(text("SELECT public.current_project_billing_owner()")) is None
            await bind_worker_billing_owner(worker, p)
            assert not await worker.scalar(text("SELECT count(*) FROM projects WHERE id<>:p"), {"p": p})
            meter = BetaMeter(worker, p, "ai_requests", "webhook")
            meter.owner = owner
            await meter.reserve()
            await meter.settle("confirmed")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_historical_owner_isolation_and_legacy_cutoff(store):
    from app.services.subscription_service import SubscriptionService
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.execute(text("""UPDATE subscriptions SET started_at=now()-interval '3 days',
        expires_at=now()+interval '11 days',trial_ends_at=now()+interval '11 days',
        limit_messages=1000,limit_ai_requests=1000,
        extra_data=jsonb_set(extra_data,'{quota_v1}',jsonb_build_object(
          'messages',jsonb_build_object('old',jsonb_build_object(
          'state','confirmed','at',now()-interval '1 day'))))"""))
    await db.execute(text("""INSERT INTO messages
        (id,project_id,direction,status,provider,content,created_at)
        SELECT gen_random_uuid(),:p,'OUTBOUND','sent','meta','test',now()-make_interval(days=>n)
        FROM unnest(ARRAY[0,2,4]) n"""), {"p": p})
    await db.commit()
    service = SubscriptionService(db)
    assert (await service.beta_usage(owner))["messages"] == 2
    assert await service.beta_usage(uuid4()) == {}
    await db.commit()
    await approve_history(db, owner, 0, 1)
    m = BetaMeter(db, p, "messages", "new")
    await m.reserve()
    await m.settle("confirmed")
    assert (await service.beta_usage(owner))["messages"] == 3


@pytest.mark.asyncio
async def test_subscription_api_read_model_and_daily_policy(store):
    from app.services.subscription_service import SubscriptionService
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.execute(text("""UPDATE subscriptions SET limit_messages=1000, limit_ai_requests=1000,
                           trial_ends_at=started_at+interval '14 days',
                           expires_at=started_at+interval '14 days'"""))
    await db.commit()
    pending = BetaMeter(db, p, "messages", "pending")
    await pending.reserve()
    report = await SubscriptionService(db).get_user_subscription(owner)
    assert report["usage"]["messages"] == 0
    assert report["limits_status"]["messages"]["reserved"] == 1
    assert report["limits_status"]["messages"]["remaining"] == 999
    from datetime import datetime, timedelta
    info = report["subscription"]
    assert datetime.fromisoformat(info["expires_at"]) - datetime.fromisoformat(info["started_at"]) == timedelta(days=7)


@pytest.mark.asyncio
async def test_worker_resolver_scope_and_actor(store, postgres):
    from app.core.tenant_session import TenantSession
    from app.services.beta_quota import bind_worker_billing_owner
    db, p = store
    actual = await db.scalar(text("SELECT owner_id FROM projects"))
    engine = create_async_engine(postgres, connect_args={"server_settings": {"role": "automio_app"}})
    try:
        async with AsyncSession(engine) as raw:
            worker = TenantSession(raw, p)
            with pytest.raises(QuotaDenied, match="tenant_mismatch"):
                await bind_worker_billing_owner(worker, uuid4())
            assert await worker.scalar(text("SELECT public.current_project_billing_owner()")) == actual
            actor = str(uuid4())
            await worker.execute(text("SELECT set_config('app.current_user_id', :u, true)"), {"u": actor})
            await bind_worker_billing_owner(worker, p)
            assert await worker.scalar(text("SELECT current_setting('app.current_user_id')")) == actor
            assert await worker.scalar(text("SELECT public.current_project_billing_owner()")) is None
            assert not await worker.scalar(text("SELECT count(*) FROM subscriptions"))
            await worker.rollback()
            assert not await raw.scalar(text("SELECT current_setting('app.current_user_id',true)"))
            assert not await raw.scalar(text("SELECT current_setting('app.current_project_id',true)"))
            for role in ("anon", "authenticated", "automio_scheduler"):
                assert not await raw.scalar(text("""
                    SELECT has_function_privilege(CAST(:role AS name),
                          'public.current_project_billing_owner()', 'EXECUTE')
                """), {"role": role})
            assert await raw.scalar(text("""
                SELECT NOT rolcanlogin AND NOT rolsuper AND NOT rolbypassrls
                FROM pg_roles WHERE rolname='automio_billing_resolver'
            """))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_worker_without_actor_can_settle_after_commit(store, postgres):
    db, p = store
    engine = create_async_engine(postgres, connect_args={"server_settings": {"role": "automio_app"}})
    try:
        async with AsyncSession(engine) as raw:
            meter = BetaMeter(raw, p, "messages", "reply:worker:0")
            assert await meter.reserve()
            await meter.settle("confirmed")
            data = await db.scalar(text("SELECT extra_data FROM subscriptions"))
            assert data["quota_v1"]["messages"][f"{p}:reply:worker:0"]["state"] == "confirmed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_owner_history_periods_projects_and_manual_verification(store, postgres):
    from app.services import beta_quota_review as review
    from app.api.v1.admin_beta_quota import OpeningDecision
    from app.services.subscription_service import SubscriptionService
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    other, actor = uuid4(), str(uuid4())
    seed = create_async_engine(postgres)
    try:
        async with seed.begin() as insert:
            await insert.execute(text("""INSERT INTO projects(id,owner_id,name,project_code,created_at)
                VALUES (:p,:u,'second',:code,now())"""),
                {"p": other, "u": owner, "code": other.hex})
            await insert.execute(text("""INSERT INTO messages
                (id,project_id,direction,status,provider,content,created_at)
                VALUES (gen_random_uuid(),:p,'OUTBOUND','sent','meta','old',now()-interval '2 days'),
                       (gen_random_uuid(),:o,'OUTBOUND','sent','meta','old',now()-interval '3 days'),
                       (gen_random_uuid(),:o,'INBOUND','received','meta','old',now()-interval '2 days')"""),
                       {"p": p, "o": other})
    finally:
        await seed.dispose()
    await db.execute(text("""UPDATE subscriptions SET started_at=now()-interval '4 days',
                           limit_messages=1000,limit_ai_requests=1000"""))
    await db.execute(text("""INSERT INTO usage_tracking
        (id,subscription_id,user_id,period_start,period_end,created_at,ai_requests,messages_sent)
        SELECT gen_random_uuid(), id,user_id,started_at + make_interval(days => n),
               started_at + make_interval(days => n+2), started_at+make_interval(days => n),
               units,0 FROM subscriptions CROSS JOIN (VALUES (0,4),(0,6),(2,3)) AS x(n,units)"""))
    await db.commit()
    preview = await review.inspect_quota(db, owner)
    assert not preview["frozen"] and preview["revision"] is None
    assert preview["opening"]["ai_requests"] == 9
    assert preview["opening"]["messages"] == 2
    assert preview["opening"]["sources"]["projects"] == 2
    assert "duplicate_snapshots" in preview["opening"]["flags"]
    assert await db.scalar(text("SELECT current_setting('app.current_project_id')")) == str(p)
    assert not await db.scalar(text("SELECT count(*) FROM messages WHERE project_id=:o"), {"o": other})
    assert "quota_v1" not in await db.scalar(text("SELECT extra_data FROM subscriptions"))
    frozen = await review.freeze_opening(db, owner, actor)
    await db.commit()
    assert (await review.freeze_opening(db, owner, actor))["revision"] == frozen["revision"]
    await db.commit()
    with pytest.raises(QuotaDenied, match="opening_review_required"):
        await BetaMeter(db, p, "ai_requests", "new").reserve()
    initial = OpeningDecision(revision=frozen["revision"], ai_requests=9, messages=2, evidence_ref="HIST-900")
    frozen = await review.verify_opening(db, owner, actor, initial)
    await db.commit()
    ai = BetaMeter(db, p, "ai_requests", "new")
    await ai.reserve()
    await ai.settle("confirmed")
    decision = OpeningDecision(revision=frozen["revision"], ai_requests=8, messages=2, evidence_ref="HIST-901")
    updated = await review.verify_opening(db, owner, actor, decision)
    assert updated["usage"]["ai_requests"]["confirmed"] == 9
    assert updated["opening"]["review"] == "verified"
    await db.commit()
    with pytest.raises(review.ReviewConflict):
        await review.verify_opening(db, owner, actor, decision)
    await db.rollback()
    assert (await SubscriptionService(db).beta_usage(owner))["ai_requests"] == 9
    assert await db.scalar(text("SELECT count(*) FROM admin_audit_logs WHERE target=:o"),
                           {"o": str(owner)}) == 3


@pytest.mark.asyncio
async def test_operational_review_http_and_audit(store):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.api.v1.admin import router
    from app.core.database import get_db
    from app.core.security import verify_token
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.commit()
    actor = str(uuid4())
    operation = str(uuid4())
    meter = BetaMeter(db, p, "ai_requests", operation)
    await meter.reserve()
    app = FastAPI()
    app.include_router(router, prefix="/admin")
    async def session():
        async with AsyncSession(db.bind) as supplied:
            yield supplied
    app.dependency_overrides[get_db] = session
    identity = {"sub": actor, "role": "USER"}
    app.dependency_overrides[verify_token] = lambda: identity
    url = f"/admin/billing/beta-quota/{owner}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(url)).status_code == 403
        assert (await client.post(url + "/initialize")).status_code == 403
        assert (await client.post(url + "/resolve-ai", json={})).status_code == 403
        assert (await client.post(url + "/opening", json={})).status_code == 403
        identity["role"] = "ADMIN"
        assert (await client.get(url)).json()["ai_cases"] == []
        await meter.settle("uncertain")
        result = await client.get(url)
        assert result.status_code == 200 and meter.token not in result.text
        case, = result.json()["ai_cases"]
        assert case["reference"] == operation
        decision = {"case_id": case["case_id"], "outcome": "generation_succeeded"}
        assert (await client.post(url + "/resolve-ai", json=decision)).status_code == 422
        decision["evidence_ref"] = "PROVIDER-701"
        assert (await client.post(url + "/resolve-ai", json={**decision, "outcome": "timeout"})).status_code == 422
        assert (await client.post(url + "/resolve-ai", json=decision)).status_code == 200
        assert (await client.post(url + "/resolve-ai", json=decision)).status_code == 409
        report = (await client.get(url)).json()
        assert report["ai_cases"] == [] and report["usage"]["ai_requests"]["confirmed"] == 1
    log = (await db.execute(text("SELECT * FROM admin_audit_logs WHERE target=:o"),
                            {"o": str(owner)})).mappings().one()
    assert log["actor_id"] == actor and log["action"] == "BETA_AI_CONFIRMED"
    assert log["safe_metadata"]["evidence_ref"] == "PROVIDER-701"
    assert meter.token not in str(log)


@pytest.mark.asyncio
async def test_racing_decisions_and_reused_operation(store):
    from app.api.v1.admin_beta_quota import GenerationDecision
    from app.services import beta_quota_review as review
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.commit()
    meter = BetaMeter(db, p, "ai_requests", "assistant:" + str(uuid4()))
    await meter.reserve()
    await meter.settle("uncertain")
    case, = (await review.inspect_quota(db, owner))["ai_cases"]
    await db.commit()
    decision = GenerationDecision(case_id=case["case_id"], outcome="never_executed", evidence_ref="TRACE-44")
    async def decide():
        async with AsyncSession(db.bind) as another, another.begin():
            return await review.resolve_ai(another, owner, str(uuid4()), decision)
    results = await asyncio.gather(decide(), decide(), return_exceptions=True)
    assert sum(isinstance(r, review.ReviewConflict) for r in results) == 1
    assert sum(isinstance(r, dict) and r["state"] == "released" for r in results) == 1
    await meter.reserve()
    await meter.settle("uncertain")
    with pytest.raises(review.ReviewConflict):
        await decide()
    new_case, = (await review.inspect_quota(db, owner))["ai_cases"]
    assert new_case["case_id"] != case["case_id"]
    assert await db.scalar(text("SELECT count(*) FROM admin_audit_logs WHERE target=:o"),
                           {"o": str(owner)}) == 1


@pytest.mark.asyncio
async def test_review_after_expiration_and_rollback_on_audit_failure(store):
    from unittest.mock import patch
    from app.api.v1.admin_beta_quota import GenerationDecision, resolve_ai
    from app.services import beta_quota_review as review
    db, p = store
    actor = str(uuid4())
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.commit()
    meter = BetaMeter(db, p, "ai_requests", "stale")
    await meter.reserve()
    await db.execute(text("""UPDATE subscriptions SET expires_at=now()-interval '1 minute',
        extra_data=jsonb_set(extra_data, ARRAY['quota_v1','ai_requests',CAST(:key AS text),'at'],
        to_jsonb(now()-interval '20 minutes'))"""), {"key": f"{p}:stale"})
    await db.commit()
    report = await review.inspect_quota(db, owner)
    assert report["expired"] and report["usage"]["ai_requests"]["review_required"] == 1
    decision = GenerationDecision(case_id=report["ai_cases"][0]["case_id"],
                                  outcome="generation_failed", evidence_ref="FAIL-256")
    with patch.object(review, "_audit", side_effect=RuntimeError("audit unavailable")):
        with pytest.raises(RuntimeError, match="audit unavailable"):
            await resolve_ai(owner, decision, actor, db)
    assert (await review.inspect_quota(db, owner))["ai_cases"][0]["case_id"] == decision.case_id
    await resolve_ai(owner, decision, actor, db)
    assert (await review.inspect_quota(db, owner))["usage"]["ai_requests"]["occupied"] == 0
    with pytest.raises(QuotaDenied, match="expired"):
        await BetaMeter(db, p, "ai_requests", "new").reserve()


@pytest.mark.asyncio
async def test_timeout_then_denied_fallback_retains_review_case(store):
    from unittest.mock import AsyncMock
    from app.services import beta_quota_review as review
    db, project = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.commit()
    primary, fallback = AsyncMock(), AsyncMock()
    primary.generate_response.side_effect = TimeoutError()
    fallback.generate_response.return_value = {"error": "limit_exceeded"}
    meter = BetaMeter(db, project, "ai_requests", str(uuid4()))
    with pytest.raises(QuotaDenied, match="quota_exhausted"):
        await meter.generate(primary, fallback, owner)
    report = await review.inspect_quota(db, owner)
    case, = report["ai_cases"]
    assert case["state"] == "uncertain"
    assert report["usage"]["ai_requests"]["occupied"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second,state", [
    ({"error": "rejected"}, {"error": ""}, "uncertain"),
    ({"error": "timeout"}, {"error": "rejected"}, "uncertain"),
    ({"error": "timeout"}, {"text": "done"}, "confirmed"),
    ({"error": "rejected"}, {"error": "rejected"}, "released"),
])
async def test_assistant_query_attempts(store, monkeypatch, first, second, state):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.api.v1 import assistant
    from app.domains.ai.providers import openrouter
    from app.services import beta_quota_review as review
    db, project = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.commit()
    context = SimpleNamespace(project_id=project, user_id=owner)
    primary = SimpleNamespace(generate_response=AsyncMock(return_value=first))
    backup = SimpleNamespace(is_configured=True, generate_response=AsyncMock(return_value=second))
    monkeypatch.setattr(assistant, "resolve_tenant_context", AsyncMock(return_value=context))
    monkeypatch.setattr(assistant, "build_assistant_context", AsyncMock(return_value={}))
    monkeypatch.setattr(assistant, "log_and_track_ai_usage", AsyncMock())
    monkeypatch.setattr(assistant, "settings", SimpleNamespace(OPENROUTER_API_KEY="stub"))
    monkeypatch.setattr(assistant, "get_gemini_without_tracking", lambda: primary)
    monkeypatch.setattr(openrouter, "OpenRouterClient", lambda: backup)
    query = SimpleNamespace(project_id=project, context={}, order_id=None,
                            message="hello", use_function_calling=False)
    await assistant.query_assistant(query, str(owner), db)
    primary.generate_response.assert_awaited_once()
    backup.generate_response.assert_awaited_once()
    report = await review.inspect_quota(db, owner)
    usage = report["usage"]["ai_requests"]
    assert usage["occupied"] == int(state != "released")
    assert usage["confirmed"] == int(state == "confirmed")
    assert len(report["ai_cases"]) == int(state == "uncertain")


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["sales", "sentiment"])
async def test_assistant_other_routes_keep_unknown_attempt(store, monkeypatch, route):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.api.v1 import assistant
    from app.domains.ai.providers import openrouter
    from app.services import beta_quota_review as review
    db, project = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.commit()
    context = SimpleNamespace(project_id=project, user_id=owner)
    primary = SimpleNamespace(generate_sales_reply=AsyncMock(return_value={"error": "rejected"}),
                              analyze_sentiment=AsyncMock(side_effect=TimeoutError()))
    backup = SimpleNamespace(is_configured=True, generate_sales_reply=AsyncMock(return_value={"error": "504"}),
                             analyze_sentiment=AsyncMock(return_value={"error": "rejected"}))
    monkeypatch.setattr(assistant, "resolve_tenant_context", AsyncMock(return_value=context))
    monkeypatch.setattr(assistant, "log_and_track_ai_usage", AsyncMock())
    monkeypatch.setattr(assistant, "settings", SimpleNamespace(OPENROUTER_API_KEY="stub"))
    monkeypatch.setattr(assistant, "get_gemini_without_tracking", lambda: primary)
    monkeypatch.setattr(openrouter, "OpenRouterClient", lambda: backup)
    if route == "sentiment":
        await assistant.analyze_sentiment(project, "hello", str(owner), db)
        backup.analyze_sentiment.assert_awaited_once()
    else:
        order = SimpleNamespace(id=uuid4(), external_id="test", status="new",
                                customer={}, total=1, currency="USD")
        monkeypatch.setattr(assistant.OrderRepository, "get_by_context", AsyncMock(return_value=order))
        request = SimpleNamespace(project_id=project, order_id=order.id, customer_message="hello")
        await assistant.generate_reply(request, str(owner), db)
        backup.generate_sales_reply.assert_awaited_once()
    report = await review.inspect_quota(db, owner)
    case, = report["ai_cases"]
    assert case["state"] == "uncertain" and case["source"] == "assistant"


@pytest.mark.asyncio
async def test_pending_opening_allows_settlement_but_no_new_usage(store):
    from app.services import beta_quota_review as review
    from app.api.v1.admin_beta_quota import GenerationDecision
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.commit()
    meter = BetaMeter(db, p, "ai_requests", "previous")
    await meter.reserve()
    await meter.settle("uncertain")
    await db.execute(text("""UPDATE subscriptions SET extra_data =
        extra_data #- '{quota_v1,opening,review}'"""))
    await db.commit()
    report = await review.inspect_quota(db, owner)
    assert report["opening"]["review"] == "pending"
    decision = GenerationDecision(case_id=report["ai_cases"][0]["case_id"],
                                  outcome="generation_succeeded", evidence_ref="TEST-100")
    await review.resolve_ai(db, owner, uuid4(), decision)
    await db.commit()
    assert (await review.inspect_quota(db, owner))["usage"]["ai_requests"]["confirmed"] == 1
    with pytest.raises(QuotaDenied, match="opening_review_required"):
        await BetaMeter(db, p, "messages", "next").reserve()


@pytest.mark.asyncio
async def test_release_policy_real_preferences(store, postgres):
    from types import SimpleNamespace
    from app.api.v1.integrations import channel_capabilities
    from app.services.integration_policy_service import is_integration_enabled
    db, p = store
    seed = create_async_engine(postgres)
    try:
        async with seed.begin() as conn:
            await conn.execute(text("""INSERT INTO integration_global_policies
                (provider,is_enabled,updated_by,version) VALUES ('tiktok',true,'fixture',1)
                ON CONFLICT(provider) DO UPDATE SET is_enabled=true"""))
            await conn.execute(text("""INSERT INTO integration_account_policies
                (id,project_id,provider,is_enabled,updated_by,version) VALUES
                (gen_random_uuid(),:p,'tiktok',true,'fixture',1),
                (gen_random_uuid(),:p,'instagram',false,'fixture',1)"""), {"p":p})
        before = await db.scalar(text("SELECT extra_data FROM subscriptions"))
        from app.services.integration_policy_service import resolve_effective_policy
        stored = await resolve_effective_policy(db, p, "tiktok")
        assert stored["account_enabled"] and stored["global_enabled"]
        assert stored["blocked_by"] == "release" and not stored["effective_enabled"]
        assert not await is_integration_enabled(db, p, "tiktok")
        assert not await is_integration_enabled(db, p, "instagram")
        for alias in ("wa_gateway", "whatsapp_baileys", "whatsapp_cloud"):
            assert await is_integration_enabled(db, p, alias)
        caps = await channel_capabilities(p, SimpleNamespace(project_id=p), db)
        assert caps["channels"] == ["whatsapp", "facebook"]
        assert caps["integration_capacity"]["remaining"] == 3
        assert before == await db.scalar(text("SELECT extra_data FROM subscriptions"))
    finally:
        await seed.dispose()


@pytest.mark.asyncio
async def test_release_concurrent_first_preference_and_audit_rollback(store):
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.exc import DBAPIError
    from app.services.integration_control_admin_service import set_account_policy
    db, project = store

    async def disable():
        async with AsyncSession(db.bind, expire_on_commit=False) as other:
            return await set_account_policy(other, project, "instagram", False, "test")

    results = await asyncio.gather(disable(), disable())
    assert all(r["blocked_by"] == "account" for r in results)
    preference = text("""SELECT is_enabled, version FROM integration_account_policies
                         WHERE project_id=:p AND provider='instagram'""")
    audit = text("SELECT count(*) FROM integration_policy_audit_logs WHERE project_id=:p")
    assert (await db.execute(preference, {"p": project})).one() == (False, 2)
    assert await db.scalar(audit, {"p": project}) == 2
    await db.commit()
    # Force only the audit INSERT to fail after the preference has been flushed.
    from sqlalchemy import event
    from app.domains.integrations.policy_models import IntegrationPolicyAuditLog

    def reject_audit(mapper, connection, target):
        connection.execute(text("SELECT 1 / 0"))

    event.listen(IntegrationPolicyAuditLog, "before_insert", reject_audit)
    try:
        with pytest.raises(DBAPIError, match="division by zero"):
            await set_account_policy(db, project, "instagram", True, "test")
    finally:
        event.remove(IntegrationPolicyAuditLog, "before_insert", reject_audit)
    assert (await db.execute(preference, {"p": project})).one() == (False, 2)
    assert await db.scalar(audit, {"p": project}) == 2


async def queue_beta_message(db, project, channel):
    mid = uuid4()
    await db.execute(text("""INSERT INTO messages
        (id,project_id,direction,status,sender,recipient,provider,platform,content,created_at)
        VALUES (:m,:p,'OUTBOUND','queued',jsonb_build_object('type','human','user_id','agent'),
        jsonb_build_object('id','10001'),:channel,:channel,'test',now())"""),
        {"m": mid, "p": project, "channel": channel})
    await db.commit()
    return mid


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["tiktok", "instagram"])
async def test_policy_denial_precedes_any_quota_write(store, channel):
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.domains.integrations.policy_models import IntegrationAccountPolicy
    db, p = store
    mid = await queue_beta_message(db, p, channel)
    before = await db.scalar(text("SELECT extra_data FROM subscriptions"))
    await db.commit()
    async with AsyncSession(db.bind) as editor:
        # Same project lock as the account policy writer. Queue the dispatch
        # behind a change which has not committed yet.
        await editor.execute(text("SELECT id FROM projects WHERE id=:p FOR UPDATE"), {"p": p})
        editor.add(IntegrationAccountPolicy(project_id=p, provider=channel, is_enabled=False))
        await editor.flush()
        task = asyncio.create_task(atomic_claim_message_dispatch(db, p, mid, "worker"))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=0.15)
        except asyncio.TimeoutError:
            pass
        finally:
            await editor.commit()
        assert await asyncio.wait_for(task, 5) == (False, None, "integration_disabled")
    assert await db.scalar(text("SELECT extra_data FROM subscriptions")) == before
    assert await db.scalar(text("SELECT status FROM messages WHERE id=:m"), {"m":mid}) == "failed"


@pytest.mark.asyncio
async def test_forty_distinct_merchant_trials(postgres, schema):
    from datetime import timedelta
    from app.services.invitation_service import ensure_beta_trial_subscription
    from sqlalchemy.ext.asyncio import AsyncSession
    engine = create_async_engine(postgres)
    owners = [uuid4() for _ in range(40)]
    try:
        async with AsyncSession(engine) as db:
            await db.execute(text("""INSERT INTO users
                (id,email,password_hash,role,subscription_status,subscription_tier,created_at)
                VALUES (:u,:mail,'fixture','USER','ACTIVE','FREE',now())"""),
                [{"u": u, "mail": f"{u}@example.invalid"} for u in owners])
            for owner in owners:
                sub = await ensure_beta_trial_subscription(db, owner)
                assert sub.limit_integrations == 3
                assert sub.limit_messages == sub.limit_ai_requests == 1000
                assert sub.trial_ends_at == sub.expires_at == sub.started_at + timedelta(days=7)
            assert await db.scalar(text("SELECT count(DISTINCT user_id) FROM subscriptions "
                                        "WHERE user_id=ANY(CAST(:ids AS uuid[]))"), {"ids":owners}) == 40
            projects = [uuid4() for _ in owners]
            await db.execute(text("""INSERT INTO projects(id,owner_id,name,project_code,created_at)
                VALUES (:p,:u,'cohort',:code,now())"""),
                [{"p":p,"u":u,"code":p.hex} for p,u in zip(projects, owners)])
            await db.execute(text("SET LOCAL ROLE automio_app"))
            from app.domains.integrations.admission import capacity
            for p,u in zip(projects, owners):
                await db.execute(text("""SELECT set_config('app.current_project_id',:p,true),
                                         set_config('app.current_user_id',:u,true)"""),
                                 {"p":str(p),"u":str(u)})
                assert (await capacity(db, p, admit=True))["remaining"] == 3
            await db.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,outcome", [
    ("business_api", "sent"), ("baileys", "sent"), ("facebook", "sent"),
    ("instagram", "sent"), ("instagram", "failed"), ("instagram", "uncertain"),
    ("facebook", "failed"), ("facebook", "uncertain"),
    ("business_api", "uncertain"), ("baileys", "uncertain"), ("business_api", "failed"),
])
async def test_deferred_transport_and_quota(store, postgres, monkeypatch, kind, outcome):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import MagicMock, AsyncMock
    import httpx
    from app.domains.integrations.models import Integration, IntegrationStatus
    from app.services import emergency_stop, whatsapp_gateway_client
    from app.services.integrations import whatsapp_transport, whatsapp_baileys, facebook, instagram
    from app.workers.tasks.core import send_message_task
    db, p = store
    channel = kind if kind in ("facebook", "instagram") else "whatsapp"
    cfg = {"whatsapp_provider": kind, "phone_number_id": "phone", "access_token": "fixture"}
    db.add(Integration(project_id=p, provider=channel, status=IntegrationStatus.CONNECTED,
                       config=cfg, extra_data={"session_id":"old-session"}))
    mid = await queue_beta_message(db, p, channel)
    monkeypatch.setattr(emergency_stop, "is_emergency_stop_active", AsyncMock(return_value=False))
    sign = MagicMock(return_value="unit")
    monkeypatch.setattr(whatsapp_gateway_client, "build_dispatch_auth_token", sign)
    clients = {}
    for name, module, attr in [
        ("business_api", whatsapp_transport, "WhatsAppService"),
        ("baileys", whatsapp_baileys, "WhatsAppBaileysService"),
        ("facebook", facebook, "FacebookClient"),
        ("instagram", instagram, "InstagramClient"),
    ]:
        client = AsyncMock()
        client.send_message.return_value = {"id": "accepted"}
        clients[name] = client
        monkeypatch.setattr(module, attr, MagicMock(return_value=client))
    if outcome == "uncertain":
        clients[kind].send_message.side_effect = TimeoutError()
    if outcome == "failed" and channel != "whatsapp":
        clients[kind].send_message.return_value = {"status":"error","message":"rejected","delivery":"rejected"}
    elif outcome == "failed":
        req = httpx.Request("POST", "https://example.invalid")
        clients[kind].send_message.side_effect = httpx.HTTPStatusError(
            "rejected", request=req, response=httpx.Response(400, request=req))

    @asynccontextmanager
    async def local(pid):
        assert pid == str(p)
        yield db

    # Run the task body locally. No broker, task scheduling or provider calls.
    worker = SimpleNamespace(tenant_db=local, run_coro=lambda coro: coro, request=None,
                             retry=MagicMock(return_value=RuntimeError("test retry")))
    run = send_message_task.run.__func__
    if outcome == "failed":
        with pytest.raises(RuntimeError, match="test retry"):
            await run(worker, str(p), str(mid))
    else:
        assert (await run(worker, str(p), str(mid)))["status"] == outcome
    if channel == "whatsapp":
        attempts = await db.scalar(text("SELECT extra_data->'whatsapp_attempts' FROM messages WHERE id=:m"),
                                   {"m":mid})
        route, = attempts.values()
        assert route["transport"] == ("gateway" if kind == "baileys" else "cloud")
        assert "fixture" not in str(route)
    assert sum(c.send_message.await_count for c in clients.values()) == 1
    clients[kind].send_message.assert_awaited_once()
    if kind == "baileys":
        assert clients[kind].send_message.await_args.kwargs["dispatch_auth"] == "unit"
        clients[kind].aclose.assert_awaited_once()
    else:
        sign.assert_not_called()
    assert await db.scalar(text("SELECT status FROM messages WHERE id=:m"), {"m":mid}) == outcome
    ledger = (await db.scalar(text("SELECT extra_data FROM subscriptions")))["quota_v1"]
    entries = ledger["messages"]
    if outcome == "failed":
        assert not entries
    else:
        assert entries[f"{p}:send:{mid}"]["state"] == ("confirmed" if outcome == "sent" else "uncertain")
    assert not (await atomic_claim_message_dispatch(db,p,mid,"duplicate"))[0]


@pytest.mark.asyncio
async def test_expired_delivery_lease_cannot_be_resent_by_duplicate_worker(store):
    db, p = store
    mid = await queue_beta_message(db, p, "whatsapp")
    ok, claim, reason = await atomic_claim_message_dispatch(db, p, mid, "original", lease_seconds=-1)
    assert ok, reason
    assert not (await atomic_claim_message_dispatch(db, p, mid, "duplicate"))[0]
    assert await fenced_complete_message_dispatch(db, p, mid, claim["fencing_token"], "receipt")
    ledger = (await db.scalar(text("SELECT extra_data FROM subscriptions")))["quota_v1"]
    assert ledger["messages"] == {f"{p}:send:{mid}": {"state":"confirmed"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [
    "cloud_to_gateway", "gateway_to_cloud", "session", "endpoint", "replacement", "legacy", "match",
])
async def test_recovery_requires_original_transport(store, monkeypatch, scenario):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from app.domains.integrations.models import Integration, IntegrationStatus
    from app.services import emergency_stop, whatsapp_gateway_client as gateway
    from app.services.integrations.whatsapp_transport import pin_transport, transport_identity
    from app.workers.tasks.core import process_message_queue, send_message_task

    db, p = store
    original = {"whatsapp_provider":"business_api" if scenario == "cloud_to_gateway" else "baileys",
                "phone_number_id":"cloud-number", "base_url":"https://old.invalid"}
    integration = Integration(project_id=p, provider="whatsapp", config=original,
                              status=IntegrationStatus.CONNECTED, extra_data={"session_id":"session-a"})
    db.add(integration)
    mid = await queue_beta_message(db, p, "whatsapp")
    ends = await db.scalar(text("SELECT trial_ends_at FROM subscriptions"))
    ok, claim, reason = await atomic_claim_message_dispatch(db, p, mid, "operator")
    assert ok, reason
    dispatch = claim["dispatch_id"]
    route = transport_identity(integration)
    if scenario != "legacy":
        assert await pin_transport(db, p, mid, dispatch, claim["fencing_token"], route)
        assert not await pin_transport(db, p, mid, dispatch, claim["fencing_token"], {**route, "session_id":"other"})
        assert not await pin_transport(db, p, mid, dispatch, claim["fencing_token"] + 1, route)

    if scenario in ("gateway_to_cloud", "cloud_to_gateway"):
        integration.config = {**original, "whatsapp_provider":
                              "baileys" if scenario == "cloud_to_gateway" else "business_api"}
    elif scenario == "session":
        integration.extra_data = {"session_id":"session-b"}
    elif scenario == "endpoint":
        integration.config = {**original, "base_url":"https://other.invalid"}
    elif scenario == "replacement":
        integration.status = IntegrationStatus.DISCONNECTED
        db.add(Integration(project_id=p, provider="whatsapp", config=original,
                           status=IntegrationStatus.CONNECTED, extra_data={"session_id":"session-a"}))
    await db.execute(text("""UPDATE messages SET extra_data=jsonb_set(extra_data,
        '{lease_expires_at}',to_jsonb(now()-interval '2 minutes')) WHERE id=:m"""), {"m":mid})
    await db.commit()
    discovery = MagicMock(execute=AsyncMock(side_effect=[
        MagicMock(all=lambda: []),
        MagicMock(fetchall=lambda: [(mid,p,"whatsapp","whatsapp","sending",dispatch)]),
    ]))

    @asynccontextmanager
    async def session(project=None):
        yield db if project else discovery

    fake = AsyncMock()
    fake.get_dispatch_status.return_value = SimpleNamespace(
        status=gateway.GatewayDispatchStatus.FOUND_SENT, provider_message_id="accepted")
    factory = MagicMock(return_value=fake)
    monkeypatch.setattr(gateway, "WhatsAppGatewayClient", factory)
    monkeypatch.setattr(emergency_stop, "is_emergency_stop_active", AsyncMock(return_value=False))
    delayed = MagicMock()
    monkeypatch.setattr(send_message_task, "delay", delayed)
    worker = SimpleNamespace(discovery_db=session, tenant_db=session, run_coro=lambda coro: coro)
    result = await process_message_queue.run.__func__(worker)
    delayed.assert_not_called()
    status = await db.scalar(text("SELECT status FROM messages WHERE id=:m"), {"m":mid})
    after, data = (await db.execute(text("SELECT trial_ends_at, extra_data FROM subscriptions"))).one()
    assert after == ends
    entry = data["quota_v1"]["messages"][f"{p}:send:{mid}"]
    if scenario == "match":
        assert status == "sent" and entry["state"] == "confirmed"
        fake.get_dispatch_status.assert_awaited_once_with("session-a", dispatch)
    else:
        factory.assert_not_called()
        assert result["escalated"] == 1
        assert status == "manual_review" and entry["state"] == "reserved"


@pytest.mark.asyncio
@pytest.mark.parametrize("channel,delivery", [
    ("whatsapp", "unknown"), ("instagram", "unknown"), ("instagram", "rejected"),
])
async def test_sync_message_service_preserves_attempt_on_flush(store, monkeypatch, channel, delivery):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.core.context import TenantContext
    from app.core.uow import UnitOfWork
    from app.domains.customers.repository import CustomerProfileRepository
    from app.domains.integrations.models import Integration, IntegrationStatus, IntegrationProvider
    from app.domains.messages.service import MessageService
    from app.domains.messages.schemas import MessageSend
    from app.services import emergency_stop
    from app.services.integrations.whatsapp import WhatsAppService
    from app.services.integrations.instagram import InstagramClient
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    ctx = TenantContext(project_id=p, user_id=owner, roles=["owner"])
    db.add(Integration(project_id=p, provider=channel, status=IntegrationStatus.CONNECTED,
                       config={"whatsapp_provider":"business_api", "phone_number_id":"number",
                               "page_id":"page", "access_token":"stub"}, extra_data={}))
    await db.commit()
    monkeypatch.setattr(emergency_stop, "is_emergency_stop_active", AsyncMock(return_value=False))
    monkeypatch.setattr(CustomerProfileRepository, "get_profile_by_context",
                        AsyncMock(return_value=SimpleNamespace(platform_accounts={channel:"10001"})))
    send = AsyncMock(return_value={"status":"error", "message":"", "delivery":delivery})
    monkeypatch.setattr(WhatsAppService if channel == "whatsapp" else InstagramClient, "send_message", send)
    payload = MessageSend(recipient={"phone":"10001"}, content="fixture", provider=IntegrationProvider(channel))
    msg = await asyncio.wait_for(MessageService(UnitOfWork(db)).send_message(ctx, payload), 8)
    send.assert_awaited_once()
    await db.commit()
    status, extra = (await db.execute(text("SELECT status, extra_data FROM messages WHERE id=:id"),
                                      {"id":msg.id})).one()
    assert status == ("failed" if delivery == "rejected" else "uncertain")
    if channel == "whatsapp":
        assert extra["whatsapp_attempts"][extra["dispatch_id"]]["transport"] == "cloud"
    entries = (await db.scalar(text("SELECT extra_data FROM subscriptions")))["quota_v1"]["messages"]
    if delivery == "rejected":
        assert not entries
    else:
        assert entries[f"{p}:send:{msg.id}"]["state"] == "uncertain"


@pytest.mark.asyncio
async def test_three_beta_channels_together(store):
    from app.domains.integrations.models import Integration, IntegrationStatus
    from app.services.integration_policy_service import is_integration_enabled

    db, project = store
    assert await db.scalar(text("SELECT limit_integrations FROM subscriptions")) == 3
    from app.services.usage_tracker import UsageTracker
    tracker = UsageTracker(db)
    owner = await db.scalar(text("SELECT owner_id FROM projects WHERE id=:p"), {"p": project})
    for used, channel in enumerate(("instagram", "whatsapp", "facebook")):
        slots = (await tracker.check_usage_limits(project, owner))["limits"]["integrations"]
        assert slots["allowed"] and slots["limit"] == 3 and slots["remaining"] == 3 - used
        assert await is_integration_enabled(db, project, channel)
        db.add(Integration(project_id=project, provider=channel, status=IntegrationStatus.CONNECTED,
                           config={}, extra_data={}))
    await db.commit()
    assert not await tracker.can_create_resource(project, owner, "integrations")
    assert await db.scalar(text("SELECT count(DISTINCT provider) FROM integrations "
                                "WHERE project_id=:p"), {"p": project}) == 3
    assert not await is_integration_enabled(db, project, "tiktok")


@pytest.mark.asyncio
async def test_beta_channel_upgrade_preserves_overrides_and_quota(store, postgres):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    def upgrade(conn, reviewed=None):
        from argparse import Namespace
        from alembic.config import Config
        config = Config(cmd_opts=Namespace(x=[f"beta_slot_ids={reviewed}"] if reviewed else []))
        scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "alembic"))
        from alembic.runtime.environment import EnvironmentContext
        env = EnvironmentContext(config, scripts)
        env.configure(connection=conn)
        with Operations.context(env.get_context()):
            scripts.get_revision("2026_12_14_beta_channels").module.upgrade()

    db, project = store
    owner = await db.scalar(text("SELECT owner_id FROM projects WHERE id=:p"), {"p": project})
    engine = create_async_engine(postgres)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("""UPDATE integration_global_policies
                SET is_enabled=false, updated_by='admin', version=3 WHERE provider='facebook'"""))
            await conn.execute(text("""UPDATE subscriptions SET limit_integrations=2
                WHERE user_id=:u"""), {"u": owner})
            snapshot = text("""SELECT to_jsonb(s) - 'limit_integrations' - 'updated_at'
                               FROM subscriptions s WHERE user_id=:u""")
            before = await conn.scalar(snapshot, {"u": owner})
            await conn.run_sync(upgrade)
            assert await conn.scalar(snapshot, {"u": owner}) == before
            slots = text("SELECT limit_integrations FROM subscriptions WHERE user_id=:u")
            assert await conn.scalar(slots, {"u": owner}) == 2
            # A stale approval must abort the entire batch, including valid IDs.
            with pytest.raises(RuntimeError, match="ineligible"):
                async with conn.begin_nested():
                    await conn.run_sync(upgrade, f"{before['id']},{uuid4()}")
            assert await conn.scalar(slots, {"u": owner}) == 2
            await conn.run_sync(upgrade, before["id"])
            assert await conn.scalar(snapshot, {"u": owner}) == before
            assert await conn.scalar(slots, {"u": owner}) == 3
            await conn.execute(text("UPDATE subscriptions SET limit_integrations=1 WHERE user_id=:u"),
                               {"u": owner})
            await conn.run_sync(upgrade)
            assert await conn.scalar(slots, {"u": owner}) == 1
            assert (await conn.execute(text("""SELECT is_enabled, version FROM integration_global_policies
                                               WHERE provider='facebook'"""))).one() == (False, 3)
            await conn.rollback()
    finally:
        await engine.dispose()


async def connect_slot(session, project, actor, provider):
    from app.core.context import TenantContext
    from app.core.uow import UnitOfWork
    from app.domains.integrations.schemas import IntegrationConnect
    from app.domains.integrations.service import IntegrationService
    return await IntegrationService(UnitOfWork(session)).connect_integration(
        TenantContext(project_id=project, user_id=actor),
        IntegrationConnect(provider=provider, config={"api_key": "fixture"}))


@pytest.mark.asyncio
@pytest.mark.parametrize("same", [True, False])
async def test_slot_concurrency(store, same):
    from fastapi import HTTPException
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.execute(text("UPDATE subscriptions SET limit_integrations=1"))
    await db.commit()

    async def attempt(channel):
        async with AsyncSession(db.bind, expire_on_commit=False) as session:
            try:
                return (await connect_slot(session, p, owner, channel)).id
            except HTTPException as exc:
                assert exc.status_code == 409 and exc.detail == "integration_limit_reached"
                return None

    ids = await asyncio.wait_for(asyncio.gather(
        attempt("instagram"), attempt("instagram" if same else "facebook")), 10)
    assert ids.count(None) == (0 if same else 1)
    assert len(set(ids) - {None}) == 1
    assert await db.scalar(text("SELECT count(*) FROM integrations")) == 1


@pytest.mark.asyncio
async def test_slot_member_and_owner_scope(store, postgres, monkeypatch):
    from app.domains.integrations.admission import capacity
    from fastapi import HTTPException
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    member, second = uuid4(), uuid4()
    engine = create_async_engine(postgres)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("""INSERT INTO users
                (id,email,password_hash,role,subscription_status,subscription_tier,created_at)
                VALUES (:u,:mail,'fixture','USER','ACTIVE','FREE',now())"""),
                {"u":member,"mail":f"{member}@example.invalid"})
            await conn.execute(text("""INSERT INTO project_members(id,project_id,user_id,role,created_at)
                VALUES (gen_random_uuid(),:p,:u,'WORKER',now())"""), {"p":p,"u":member})
            await conn.execute(text("""INSERT INTO projects(id,owner_id,name,project_code,created_at)
                VALUES (:p,:u,'second',:code,now())"""), {"p":second,"u":owner,"code":second.hex})
        await db.execute(text("UPDATE subscriptions SET limit_integrations=1"))
        await db.commit()
        await db.execute(text("SELECT set_config('app.current_user_id',:m,true)"), {"m":str(member)})
        assert await db.scalar(text("SELECT count(*) FROM subscriptions")) == 0
        await connect_slot(db, p, member, "facebook")
        assert await db.scalar(text("SELECT count(*) FROM subscriptions")) == 0
        from app.api.v1 import integrations
        from app.domains.integrations.models import IntegrationStatus

        async def verified(record):
            assert not db.in_transaction()
            record.status = IntegrationStatus.CONNECTED

        monkeypatch.setattr(integrations, "_verify_and_setup_integration", verified)
        await connect_endpoint(db, p, member, "facebook", {"api_key": "fixture"})
        assert await db.scalar(text("SELECT current_setting('app.current_user_id')")) == str(member)
        assert await db.scalar(text("SELECT count(*) FROM subscriptions")) == 0
        await db.rollback()
        await db.execute(text("SELECT set_config('app.current_project_id',:p,true)"), {"p":str(second)})
        assert (await capacity(db, second))["remaining"] == 0
        with pytest.raises(HTTPException) as denied:
            await connect_slot(db, second, owner, "instagram")
        assert denied.value.status_code == 409
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,reason", [
    ("DELETE FROM subscriptions", "subscription_required"),
    ("UPDATE subscriptions SET started_at=now()-interval '7 days'", "trial_expired"),
    ("UPDATE subscriptions SET limit_integrations=0", "integration_limit_reached"),
])
async def test_slot_denials(store, sql, reason):
    from fastapi import HTTPException
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.execute(text(sql))
    await db.commit()
    with pytest.raises(HTTPException) as denied:
        await connect_slot(db, p, owner, "instagram")
    assert denied.value.detail == reason
    assert not await db.scalar(text("SELECT count(*) FROM integrations"))


@pytest.mark.asyncio
async def test_slot_deletion_and_reconnect(store):
    from app.core.context import TenantContext
    from app.core.uow import UnitOfWork
    from app.domains.integrations.service import IntegrationService
    from app.api.v1.integrations import channel_capabilities
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    ctx = TenantContext(project_id=p, user_id=owner)
    channels = ("facebook", "instagram", "whatsapp")
    saved = []
    for channel in channels:
        saved.append((await connect_slot(db, p, owner, channel)).id)
    assert (await connect_slot(db, p, owner, "facebook")).id == saved[0]
    data = await channel_capabilities(p, ctx, db)
    assert not data["integration_capacity"]["can_connect"]
    assert set(data["connectable"]) == set(channels)
    await IntegrationService(UnitOfWork(db)).delete_integration(ctx, saved[0])
    assert (await channel_capabilities(p, ctx, db))["integration_capacity"]["remaining"] == 1
    assert (await connect_slot(db, p, owner, "facebook")).id != saved[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_slot_endpoint_reload(store, failed, monkeypatch):
    from app.api.v1 import integrations
    from app.core.context import TenantContext
    from app.core.uow import UnitOfWork
    from app.domains.integrations.models import IntegrationStatus
    from app.domains.integrations.schemas import IntegrationConnect
    from app.domains.integrations.service import IntegrationService
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))

    async def verify(record):
        assert not db.in_transaction()
        record.status = IntegrationStatus.CONNECTED
        if failed:
            raise RuntimeError("fixture")

    monkeypatch.setattr(integrations, "_verify_and_setup_integration", verify)
    row = await integrations.connect_integration(
        p, IntegrationConnect(provider="instagram", config={"api_key": "fixture"}),
        TenantContext(project_id=p, user_id=owner), db, IntegrationService(UnitOfWork(db)))
    assert row.status == (IntegrationStatus.PENDING if failed else IntegrationStatus.CONNECTED)
    assert await db.scalar(text("SELECT count(*) FROM integrations")) == 1


@pytest.mark.asyncio
async def test_slot_reduction_waits_and_rechecks(store):
    from fastapi import HTTPException
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    await db.execute(text("UPDATE subscriptions SET limit_integrations=0"))
    async with AsyncSession(db.bind, expire_on_commit=False) as other:
        task = asyncio.create_task(connect_slot(other, p, owner, "instagram"))
        await asyncio.sleep(0.1)
        assert not task.done()
        await db.commit()
        with pytest.raises(HTTPException) as exc:
            await asyncio.wait_for(task, 5)
        assert exc.value.detail == "integration_limit_reached"


@pytest.mark.asyncio
async def test_slot_conflict_and_rollback(store):
    from fastapi import HTTPException
    from sqlalchemy import event
    from app.domains.integrations.models import Integration
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))

    def reject(mapper, conn, target):
        conn.execute(text("SELECT 1 / 0"))

    event.listen(Integration, "after_insert", reject)
    try:
        with pytest.raises(HTTPException) as failed:
            await connect_slot(db, p, owner, "instagram")
        assert failed.value.status_code == 503
    finally:
        event.remove(Integration, "after_insert", reject)
    assert not await db.scalar(text("SELECT count(*) FROM integrations"))
    db.add_all([Integration(project_id=p, provider="instagram", config={}, extra_data={})
                for _ in range(2)])
    await db.commit()
    with pytest.raises(HTTPException) as conflict:
        await connect_slot(db, p, owner, "instagram")
    assert conflict.value.detail == "integration_record_conflict"
    assert await db.scalar(text("SELECT count(*) FROM integrations")) == 2


@pytest.mark.asyncio
async def test_slot_simultaneous_ai_and_channels(store):
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    meter = BetaMeter(db, p, "ai_requests", "slot-test")
    async with AsyncSession(db.bind, expire_on_commit=False) as other:
        await asyncio.wait_for(asyncio.gather(
            meter.reserve(), connect_slot(other, p, owner, "facebook")), 10)
    await meter.settle("confirmed")
    entries = (await db.scalar(text("SELECT extra_data FROM subscriptions")))["quota_v1"]["ai_requests"]
    assert next(iter(entries.values()))["state"] == "confirmed"
    assert await db.scalar(text("SELECT count(*) FROM integrations")) == 1


@pytest.mark.asyncio
async def test_slot_rejects_unrelated_actor(store):
    from app.domains.integrations.admission import capacity
    from fastapi import HTTPException
    db, p = store
    await db.execute(text("SELECT set_config('app.current_user_id',:u,true)"), {"u":str(uuid4())})
    with pytest.raises(HTTPException) as failed:
        await capacity(db, p)
    assert failed.value.status_code == 503
    await db.rollback()


@pytest.mark.asyncio
async def test_slot_reader_role_lifecycle(postgres, schema):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    from sqlalchemy.exc import DBAPIError

    def rerun(conn):
        scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "alembic"))
        with Operations.context(MigrationContext.configure(conn)):
            scripts.get_revision("2026_12_15_beta_slots").module.upgrade()

    engine = create_async_engine(postgres)
    try:
        async with engine.begin() as db:
            assert await db.scalar(text("SELECT current_database()")) == postgres.rsplit("/", 1)[1]
            assert await db.scalar(text("""
                SELECT NOT (rolcanlogin OR rolsuper OR rolinherit OR rolbypassrls OR rolcreatedb
                            OR rolcreaterole OR rolreplication)
                  AND NOT pg_has_role('automio_app', oid, 'MEMBER')
                  AND NOT has_schema_privilege(oid,'public','CREATE')
                FROM pg_roles WHERE rolname='automio_slot_reader'
            """))
            assert await db.scalar(text("""
                SELECT proowner = 'automio_slot_reader'::regrole AND prosecdef
                FROM pg_proc WHERE oid = 'public.project_slot_snapshot(boolean)'::regprocedure
            """))
            # Simulate incompatible cluster state in a rolled-back savepoint only.
            for statement in ("ALTER ROLE automio_slot_reader INHERIT",
                              "GRANT automio_slot_reader TO anon"):
                with pytest.raises(DBAPIError, match="Incompatible automio_slot_reader"):
                    async with db.begin_nested():
                        await db.exec_driver_sql(statement)
                        await db.run_sync(rerun)
            assert not await db.scalar(text("SELECT pg_has_role('anon','automio_slot_reader','MEMBER')"))
    finally:
        await engine.dispose()


async def connect_endpoint(db, project, actor, provider, config):
    from app.api.v1 import integrations
    from app.core.context import TenantContext
    from app.core.uow import UnitOfWork
    from app.domains.integrations.schemas import IntegrationConnect
    from app.domains.integrations.service import IntegrationService

    return await integrations.connect_integration(
        project, IntegrationConnect(provider=provider, config=config),
        TenantContext(project_id=project, user_id=actor), db, IntegrationService(UnitOfWork(db)))


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [
    ("connect", "connect"), ("manual", "connect"), ("connect", "manual"),
    ("manual", "manual"), ("failure", "connect"), ("connect", "delete"),
    ("connect", "identical"),
])
async def test_superseded_provider_result(store, monkeypatch, first, second):
    from app.api.v1 import integrations
    from app.core.context import TenantContext
    from app.domains.integrations.models import IntegrationStatus
    from fastapi import HTTPException

    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    ctx = TenantContext(project_id=p, user_id=owner)
    previous = await connect_slot(db, p, owner, "facebook")
    mid = previous.id
    await db.rollback()
    waiting, release = asyncio.Event(), asyncio.Event()

    async def verify(record):
        if not waiting.is_set():
            waiting.set()
            await release.wait()
            record.extra_data = {"attempt": "older"}
            record.status = IntegrationStatus.ERROR
            if first == "failure":
                raise RuntimeError("older failure")
        else:
            record.extra_data = {"attempt": "latest"}
            record.status = IntegrationStatus.CONNECTED

    monkeypatch.setattr(integrations, "_verify_and_setup_integration", verify)

    async def request(session, mode, value):
        if mode == "manual":
            return await integrations.verify_integration(p, mid, ctx, session)
        if mode == "delete":
            await session.execute(text("DELETE FROM integrations WHERE id=:mid"), {"mid": mid})
            await session.commit()
            return
        return await connect_endpoint(session, p, owner, "facebook", {"api_key": value})

    async with AsyncSession(db.bind, expire_on_commit=False) as other:
        old = asyncio.create_task(request(other, first, "original"))
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            assert not other.in_transaction()
            value = "original" if second == "identical" else "replacement"
            await asyncio.wait_for(request(db, second, value), 5)
        finally:
            release.set()
        with pytest.raises(HTTPException) as stale:
            await asyncio.wait_for(old, 5)
        assert stale.value.status_code == 409
        assert stale.value.detail == "integration_verification_superseded"
    row = (await db.execute(text("SELECT status, extra_data, config FROM integrations"))).one_or_none()
    if second == "delete":
        assert row is None
    else:
        assert row.status == "CONNECTED" and row.extra_data == {"attempt": "latest"}
        if second != "manual":
            assert row.config["api_key"] == value


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,accepted", [
    ("facebook", False), ("instagram", False), ("facebook", True), ("instagram", True),
])
async def test_meta_verification_outcome(store, monkeypatch, provider, accepted):
    from unittest.mock import AsyncMock, MagicMock
    from app.services.integrations import facebook
    from app.core import security

    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    client = MagicMock()
    client.subscribe_app = AsyncMock(return_value={"success": accepted or provider == "instagram"})
    client.subscribe_instagram_account = AsyncMock(return_value={"success": accepted})
    monkeypatch.setattr(facebook, "FacebookClient", MagicMock(return_value=client))
    monkeypatch.setattr(security, "encrypt_pii", lambda value: "stub")
    saved = await connect_endpoint(db, p, owner, provider, {
        "api_key": "fixture", "page_id": "test", "instagram_business_account_id": "ig"})
    assert saved.status.value == ("connected" if accepted else "error")
    assert saved.error_message == (None if accepted else "integration_verification_failed")
    client.subscribe_app.assert_awaited_once()
    assert client.subscribe_instagram_account.await_count == int(provider == "instagram")


@pytest.mark.asyncio
async def test_gateway_pending_qr_preserved(store):
    db, p = store
    owner = await db.scalar(text("SELECT owner_id FROM projects"))
    saved = await connect_endpoint(db, p, owner, "whatsapp", {"whatsapp_provider": "baileys"})
    assert saved.status.value == "pending"
    assert saved.extra_data["session_id"] == str(saved.id)
    assert saved.extra_data["setup_method"] == "qr_code"
