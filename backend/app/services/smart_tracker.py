"""
Smart Tracker Service.
Checks orders matching tracking rules and sends follow-ups with tenant-scoped sessions and canonical runtime.
"""
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional
from uuid import UUID
from sqlalchemy.orm import Session
from sqlalchemy import select, and_
import structlog

from app.domains.orders.models import Order
from app.domains.projects.models import Project
from app.core.tenant_session import tenant_database_session
from app.core.context import TenantContext
from app.domains.ai.service_live_runtime import CanonicalAIRuntime

logger = structlog.get_logger(__name__)


class SmartTrackerService:
    def __init__(self, db: Session):
        self.db = db

    async def run_checks(self):
        """Run all smart tracking checks."""
        from app.services.emergency_stop import is_emergency_stop_active
        if await is_emergency_stop_active():
            logger.warning("SmartTracker run_checks halted by global emergency stop")
            return

        logger.info("Running smart tracker checks")
        projects = await self._get_active_projects()
        
        for project in projects:
            try:
                rules = project.settings.get("smart_tracking", []) if project.settings else []
                if not rules:
                    continue
                    
                logger.info("Checking rules for project", project_name=project.name, rules_count=len(rules))
                for rule in rules:
                    await self._process_rule(project, rule)
            except Exception as e:
                logger.error("Error processing project rules", project_id=str(project.id), error=str(e))

    async def _get_active_projects(self) -> List[Project]:
        """Get projects with active AI subscriptions."""
        stmt = select(Project).where(Project.is_active == True)
        result = await self.db.execute(stmt)
        return result.scalars().all()

    async def _process_rule(self, project: Project, rule: Dict[str, Any]):
        from app.services.emergency_stop import is_emergency_stop_active
        if await is_emergency_stop_active():
            logger.warning(
                "SmartTracker rule processing halted by global emergency stop before DB writes",
                project_id=str(project.id),
            )
            return

        trigger_status = rule.get("trigger_status")
        delay_hours = rule.get("delay_hours", 24)
        if not trigger_status:
            return

        cutoff_time = datetime.utcnow() - timedelta(hours=delay_hours)
        window_start = cutoff_time - timedelta(hours=24) 

        async with tenant_database_session(project.id) as tdb:
            runtime = CanonicalAIRuntime(tdb, context=TenantContext(project_id=project.id, roles=["system"]))
            stmt = select(Order).where(
                Order.project_id == project.id,
                Order.status == trigger_status,
                Order.updated_at <= cutoff_time,
                Order.updated_at >= window_start
            )
            result = await tdb.execute(stmt)
            orders = result.scalars().all()

            for order in orders:
                await self._process_order_followup(project, order, rule, runtime, tdb)

    async def _process_order_followup(
        self,
        project: Project,
        order: Order,
        rule: Dict[str, Any],
        runtime: CanonicalAIRuntime,
        tdb: Any
    ):
        try:
            if not getattr(order, "customer_id", None) or getattr(order, "project_id", project.id) != project.id:
                logger.warning("Rejected SmartTracker follow-up with invalid order/customer ownership", order_id=str(order.id))
                return

            rule_id = rule.get("id", f"{rule['trigger_status']}_{rule['delay_hours']}")
            processed_rules = order.extra_data.get("processed_rules", []) if order.extra_data else []
            if rule_id in processed_rules:
                return

            from uuid import NAMESPACE_DNS, uuid5
            import asyncio
            from sqlalchemy.exc import IntegrityError
            from app.domains.ai.conversation.service_control import ConversationControlService
            from app.domains.messages.models import Message, MessageDirection
            from app.services.message_dispatch_protocol import (
                atomic_claim_message_dispatch,
                fenced_complete_message_dispatch,
                fenced_fail_message_dispatch,
            )
            from app.services.whatsapp_gateway_client import build_dispatch_auth_token

            control_state = await ConversationControlService.get_control_state(
                tdb, project.id, order.customer_id
            )
            if not control_state.get("ai_enabled", True) or control_state.get("is_takeover", False):
                logger.info(
                    "SmartTracker follow-up suppressed by active human takeover",
                    order_id=str(order.id),
                    customer_id=str(order.customer_id),
                )
                return

            channel = rule.get("channel") or order.provider
            from app.services.integration_policy_service import is_integration_enabled
            if not await is_integration_enabled(tdb, project.id, channel):
                logger.info("SmartTracker follow-up blocked by integration policy", project_id=str(project.id), channel=channel)
                return
            customer_name = order.customer.get("name", "Customer") if isinstance(order.customer, dict) else "Customer"
            items_desc = ", ".join([i.get("name", "item") for i in order.items]) if order.items else "your items"

            prompt = f"""
            You are a helpful customer service AI.
            Send a friendly follow-up message to specific customer.
            Context: Customer Name: {customer_name}, Order Status: {order.status}, Items: {items_desc}
            Goal: {rule.get('message_template', 'Check satisfaction')}
            Write short, friendly message. No placeholders.
            """

            from app.services.beta_quota import QuotaDenied
            from app.services.subscription_service import SubscriptionService
            owner_id = getattr(project, "owner_id", None)
            if not owner_id:
                logger.warning("SmartTracker follow-up has no billing owner", project_id=str(project.id))
                return
            meter = SubscriptionService(tdb).meter(
                project.id, "ai_requests", f"smart_tracker:{order.id}:{rule_id}"
            )
            try:
                ai_client, ai_response = await meter.generate(
                    runtime.gemini, runtime.openrouter, owner_id,
                    prompt=prompt, use_functions=False,
                )
            except QuotaDenied as exc:
                logger.info("SmartTracker follow-up denied by AI quota", project_id=str(project.id), reason=str(exc))
                return
            if ai_client is None:
                return
            message_text = ai_response.get("text", "").strip()
            if not message_text:
                return

            follow_up_msg_id = uuid5(NAMESPACE_DNS, f"smart:{project.id}:{order.id}:{rule_id}")
            provider_val = "meta" if channel in ["instagram", "facebook", "whatsapp"] else channel
            takeover_version = int(control_state.get("takeover_version", 1))

            # 1. Persist durable Message(status='queued') before any external dispatch
            existing_res = await tdb.execute(select(Message).where(Message.id == follow_up_msg_id))
            existing_msg = existing_res.scalar_one_or_none()
            if existing_msg is not None:
                if existing_msg.project_id != project.id or existing_msg.customer_id != order.customer_id:
                    logger.error(
                        "SmartTracker deterministic message ownership mismatch",
                        message_id=str(follow_up_msg_id),
                        project_id=str(project.id),
                    )
                    return
            else:
                new_msg = Message(
                    id=follow_up_msg_id,
                    project_id=project.id,
                    customer_id=order.customer_id,
                    order_id=order.id,
                    direction=MessageDirection.OUTBOUND,
                    platform=channel,
                    provider=provider_val,
                    content=message_text,
                    sender={"type": "ai_assistant", "source": "smart_tracker", "rule_id": str(rule_id)},
                    recipient={"customer_id": str(order.customer_id)},
                    ai_generated=True,
                    status="queued",
                    extra_data={
                        "smart_tracker_rule_id": str(rule_id),
                        "takeover_version": takeover_version,
                    },
                )
                tdb.add(new_msg)
                try:
                    await tdb.commit()
                except IntegrityError:
                    await tdb.rollback()
                    dup_res = await tdb.execute(select(Message).where(Message.id == follow_up_msg_id))
                    existing_msg = dup_res.scalar_one_or_none()
                    if existing_msg is None or existing_msg.project_id != project.id or existing_msg.customer_id != order.customer_id:
                        logger.error("SmartTracker concurrent message ownership verification failed", message_id=str(follow_up_msg_id))
                        return

            # 2. Acquire canonical atomic SQL dispatch claim & PostgreSQL lease expiry
            from app.services.emergency_stop import is_emergency_stop_active
            if await is_emergency_stop_active():
                logger.warning("SmartTracker outbound dispatch halted by global emergency stop", message_id=str(follow_up_msg_id))
                return
            if not await is_integration_enabled(tdb, project.id, channel):
                logger.info("SmartTracker outbound dispatch blocked by integration policy", project_id=str(project.id), channel=channel)
                return

            claimed, claim_data, reject_reason = await atomic_claim_message_dispatch(
                db=tdb,
                project_id=project.id,
                message_id=follow_up_msg_id,
                lease_owner=f"smart_tracker:{rule_id}",
                lease_seconds=60,
            )
            if not claimed:
                logger.info(
                    "SmartTracker dispatch claim skipped",
                    message_id=str(follow_up_msg_id),
                    reason=reject_reason,
                )
                return

            fencing_token = claim_data["fencing_token"]
            dispatch_id = claim_data["dispatch_id"]
            lease_expires_at_ms = claim_data.get("lease_expires_at_ms", 0)
            dispatch_auth = build_dispatch_auth_token(
                project_id=project.id,
                message_id=follow_up_msg_id,
                dispatch_id=dispatch_id,
                fencing_token=fencing_token,
                lease_expires_at_ms=lease_expires_at_ms,
            )
            if channel == "whatsapp" and not dispatch_auth:
                await fenced_fail_message_dispatch(
                    db=tdb,
                    project_id=project.id,
                    message_id=follow_up_msg_id,
                    fencing_token=fencing_token,
                    error_message="missing_dispatch_auth_secret",
                    is_uncertain=False,
                )
                return

            try:
                send_result = await runtime._send_message(
                    customer_id=order.customer_id,
                    message=message_text,
                    channel=channel,
                    project_id=project.id,
                    existing_message_id=follow_up_msg_id,
                    dispatch_id=dispatch_id,
                    dispatch_auth=dispatch_auth,
                    fencing_token=fencing_token,
                )
            except asyncio.CancelledError:
                await fenced_fail_message_dispatch(
                    db=tdb,
                    project_id=project.id,
                    message_id=follow_up_msg_id,
                    fencing_token=fencing_token,
                    error_message="smart_tracker_cancelled",
                    is_uncertain=True,
                )
                raise
            except Exception as send_err:
                err_str = str(send_err)
                is_uncertain = any(k in err_str.lower() for k in ("timeout", "econnreset", "socket hang up", "uncertain", "504"))
                await fenced_fail_message_dispatch(
                    db=tdb,
                    project_id=project.id,
                    message_id=follow_up_msg_id,
                    fencing_token=fencing_token,
                    error_message=err_str,
                    is_uncertain=is_uncertain,
                )
                raise
            finally:
                runtime.clear_turn_context()

            if send_result.get("status") == "success":
                ext_id = send_result.get("id")
                completed = await fenced_complete_message_dispatch(
                    db=tdb,
                    project_id=project.id,
                    message_id=follow_up_msg_id,
                    fencing_token=fencing_token,
                    external_id=ext_id,
                )
                if completed:
                    new_extra = dict(order.extra_data) if order.extra_data else {}
                    current_processed = list(new_extra.get("processed_rules", []))
                    if rule_id not in current_processed:
                        current_processed.append(rule_id)
                    new_extra["processed_rules"] = current_processed
                    order.extra_data = new_extra
                    tdb.add(order)
                    await tdb.commit()
                    logger.info("Follow-up sent successfully", order_id=str(order.id))
            else:
                err_msg = str(send_result.get("message") or send_result.get("reason") or "")
                is_uncertain = (
                    send_result.get("status") == "uncertain"
                    or any(k in err_msg.lower() for k in ("timeout", "econnreset", "socket hang up", "uncertain", "504"))
                )
                await fenced_fail_message_dispatch(
                    db=tdb,
                    project_id=project.id,
                    message_id=follow_up_msg_id,
                    fencing_token=fencing_token,
                    error_message=err_msg,
                    is_uncertain=is_uncertain,
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Failed to process order follow-up", order_id=str(order.id), error=str(e))
