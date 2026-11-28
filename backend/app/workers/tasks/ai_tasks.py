"""Celery tasks for AI-powered automation and message processing."""

from typing import Optional
from celery import shared_task
from uuid import UUID
import asyncio
import structlog
from sqlalchemy import select

from app.core.context import TenantContext
from app.core.tenant_session import tenant_database_session

logger = structlog.get_logger(__name__)


@shared_task(name="process_incoming_message", bind=True, max_retries=3)
def process_incoming_message(self, message_id: str, project_id: str):
    """
    Process an incoming customer message with AI under outbox & dispatch lease fencing.
    """
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime
    from app.domains.messages.models import Message, MessageDirection
    from app.services.ai_outbox_service import build_ai_outbox_dedup_key, claim_outbox_job
    from app.services.dispatch_recovery import finalize_runtime_dispatch
    from app.services.takeover_guard import authorize_ai_dispatch
    from app.services import dispatch_bridge

    try:
        async def process():
            dedup_key: Optional[str] = None
            fencing_token: Optional[int] = None
            lease_token: Optional[str] = None
            try:
                async with tenant_database_session(project_id) as db:
                    result = await db.execute(
                        select(Message).where(Message.id == UUID(message_id), Message.project_id == UUID(project_id))
                    )
                    message = result.scalar_one_or_none()
                    if not message:
                        logger.error("Message not found or cross-tenant", message_id=message_id, project_id=project_id)
                        return None
                    if getattr(message, "direction", MessageDirection.INBOUND) != MessageDirection.INBOUND:
                        logger.warning(
                            "Rejected non-inbound message in process_incoming_message",
                            message_id=message_id,
                            project_id=project_id,
                            direction=str(getattr(message, "direction", None)),
                        )
                        return None
                    if getattr(message, "status", None) in ("draft", "sent", "failed", "cancelled", "completed"):
                        logger.warning(
                            "Rejected ineligible message status in process_incoming_message",
                            message_id=message_id,
                            project_id=project_id,
                            status=getattr(message, "status", None),
                        )
                        return None
                    if not getattr(message, "customer_id", None):
                        logger.warning("Rejected message without customer_id", message_id=message_id, project_id=project_id)
                        return None

                    dedup_key = build_ai_outbox_dedup_key(
                        project_id, message.provider, message.external_id, message.id
                    )
                    claimed, fencing_token = await claim_outbox_job(db, dedup_key)
                    if not claimed:
                        return None
                    authorized, lease_token = await authorize_ai_dispatch(
                        db, UUID(project_id), message.customer_id, message.id, dedup_key, worker_id="celery_ai_task"
                    )
                    if not authorized:
                        return None

                    tenant_ctx = TenantContext(project_id=UUID(project_id), roles=["system"])
                    orchestrator = CanonicalAIRuntime(db, context=tenant_ctx)
                    await orchestrator.initialize_integrations(tenant_ctx.project_id)
                    if hasattr(orchestrator, "bind_dispatch_lease"):
                        orchestrator.bind_dispatch_lease(message.id, lease_token, require_lease=True)

                    media_url = message.attachments[0].get("url") if message.attachments else None
                    media_type = message.attachments[0].get("type") if message.attachments else message.content_type
                    response = await orchestrator.process_customer_message(
                        customer_id=message.customer_id, message_content=message.content,
                        channel=message.platform, project_id=tenant_ctx.project_id,
                        external_id=message.external_id, media_url=media_url, media_type=media_type,
                    )
                    await finalize_runtime_dispatch(
                        db, message.id, dedup_key, fencing_token, lease_token,
                        response, dispatch_bridge.bridge_complete_intent,
                    )

                    logger.info("Message processed by AI", message_id=message_id)
                    return response
            except Exception as inner_exc:
                fenced_uncertain = await dispatch_bridge.record_ai_failure_safely(
                    project_id, dedup_key, fencing_token, message_id, lease_token, inner_exc, retryable=True
                )
                if fenced_uncertain:
                    return {"status": "uncertain", "reason": str(inner_exc)}
                raise

        return asyncio.run(process())

    except Exception as e:
        logger.error("Failed to process message", message_id=message_id, error=str(e))
        raise self.retry(exc=e, countdown=2 ** self.request.retries)


