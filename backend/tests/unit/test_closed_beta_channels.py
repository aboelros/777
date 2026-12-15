"""Closed Beta release rules. No external transport or database required."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.services import integration_policy_service as policy
from app.services import integration_control_admin_service as admin


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["telegram", "discord", "shopify", "tiktok"])
async def test_exclusion_overrides_enabled_preferences(channel, monkeypatch):
    project = uuid4()
    monkeypatch.setitem(policy._GLOBAL_STORE, channel, {"is_enabled": True})
    monkeypatch.setitem(policy._ACCOUNT_STORE, (str(project), channel), {"is_enabled": True})
    db = AsyncMock()
    assert not await policy.is_provider_globally_enabled(db, channel)
    assert (await policy.resolve_effective_policy(db, project, channel))["blocked_by"] == "release"
    for method, args, options in [
        (admin.set_global_policy, (), {"confirm": True}),
        (admin.set_account_policy, (project,), {}),
        (admin.bulk_set_account_policy, ([project],), {"confirm": True}),
    ]:
        with pytest.raises(HTTPException) as exc:
            await method(db, *args, channel, True, "reviewer", **options)
        assert exc.value.status_code == 403 and exc.value.detail["blocked_by"] == "release"
    db.execute.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["facebook", "instagram", "whatsapp", "wa_gateway", "whatsapp_cloud", "whatsapp_baileys"])
async def test_allowed_channels_still_require_account_policy(channel, monkeypatch):
    p = uuid4()
    assert policy.release_allows(channel)
    key = policy.normalize_provider(channel)
    monkeypatch.setitem(policy._GLOBAL_STORE, key, {"is_enabled": True})
    monkeypatch.setitem(policy._ACCOUNT_STORE, (str(p), key), {"is_enabled": False})
    assert not await policy.is_integration_enabled(None, p, channel)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["process_message", "handle_order_inquiry"])
async def test_legacy_chat_stops_before_bot(method, monkeypatch):
    from app.api.v1 import chat_bot
    monkeypatch.setattr(chat_bot, "verify_project_access", AsyncMock())
    factory = MagicMock()
    monkeypatch.setattr(chat_bot, "get_chat_bot", factory)
    with pytest.raises(HTTPException) as exc:
        await getattr(chat_bot, method)(uuid4(), SimpleNamespace(channel="tiktok"), str(uuid4()), AsyncMock())
    assert exc.value.status_code == 403
    factory.assert_not_called()


@pytest.mark.asyncio
async def test_missing_policy_storage_denies_new_work():
    db = SimpleNamespace(execute=AsyncMock(side_effect=RuntimeError("relation does not exist")))
    assert not await policy.is_provider_globally_enabled(db, "instagram")
    assert not await policy.is_integration_enabled(db, uuid4(), "instagram")


@pytest.mark.asyncio
async def test_disabled_runtime_is_terminal(monkeypatch):
    from app.domains.ai import service_live_runtime as live
    from app.services import dispatch_recovery as recovery
    runtime = live.CanonicalAIRuntime.__new__(live.CanonicalAIRuntime)
    runtime.db = AsyncMock()
    runtime._resolve_context = MagicMock(return_value=SimpleNamespace(project_id=uuid4()))
    monkeypatch.setattr(live.ConversationControlService, "get_control_state",
                        AsyncMock(return_value={"ai_enabled": True}))
    generate = AsyncMock()
    monkeypatch.setattr(live.AIOrchestrator, "process_customer_message", generate)
    result = await runtime.process_customer_message(uuid4(), "test", "tiktok")
    assert result["status"] == "integration_disabled"
    generate.assert_not_awaited()
    runtime.db.execute.assert_not_awaited()
    failed = AsyncMock()
    monkeypatch.setattr(recovery, "fail_outbox_job", failed)
    bridge = AsyncMock()
    repository = MagicMock(update_status=AsyncMock())
    monkeypatch.setattr(recovery, "DispatchIntentRepository", lambda db: repository)
    await recovery.finalize_runtime_dispatch(runtime.db, uuid4(), "job", 1, "lease", result, bridge)
    repository.update_status.assert_awaited_once()
    bridge.assert_not_awaited()
    assert failed.await_args.kwargs["retryable"] is False


@pytest.mark.asyncio
async def test_excluded_webhook_no_dispatch_or_quota(monkeypatch):
    from app.services.webhook_gateway import WebhookGateway
    db = AsyncMock()
    gateway = WebhookGateway(db, MagicMock())
    request = SimpleNamespace(body=AsyncMock(return_value=b"{}"), json=AsyncMock(return_value={}))
    monkeypatch.setattr(gateway, "_detect_platform", lambda *args: "tiktok")
    adapter = MagicMock()
    adapter.verify_signature.return_value = True
    monkeypatch.setitem(gateway.adapters, "tiktok", adapter)
    monkeypatch.setattr(gateway, "_dispatch", AsyncMock())
    with pytest.raises(HTTPException) as exc:
        await gateway.handle_inbound(request)
    assert exc.value.status_code == 403 and exc.value.detail["blocked_by"] == "release"
    adapter.verify_signature.assert_called_once()
    gateway._dispatch.assert_not_awaited()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "obj"), [
    ("meta", "page"), ("meta", "instagram"), ("meta", "whatsapp_business_account"), ("wa_gateway", None)])
async def test_supported_gateway_dispatch(monkeypatch, platform, obj):
    from app.services.webhook_gateway import WebhookGateway
    project = uuid4()
    gateway = WebhookGateway(AsyncMock(), MagicMock())
    request = SimpleNamespace(body=AsyncMock(return_value=b"{}"), json=AsyncMock(return_value={"object": obj}))
    monkeypatch.setattr(gateway, "_detect_platform", lambda *args: platform)
    adapter = MagicMock()
    event = SimpleNamespace(platform=platform, event_id="mock")
    adapter.normalize_events.return_value = [event]
    monkeypatch.setitem(gateway.adapters, platform, adapter)
    monkeypatch.setattr(gateway.resolver, "resolve_project", AsyncMock(return_value=project))
    monkeypatch.setattr(gateway, "_dispatch", AsyncMock())
    await gateway.handle_inbound(request)
    assert event.project_id == project
    gateway._dispatch.assert_awaited_once_with(event)


@pytest.mark.asyncio
async def test_instagram_link_does_not_initialize_messenger_or_tiktok(monkeypatch):
    from app.domains.ai import orchestrator
    from app.domains.integrations.repository import IntegrationRepository
    project = uuid4()
    runtime = orchestrator.AIOrchestrator.__new__(orchestrator.AIOrchestrator)
    runtime.db = AsyncMock()
    runtime.context = SimpleNamespace(project_id=project)
    runtime.integration_clients = {}
    runtime._get_integration_client = MagicMock()
    runtime._build_client_config = MagicMock(return_value={"instagram_business_account_id": "ig"})
    monkeypatch.setitem(policy._ACCOUNT_STORE, (str(project), "facebook"), {"is_enabled": False})
    rows = [SimpleNamespace(provider=p, status="connected") for p in ("tiktok", "facebook")]
    monkeypatch.setattr(IntegrationRepository, "get_project_integrations", AsyncMock(return_value=rows))
    monkeypatch.setattr(orchestrator, "InstagramClient", MagicMock())
    await runtime.initialize_integrations(project)
    runtime._get_integration_client.assert_not_called()
    assert set(runtime.integration_clients) == {"instagram"}


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [
    {"facebook"}, {"instagram"}, {"whatsapp"}, {"instagram", "whatsapp", "facebook"},
])
async def test_meta_discovery_matches_approved_channels(monkeypatch, enabled):
    from app.api.v1 import integrations as api
    ctx = SimpleNamespace(project_id=uuid4(), user_id=uuid4())
    for provider in ("facebook", "instagram", "whatsapp"):
        monkeypatch.setitem(policy._GLOBAL_STORE, provider, {"is_enabled": provider in enabled})
        monkeypatch.setitem(policy._ACCOUNT_STORE, (str(ctx.project_id), provider), {"is_enabled": True})
    monkeypatch.setattr(api, "settings", SimpleNamespace(FACEBOOK_APP_ID="local", FACEBOOK_APP_SECRET="stub"))
    monkeypatch.setattr(api.OAuthStateService, "consume_state", AsyncMock(return_value=ctx))
    oauth = MagicMock()
    oauth.exchange_code_for_token = AsyncMock(return_value={"access_token":"stub"})
    oauth.get_long_lived_token = AsyncMock(return_value={"access_token":"stub"})
    oauth.get_user_pages = AsyncMock(return_value={"data":[
        {"id":"page"}, {"id":"linked", "instagram_business_account":{"id":"ig"}}]})
    oauth.get_whatsapp_accounts = AsyncMock(return_value={"data":[{"id":"wa"}]})
    monkeypatch.setattr(api, "MetaOAuthService", MagicMock(return_value=oauth))
    payload = api.MetaCallbackRequest(code="fixture", state="fixture", redirect_uri="https://example.invalid", provider="meta")
    result = await api.handle_meta_callback(ctx.project_id, payload, ctx, AsyncMock())
    assert set(result["enabled_channels"]) == enabled
    assert oauth.get_user_pages.await_count == int(bool(enabled & {"instagram","facebook"}))
    assert oauth.get_whatsapp_accounts.await_count == int("whatsapp" in enabled)
    assert len(result["accounts"]) == (2 if "facebook" in enabled else int("instagram" in enabled))
    assert len(result["whatsapp_accounts"]) == int("whatsapp" in enabled)


@pytest.mark.asyncio
async def test_cloud_stale_send_goes_to_review_without_gateway(monkeypatch):
    from contextlib import asynccontextmanager
    from app.services import message_dispatch_protocol as protocol, whatsapp_gateway_client, emergency_stop
    from app.workers.tasks.core import process_message_queue
    p, mid = uuid4(), uuid4()
    discovery = MagicMock()
    discovery.execute = AsyncMock(side_effect=[
        MagicMock(all=lambda: []),
        MagicMock(fetchall=lambda: [(mid, p, "whatsapp", "whatsapp", "sending", "ref")]),
    ])
    integration = SimpleNamespace(config={"whatsapp_provider":"business_api"}, extra_data={"session_id":"old"})
    tenant = MagicMock(execute=AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: integration)))

    @asynccontextmanager
    async def session(project=None):
        yield tenant if project else discovery

    worker = SimpleNamespace(discovery_db=session, tenant_db=session, run_coro=lambda coro: coro)
    monkeypatch.setattr(emergency_stop, "is_emergency_stop_active", AsyncMock(return_value=False))
    monkeypatch.setattr(protocol, "atomic_claim_recovery_lease", AsyncMock(return_value=(
        "sending", 2, 1, {"dispatch_id":"ref", "identity":{"transport":"cloud"}})))
    escalate = AsyncMock(return_value=True)
    monkeypatch.setattr(protocol, "fenced_escalate_to_manual_review", escalate)
    gateway = MagicMock()
    monkeypatch.setattr(whatsapp_gateway_client, "WhatsAppGatewayClient", gateway)
    result = await process_message_queue.run.__func__(worker)
    assert result["escalated"] == 1
    assert escalate.await_args.kwargs["reason"] == "cloud_delivery_requires_review"
    gateway.assert_not_called()
