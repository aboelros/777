import inspect
from typing import List, Optional, Any, Dict, TYPE_CHECKING
from uuid import UUID
from datetime import datetime
from fastapi import HTTPException, status
from sqlalchemy import select, and_, or_, func, text
from sqlalchemy.orm.attributes import set_committed_value

from app.core.tenant_session import TenantSession
from app.core.uow import UnitOfWork
from app.domains.messages.repository import MessageRepository
from app.domains.customers.repository import CustomerProfileRepository
from app.domains.messages.models import Message, MessageDirection
from app.domains.customers.models import CustomerProfile
from app.domains.messages.schemas import MessageSend, MessageResponse, ConversationSummary
from app.domains.projects.repository import ProjectRepository
from app.domains.orders.repository import OrderRepository
from app.domains.ai.service_live_runtime import CanonicalAIRuntime
from app.domains.ai.conversation.service_control import ConversationControlService

if TYPE_CHECKING:
    from app.core.context import TenantContext

import structlog
logger = structlog.get_logger(__name__)


class MessageService:
    def __init__(self, uow: UnitOfWork):
        self.uow = uow

    @staticmethod
    async def _bind_tenant_context(session: Any, project_id: UUID, user_id=None) -> None:
        """Bind transaction-local PostgreSQL tenant context (is_local=true) for RLS."""
        if user_id:
            await session.execute(text("SELECT set_config('app.current_user_id', :uid, true)"),
                                  {"uid": str(user_id)})
        if isinstance(session, TenantSession):
            await session._ensure_context()
            return
        res = session.execute(
            text("SELECT set_config('app.current_project_id', :pid, true);"),
            {"pid": str(project_id)},
        )
        if inspect.isawaitable(res):
            await res

    @staticmethod
    async def _rollback_uow(uow: Any) -> None:
        """Safely invoke UnitOfWork rollback across async sessions and mock UoWs."""
        res = uow.rollback()
        if inspect.isawaitable(res):
            await res

    async def toggle_customer_ai(
        self,
        project_id: str,
        profile_id: str,
        enabled: bool,
        context: 'TenantContext',
        reason: Optional[str] = None,
    ) -> dict:
        async with self.uow as uow:
            prof_uuid = UUID(profile_id)
            repo = CustomerProfileRepository(uow.session)

            success = await repo.toggle_ai_by_context(prof_uuid, enabled, context)
            if not success:
                raise HTTPException(status_code=404, detail="Customer not found")

            # Resolve operator display name safely within session
            from app.domains.auth.models import User
            actor_res = await uow.session.execute(select(User.name, User.email).where(User.id == context.user_id))
            actor_row = actor_res.first()
            actor_name = (actor_row.name or actor_row.email) if actor_row else None

            new_version = await ConversationControlService.record_human_takeover(
                session=uow.session,
                project_id=context.project_id,
                customer_id=prof_uuid,
                disable_ai=not enabled,
                reason=reason,
                actor_user_id=context.user_id,
                actor_name=actor_name,
                target_state="AI_ACTIVE" if enabled else "HUMAN_ACTIVE",
            )

            # Cancel pending/authorized outbox & dispatch intents when human takes over
            if not enabled:
                from sqlalchemy import update
                from app.domains.ai.dispatch.models import AIDispatchIntent, DispatchIntentStatus
                await uow.session.execute(
                    update(AIDispatchIntent)
                    .where(
                        AIDispatchIntent.project_id == context.project_id,
                        AIDispatchIntent.customer_id == prof_uuid,
                        AIDispatchIntent.status.in_([DispatchIntentStatus.PENDING.value, DispatchIntentStatus.AUTHORIZED.value]),
                    )
                    .values(status=DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED.value)
                )

            state = await ConversationControlService.get_control_state(uow.session, context.project_id, prof_uuid)
            await uow.commit()
            return {"status": "success", "takeover_version": new_version, **state}

    async def send_message(self, context: "TenantContext", message_data: MessageSend) -> Message:
        async with self.uow as uow:
            proj_uuid = context.project_id
            user_uuid = context.user_id
            await self._bind_tenant_context(uow.session, proj_uuid, user_uuid)
            from app.services.integration_policy_service import require_integration_enabled
            await require_integration_enabled(uow.session, proj_uuid, message_data.provider.value)

            if message_data.order_id:
                order_repo = OrderRepository(uow.session)
                order = await order_repo.get_by_context(message_data.order_id, context)
                if not order:
                    raise HTTPException(status_code=404, detail="Order not found")

            customer_id = None
            profile_id_str = message_data.recipient.get("profile_id")

            if profile_id_str:
                profile_repo = CustomerProfileRepository(uow.session)
                customer = await profile_repo.get_profile_by_context(context, UUID(str(profile_id_str)))
                if not customer:
                    raise HTTPException(status_code=404, detail="Customer profile not found")
                customer_id = customer.id
            else:
                target_platform_id = message_data.recipient.get("id") or message_data.recipient.get("customer_id")
                if target_platform_id:
                    cust_result = await uow.session.execute(
                        select(CustomerProfile)
                        .where(CustomerProfile.project_id == proj_uuid)
                        .where(or_(
                            CustomerProfile.customer_id == str(target_platform_id),
                            and_(
                                CustomerProfile.platform_accounts.contains({message_data.provider.value: str(target_platform_id)})
                            )
                        ))
                    )
                    customer = cust_result.scalar_one_or_none()
                    if customer:
                        customer_id = customer.id
                        message_data.recipient["id"] = target_platform_id

            # Human operator message sent: bump takeover_version without altering active ownership
            if customer_id:
                await ConversationControlService.record_human_takeover(
                    session=uow.session,
                    project_id=proj_uuid,
                    customer_id=customer_id,
                    preserve_ownership=True,
                )

            from uuid import uuid4 as _uuid4
            from app.services.message_dispatch_protocol import (
                atomic_claim_message_dispatch,
                fenced_complete_message_dispatch,
                fenced_fail_message_dispatch,
            )
            from app.services.whatsapp_gateway_client import build_dispatch_auth_token

            msg_uuid = _uuid4()

            new_message = Message(
                id=msg_uuid,
                project_id=proj_uuid,
                customer_id=customer_id,
                order_id=message_data.order_id,
                direction=MessageDirection.OUTBOUND,
                platform=message_data.provider.value,
                provider=message_data.provider.value,
                content=message_data.content,
                content_type=message_data.content_type,
                attachments=message_data.attachments,
                sender={"type": "human", "user_id": str(user_uuid) if user_uuid else "human_agent"},
                recipient=message_data.recipient,
                status="queued",
            )

            msg_repo = MessageRepository(uow.session)
            msg_repo.add(new_message)
            await uow.commit()
            await self._bind_tenant_context(uow.session, proj_uuid, user_uuid)
            await uow.session.refresh(new_message)
            # Capture scalar identity before any subsequent commit/rollback can expire new_message
            message_id = new_message.id

            from app.services.emergency_stop import is_emergency_stop_active
            if await is_emergency_stop_active():
                logger.warning("Synchronous outbound dispatch halted by global emergency stop", message_id=str(message_id))
                raise HTTPException(status_code=503, detail="Outbound dispatch halted by global emergency stop")

            claimed, claim_data, reject_reason = await atomic_claim_message_dispatch(
                db=uow.session,
                project_id=proj_uuid,
                message_id=message_id,
                lease_owner=f"sync_api:{user_uuid or 'operator'}",
                lease_seconds=60,
            )
            if not claimed:
                if reject_reason == "integration_disabled":
                    raise HTTPException(status_code=403, detail=reject_reason)
                if str(reject_reason).startswith("quota:"):
                    raise HTTPException(status_code=402, detail=reject_reason)
                logger.warning("Synchronous message claim failed", message_id=str(message_id), reason=reject_reason)
                await self._rollback_uow(uow)
                return new_message

            # atomic_claim_message_dispatch commits its transaction; rebind transaction-local RLS context
            await self._bind_tenant_context(uow.session, proj_uuid, user_uuid)

            fencing_token = claim_data["fencing_token"]
            dispatch_id = claim_data["dispatch_id"]
            lease_expires_at_ms = claim_data.get("lease_expires_at_ms", 0)
            # The claim already committed these values. An ORM flush of the stale
            # snapshot could erase evidence committed by the transport or recovery.
            set_committed_value(new_message, "status", "sending")
            set_committed_value(new_message, "extra_data", claim_data.get("extra_data", {}))

            dispatch_auth = build_dispatch_auth_token(
                project_id=proj_uuid,
                message_id=message_id,
                dispatch_id=dispatch_id,
                fencing_token=fencing_token,
                lease_expires_at_ms=lease_expires_at_ms,
            )

            send_started = False
            try:
                runtime = CanonicalAIRuntime(uow.session, context=context)
                await runtime.initialize_integrations(proj_uuid)

                send_started = True
                send_result = await runtime._send_message(
                    customer_id=customer_id,
                    message=new_message.content,
                    channel=new_message.provider,
                    project_id=proj_uuid,
                    existing_message_id=message_id,
                    dispatch_id=dispatch_id,
                    dispatch_auth=dispatch_auth,
                    fencing_token=fencing_token,
                )

                if send_result.get("status") == "success":
                    ext_id = send_result.get("id")
                    await self._bind_tenant_context(uow.session, proj_uuid, user_uuid)
                    completed = await fenced_complete_message_dispatch(
                        db=uow.session,
                        project_id=proj_uuid,
                        message_id=message_id,
                        fencing_token=fencing_token,
                        external_id=ext_id,
                    )
                    if completed:
                        new_message.status = "sent"
                        new_message.external_id = ext_id
                        new_message.sent_at = datetime.utcnow()
                    else:
                        logger.warning("Synchronous completion fenced out by newer worker", message_id=str(message_id), fencing_token=fencing_token)
                else:
                    err_msg = str(send_result.get("message") or send_result.get("reason") or "")
                    is_uncertain = (send_result.get("status") == "uncertain"
                                    or send_result.get("delivery") == "unknown"
                                    or any(k in err_msg.lower() for k in
                                           ("timeout", "econnreset", "socket hang up", "uncertain", "504")))
                    await self._bind_tenant_context(uow.session, proj_uuid, user_uuid)
                    fenced = await fenced_fail_message_dispatch(
                        db=uow.session,
                        project_id=proj_uuid,
                        message_id=message_id,
                        fencing_token=fencing_token,
                        error_message=err_msg,
                        is_uncertain=is_uncertain,
                    )
                    if fenced:
                        new_message.status = "uncertain" if is_uncertain else "failed"
                        new_message.error_message = err_msg
            except Exception as e:
                err_str = str(e)
                is_uncertain = send_started or any(k in err_str.lower() for k in ("timeout", "econnreset", "socket hang up", "uncertain", "504"))
                logger.error("Failed to send manual message", error=err_str, is_uncertain=is_uncertain)
                try:
                    await self._rollback_uow(uow)
                except Exception as rb_err:
                    logger.error(
                        "Rollback failed during send_message exception recovery; preserving original error",
                        rollback_error=str(rb_err),
                        original_error=err_str,
                    )
                    raise e from rb_err
                await self._bind_tenant_context(uow.session, proj_uuid, user_uuid)
                fenced = await fenced_fail_message_dispatch(
                    db=uow.session,
                    project_id=proj_uuid,
                    message_id=message_id,
                    fencing_token=fencing_token,
                    error_message=err_str,
                    is_uncertain=is_uncertain,
                )
                if fenced:
                    new_message.status = "uncertain" if is_uncertain else "failed"
                    new_message.error_message = err_str

            return new_message

    async def get_message(self, context: 'TenantContext', message_id: UUID) -> Message:
        async with self.uow as uow:
            repo = MessageRepository(uow.session)
            message = await repo.get_by_context(context, message_id)
            if not message:
                raise HTTPException(status_code=404, detail="Message not found")
            return message

    async def mark_message_read(self, context: 'TenantContext', message_id: UUID) -> Message:
        async with self.uow as uow:
            repo = MessageRepository(uow.session)
            message = await repo.get_by_context(context, message_id)
            if not message:
                raise HTTPException(status_code=404, detail="Message not found")

            message.is_read = True
            await uow.commit()
            return message