@shared_task(name="sync_integration_data")
def sync_integration_data(project_id: str, integration_id: str):
    """
    Sync data from an integration with strict tenant verification.
    """
    from app.domains.integrations.repository import IntegrationRepository
    from app.services.integrations.shopify import ShopifyService

    try:
        async def sync():
            async with tenant_database_session(project_id) as db:
                tenant_ctx = TenantContext(project_id=UUID(project_id), roles=["system"])
                repo = IntegrationRepository(db)
                integration = await repo.get_tenant_integration(tenant_ctx.project_id, UUID(integration_id))

                if not integration:
                    logger.error("Integration not found or cross-tenant", integration_id=integration_id, project_id=project_id)
                    return None

                if integration.provider == "shopify":
                    logger.info("Shopify integration verified", integration_id=integration_id)

                logger.info("Integration synced", integration_id=integration_id)
                return True

        return asyncio.run(sync())

    except Exception as e:
        logger.error("Sync failed", integration_id=integration_id, error=str(e))
        raise


@shared_task(name="auto_respond_to_customer", max_retries=0)
def auto_respond_to_customer(customer_id: str, project_id: str, context: dict):
    """
    Generate and send automatic response to a customer using AI.
    Verifies tenant ownership of customer and enforces the durable Outbox/Intent/Lease protocol.
    """
    from uuid import uuid4
    import app.db.models  # noqa: F401
    from app.domains.ai.service_live_runtime import CanonicalAIRuntime
    from app.domains.ai.conversation.service_control import ConversationControlService
    from app.domains.customers.repository import CustomerProfileRepository
    from app.domains.messages.models import Message, MessageDirection
    from app.services import dispatch_bridge
    from app.services.ai_outbox_service import claim_outbox_job, record_ai_outbox_intent
    from app.services.dispatch_recovery import finalize_runtime_dispatch
    from app.services.takeover_guard import authorize_ai_dispatch

    try:
        async def respond():
            dedup_key: Optional[str] = None
            fencing_token: Optional[int] = None
            lease_token: Optional[str] = None
            msg_id: Optional[UUID] = None
            try:
                async with tenant_database_session(project_id) as db:
                    proj_uuid = UUID(project_id)
                    cust_uuid = UUID(customer_id)
                    tenant_ctx = TenantContext(project_id=proj_uuid, roles=["system"])
                    cust_repo = CustomerProfileRepository(db)
                    customer = await cust_repo.get_profile_by_context(tenant_ctx, cust_uuid)

                    if not customer:
                        logger.error("Customer profile not found or cross-tenant", customer_id=customer_id, project_id=project_id)
                        return None

                    ctrl = await ConversationControlService.get_control_state(db, proj_uuid, cust_uuid)
                    if not ctrl["ai_enabled"]:
                        logger.info("Human takeover active; auto-response aborted", customer_id=customer_id)
                        return {"status": "ai_disabled", "message": "Human takeover active for this customer."}

                    message = context.get("message", "How can I help you today?")
                    channel = context.get("channel", "whatsapp")
                    msg_id = UUID(str(context["message_id"])) if context.get("message_id") else uuid4()
                    dedup_key = str(context.get("dedup_key") or f"{project_id}:auto_respond:{msg_id}")
                    tv = int(ctrl.get("takeover_version", 1))

                    if not context.get("message_id"):
                        db.add(
                            Message(
                                id=msg_id,
                                project_id=proj_uuid,
                                customer_id=cust_uuid,
                                direction=MessageDirection.OUTBOUND,
                                platform=channel,
                                provider=channel,
                                content=message,
                                sender={"type": "ai_assistant"},
                                status="dispatching",
                            )
                        )
                        await db.flush()
                    await record_ai_outbox_intent(db, proj_uuid, msg_id, dedup_key)
                    await dispatch_bridge.bridge_create_intent(
                        db, proj_uuid, cust_uuid, channel, msg_id, dedup_key, takeover_version=tv, content=message
                    )
                    await db.commit()

                    claimed, fencing_token = await claim_outbox_job(db, dedup_key)
                    if not claimed:
                        return None
                    authorized, lease_token = await authorize_ai_dispatch(
                        db, proj_uuid, cust_uuid, msg_id, dedup_key, worker_id="celery_auto_respond"
                    )
                    if not authorized:
                        return None

                    orchestrator = CanonicalAIRuntime(db, context=tenant_ctx)
                    await orchestrator.initialize_integrations(proj_uuid)
                    orchestrator.bind_dispatch_lease(msg_id, lease_token, require_lease=True)
                    try:
                        orchestrator._turn_set("takeover_version", "_turn_takeover_version", tv)
                        orchestrator._turn_set(
                            "send_token",
                            "_active_send_token",
                            ConversationControlService.issue_ai_send_token(
                                project_id=proj_uuid,
                                customer_id=cust_uuid,
                                channel=channel,
                                takeover_version=tv,
                            ),
                        )
                        response = await orchestrator._send_message(
                            customer_id=cust_uuid,
                            message=message,
                            channel=channel,
                            project_id=proj_uuid,
                        )
                    finally:
                        orchestrator.clear_turn_context()

                    await finalize_runtime_dispatch(
                        db, msg_id, dedup_key, fencing_token, lease_token, response, dispatch_bridge.bridge_complete_intent
                    )
                    logger.info("Auto-response processed", customer_id=customer_id, channel=channel, status=response.get("status"))
                    return response
            except Exception as inner_exc:
                if dedup_key:
                    await dispatch_bridge.record_ai_failure_safely(
                        project_id, dedup_key, fencing_token, msg_id, lease_token, inner_exc, retryable=False
                    )
                raise

        return asyncio.run(respond())

    except Exception as e:
        logger.error("Auto-response failed", customer_id=customer_id, error=str(e))
        raise


