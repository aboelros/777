"""Offline customer conversations. No network providers or outbound transports."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.core.context import TenantContext
from app.domains.ai.orchestrator import AIOrchestrator
from app.domains.ai.sales_turn import CatalogQuery, catalog_reply, reply_language, verified_prices
from app.domains.ai.service_live_runtime import CanonicalAIRuntime
from app.domains.ai.service_persona import PersonaService
from app.domains.customers.repository import CustomerProfileRepository
from app.services.subscription_service import SubscriptionService


def user(content):
    return {"role": "user", "content": content}


def item(**kwargs):
    return {
        "product_id": "hoodie",
        "variant_id": "xl",
        "name": "Urban Hoodie",
        "sku": "HD-42",
        "variant": "Black XL",
        "price": "499.95",
        "currency": "EGP",
        "availability": "available",
        "matches_all_terms": True,
        "images": ["https://shop.invalid/hoodie.jpg"],
        **kwargs,
    }


@pytest.mark.parametrize("message", ["بكام؟", "سعره كام", "how much?", "price", "in stock?"])
def test_followup_uses_last_customer_selection(message):
    history = [user("عايز الهودي الأسود"), {"role": "assistant", "content": "مقاس كام؟"}, user("XL")]
    query = CatalogQuery.for_turn(message, history)
    assert query.quote and not query.browse
    assert query.terms == ("هودي", "اسود", "xl")


def test_latest_preference_wins_and_new_topics_reset_selection():
    history = [user("عايز الهودي الاسود XL لحد ٥٠٠ جنيه")]
    query = CatalogQuery.for_turn("طب الأحمر M؟", history)
    assert query.terms == ("هودي", "احمر", "m")
    assert query.maximum == 500 and query.currency == "EGP"
    assert CatalogQuery.for_turn("الجاكيت بكام؟", history).terms == ("جاكيت",)
    assert CatalogQuery.for_turn("الكتالوج", history).browse
    assert CatalogQuery.for_turn("A-١٢ بكام", history).terms == ("a", "12")
    assert CatalogQuery.for_turn("طب بكام؟", history + [user("الشحن")]).terms == ()


@pytest.mark.parametrize("text", ["بكام الشحن؟", "how much is delivery", "return cost", "الضمان كام سنة؟"])
def test_policies_are_not_product_quotes(text):
    query = CatalogQuery.parse(text)
    assert query.policy and not query.quote and not query.browse
    assert catalog_reply(query, [item()], "Arabic") is None


@pytest.mark.parametrize("text", ["XL", "HD-42", "٤٢", "👍", "بكام AirPods Pro 2؟"])
def test_short_replies_keep_arabic(text):
    assert reply_language(text, [user("عايز سماعات")]) == "Arabic"
    assert reply_language("in stock?", [user("عايز سماعات")]) == "English"


def test_price_grounding_checks_amount_and_currency():
    assert verified_prices("السعر ٤٩٩٫٩٥ جنيه", [item()])
    assert verified_prices("EGP 1,200.00", [item(price="1200.00")])
    assert not verified_prices("EGP 499.95 and $499.95", [item()])
    assert not verified_prices("هتدفع ٢٠٠ جنيه", [item()])
    assert not verified_prices("EGP 0", [item(price=None)])


def test_clarify_ambiguous_results_without_quoting_a_random_price():
    query = CatalogQuery.parse("hoodie price?")
    answer = catalog_reply(query, [item(), item(variant="White M")], "English")
    assert "Black XL" in answer and "White M" in answer and "499" not in answer
    assert "أنهي منتج" in catalog_reply(CatalogQuery.parse("بكام"), [], "Arabic")
    assert "unconfirmed" in catalog_reply(query, [item(availability="unknown", price=None)], "English")
    assert "خلص" in catalog_reply(query, [item(availability="sold_out")], "Arabic")


@pytest.fixture
def live(monkeypatch):
    """Use the production entrypoint with an offline provider and intercepted dispatch."""
    project = SimpleNamespace(
        id=uuid4(),
        owner_id=uuid4(),
        name="Shop",
        settings={},
        personality_prompt="Hello {store_name}",
        bot_name="Default",
        bot_tone="Friendly",
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: project))
    runtime = object.__new__(CanonicalAIRuntime)
    runtime.db = db
    runtime.context = TenantContext(project_id=project.id, user_id=project.owner_id, roles=["owner"])
    runtime.clear_turn_context()
    runtime.gemini = SimpleNamespace(api_keys=["offline"], generate_response=AsyncMock())
    runtime.openrouter = SimpleNamespace(is_configured=False)
    runtime._get_instructions_context = AsyncMock(return_value="")
    runtime._get_product_catalog = AsyncMock(return_value=[item()])
    runtime._get_knowledge_context = AsyncMock(return_value="store evidence")
    runtime._get_conversation_history = AsyncMock(return_value=[])
    runtime._send_message = AsyncMock(return_value={"status": "success"})
    runtime._send_whatsapp_media = AsyncMock(return_value={"status": "success"})
    meter = SimpleNamespace(token=None, generate=AsyncMock(return_value=(runtime.gemini, {"text": "Welcome!"})))
    monkeypatch.setattr(SubscriptionService, "meter", lambda *args: meter)
    monkeypatch.setattr(
        CustomerProfileRepository,
        "get_profile_by_context",
        AsyncMock(return_value=SimpleNamespace(ai_enabled=True)),
    )
    monkeypatch.setattr(
        "app.services.integration_policy_service.is_integration_enabled", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        "app.domains.ai.service_live_runtime.ConversationControlService.get_control_state",
        AsyncMock(return_value={"ai_enabled": True, "takeover_version": 1}),
    )
    monkeypatch.setattr(PersonaService, "get_active_persona", AsyncMock(return_value=None))
    return runtime, meter, project


@pytest.mark.asyncio
async def test_direct_lookup_skips_generation_but_respects_send_abort(live):
    runtime, meter, _ = live
    runtime._get_conversation_history.return_value = [user("عايز الهودي XL")]
    runtime._send_message.return_value = {"status": "aborted", "reason": "takeover"}
    result = await runtime.process_customer_message(uuid4(), "بكام؟", "whatsapp")
    assert result["status"] == "aborted"
    assert "499.95 EGP" in runtime._send_message.await_args.kwargs["message"]
    assert runtime._get_product_catalog.await_args.args[1].terms == ("هودي", "xl")
    meter.generate.assert_not_awaited()
    runtime._send_whatsapp_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_turn_preserves_question_and_persona_during_tool_synthesis(live):
    runtime, meter, project = live
    persona = SimpleNamespace(name="Nada", system_instructions="Be brief", personality_traits={"humor": 1})
    PersonaService.get_active_persona.return_value = persona
    runtime._get_conversation_history.return_value = [user("عايز هودي")]
    meter.generate.return_value = (
        runtime.gemini,
        {"function_calls": [{"name": "check_inventory", "parameters": {"query": "HD-42"}}]},
    )
    runtime.gemini.generate_response.return_value = {"text": "متاح بالأسود بسعر ٤٩٩٫٩٥ جنيه"}
    result = await runtime.process_customer_message(uuid4(), "وريني اختيارات الأسود", "whatsapp")
    assert result["status"] == "success", result
    second = runtime.gemini.generate_response.await_args.kwargs
    assert not second["use_functions"]
    prompt = json.loads(second["prompt"])
    assert prompt["latest_customer_message"] == "وريني اختيارات الأسود"
    assert prompt["history"] == [user("عايز هودي")]
    assert prompt["tool_results"][0]["result"]["products"][0]["sku"] == "HD-42"
    system = second["context"]["persona_detail"]
    assert "Be brief" in system and "Nada" in system and "Reply in Arabic" in system
    assert "عايز هودي" not in system and "store evidence" not in system
    assert project.bot_name == "Default" and project.personality_prompt == "Hello {store_name}"
    assert "٤٩٩٫٩٥" in result["response"]


@pytest.mark.asyncio
async def test_inventory_refresh_cannot_reintroduce_stale_or_over_budget_price(live):
    runtime, meter, _ = live
    runtime._get_product_catalog.side_effect = [[item()], [item(price="550.00")]]
    meter.generate.return_value = (
        runtime.gemini,
        {"function_calls": [{"name": "check_inventory", "parameters": {"query": "HD-42"}}]},
    )
    runtime.gemini.generate_response.return_value = {"text": "It is 499.95 EGP."}
    result = await runtime.process_customer_message(uuid4(), "show me a hoodie under 500 EGP", "whatsapp")
    second = json.loads(runtime.gemini.generate_response.await_args.kwargs["prompt"])
    assert second["live_catalog"] == [] and not second["tool_results"][0]["result"]["found"]
    assert "499" not in result["response"] and "verify" in result["response"]


@pytest.mark.asyncio
async def test_empty_second_generation_never_replays_a_guess(live):
    runtime, meter, _ = live
    meter.generate.return_value = (
        runtime.gemini,
        {"text": "Only $12", "function_calls": [{"name": "check_inventory", "parameters": {"query": "hoodie"}}]},
    )
    runtime.gemini.generate_response.return_value = {"text": "", "error": "unavailable"}
    result = await runtime.process_customer_message(uuid4(), "show me a hoodie", "whatsapp")
    assert "499.95 EGP" in result["response"] and "$12" not in result["response"]


@pytest.mark.asyncio
async def test_price_and_image_guard_on_free_text(live):
    runtime, meter, _ = live
    meter.generate.return_value = (runtime.gemini, {"text": "هودي بسعر ١٠٠ جنيه"})
    result = await runtime.process_customer_message(uuid4(), "رشحلي هودي", "whatsapp")
    assert "١٠٠" not in result["response"] and "أأكد" in result["response"]
    meter.generate.return_value = (
        runtime.gemini,
        {"text": "Here [IMAGE: https://other.invalid/photo] [IMAGE: https://shop.invalid/hoodie.jpg]"},
    )
    result = await runtime.process_customer_message(uuid4(), "show me the photo", "whatsapp")
    assert result["response"] == "Here"
    runtime._send_whatsapp_media.assert_awaited_once()
    assert runtime._send_whatsapp_media.await_args.kwargs["media_url"] == "https://shop.invalid/hoodie.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["comment", None])
async def test_unavailable_tools_cannot_execute_and_comments_do_not_load_private_history(live, kind):
    runtime, meter, _ = live
    meter.generate.return_value = (
        runtime.gemini,
        {
            "text": "Hi",
            "function_calls": [
                {"name": "create_support_ticket", "parameters": {}},
                {"name": "send_message", "parameters": {}},
            ],
        },
    )
    runtime.gemini.generate_response.return_value = {"text": "Can I help?"}
    with patch.object(AIOrchestrator, "_execute_function", AsyncMock()) as execute:
        result = await runtime.process_customer_message(uuid4(), "need help", "whatsapp", media_type=kind)
        assert result["status"] == "success", result
        execute.assert_not_awaited()
    if kind:
        runtime._get_conversation_history.assert_not_awaited()
        assert not meter.generate.await_args.kwargs["use_functions"]
    assert "create_support_ticket" not in meter.generate.await_args.kwargs["context"]["allowed_tools"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,quantity,price,accepted",
    [
        ("أكد الطلب", 2, "499.95", True),
        ("confirm order", 2, "499.95", True),
        ("yes", 2, "499.95", False),
        ("مش عايز أأكد الطلب", 2, "499.95", False),
        ("أكد الطلب", 3, "499.95", False),
        ("أكد الطلب", 2, "450.00", False),
    ],
)
async def test_checkout_requires_confirmation_and_a_matching_summary(live, message, quantity, price, accepted):
    runtime, meter, _ = live
    pid, vid = str(uuid4()), str(uuid4())
    runtime._get_product_catalog.return_value = [item(product_id=pid, variant_id=vid)]
    runtime._get_conversation_history.return_value = [
        {
            "role": "assistant",
            "content": f"Urban Hoodie (Black XL) HD-42 × ٢ — {price} EGP\nأكد الطلب؟",
        }
    ]
    runtime._create_order = AsyncMock(
        return_value={
            "status": "success",
            "external_id": "SALE-1",
            "currency": "EGP",
            "total": 999.9,
        }
    )
    meter.generate.return_value = (
        runtime.gemini,
        {
            "text": "Made up total",
            "function_calls": [
                {
                    "name": "create_order",
                    "parameters": {
                        "items": [{"product_id": pid, "variant_id": vid, "quantity": quantity}],
                        "shipping_address": "Fixture Street",
                        "customer_name": "Test",
                        "customer_phone": "000",
                    },
                }
            ],
        },
    )
    result = await runtime.process_customer_message(uuid4(), message, "whatsapp")
    assert result["status"] == "success", result
    assert runtime._create_order.await_count == int(accepted)
    assert ("SALE-1" in result["response"]) is accepted
    assert "Made up" not in result["response"]
    if accepted:
        assert "999.90 EGP" in result["response"]
        assert runtime._create_order.await_args.kwargs["customer_phone"] == "000"
    runtime.gemini.generate_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_provider_gets_only_the_active_channel_example(live):
    from app.domains.ai.repository import BotInstructionRepository

    runtime, meter, _ = live
    del runtime._get_instructions_context
    rule = SimpleNamespace(id=uuid4(), is_active=True, priority=10, title="Sizing",
                           active_for_topics=["sizing"], active_for_platforms=["whatsapp"],
                           instruction="Ask for style", examples=[
                               {"customer": "مش عارف مقاسي", "reply": "بتختار مقاس أنهي موديل؟"},
                               {"customer": "plus size", "reply": "other reply"},
                           ])
    with patch.object(BotInstructionRepository, "get_active_by_context", AsyncMock(return_value=[rule])):
        result = await runtime.process_customer_message(uuid4(), "مش عارف مقاسي", "whatsapp")
        assert result["status"] == "success", result
        prompt = json.loads(meter.generate.await_args.kwargs["prompt"])
        assert prompt["store_training"] == {"rules": ["Ask for style"], "example": rule.examples[0]}
        assert "other reply" not in str(prompt)
        rule.is_active = False
        await runtime.process_customer_message(uuid4(), "مش عارف مقاسي", "whatsapp")
        assert "Ask for style" not in meter.generate.await_args.kwargs["prompt"]