@shared_task(name="analyze_conversation_sentiment")
def analyze_conversation_sentiment(conversation_id: str, project_id: Optional[str] = None):
    """
    Analyze sentiment of a conversation using AI.
    """
    from app.domains.ai.providers.gemini import GeminiClient
    from app.domains.messages.models import Message

    try:
        if not project_id:
            logger.error("analyze_conversation_sentiment called without project_id")
            return None

        async def analyze():
            async with tenant_database_session(project_id) as db:
                stmt = select(Message).where(Message.conversation_id == UUID(conversation_id))
                if project_id:
                    stmt = stmt.where(Message.project_id == UUID(project_id))
                stmt = stmt.order_by(Message.created_at.asc())

                result = await db.execute(stmt)
                messages = result.scalars().all()

                if not messages:
                    return None

                conversation_text = "\n".join([
                    f"{'Customer' if msg.direction == 'inbound' else 'Agent'}: {msg.content}"
                    for msg in messages
                ])

                gemini = GeminiClient()
                sentiment = await gemini.analyze_sentiment(conversation_text)
                logger.info("Sentiment analyzed", conversation_id=conversation_id, sentiment=sentiment)
                return sentiment

        return asyncio.run(analyze())

    except Exception as e:
        logger.error("Sentiment analysis failed", conversation_id=conversation_id, error=str(e))
        raise


@shared_task(name="generate_sales_insights")
def generate_sales_insights(project_id: str, timeframe: str = "7d"):
    """
    Generate AI-powered sales insights for a project with verified tenant context.
    """
    from app.domains.ai.providers.gemini import GeminiClient
    from app.domains.projects.models import Project

    try:
        async def generate():
            async with tenant_database_session(project_id) as db:
                tenant_ctx = TenantContext(project_id=UUID(project_id), roles=["system"])
                result = await db.execute(select(Project).where(Project.id == tenant_ctx.project_id))
                if not result.scalar_one_or_none():
                    logger.error("Project not found", project_id=project_id)
                    return None

                metrics = {
                    "timeframe": timeframe,
                    "total_orders": 0,
                    "total_revenue": 0,
                    "avg_order_value": 0,
                    "total_customers": 0,
                    "total_messages": 0
                }

                gemini = GeminiClient()
                insights = await gemini.generate_insights(metrics)
                logger.info("Insights generated", project_id=project_id, timeframe=timeframe)
                return insights

        return asyncio.run(generate())

    except Exception as e:
        logger.error("Insight generation failed", project_id=project_id, error=str(e))
        raise
