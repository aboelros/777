"""
Message management and communication endpoints.
"""

from typing import List, Any, Optional, Dict
from uuid import UUID
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException, status, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_, and_, update, func, case
from sqlalchemy.orm import joinedload, selectinload
import structlog
from app.core.config import settings

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.core.context import TenantContext
from app.api.dependencies.tenant import get_tenant_context
from app.domains.messages.repository import MessageRepository
from app.domains.projects.models import Project, ProjectRole
from app.domains.messages.models import Message, MessageDirection
from app.domains.orders.models import Order
from app.domains.customers.models import CustomerProfile
from app.domains.messages.schemas import MessageSend, MessageResponse, ConversationSummary, ConversationMessage, TakeoverRequest
from app.domains.customers.schemas import CustomerProfileResponse
from app.domains.messages.service import MessageService
from app.core.uow import UnitOfWork

router = APIRouter()
logger = structlog.get_logger(__name__)

async def get_message_service(db: AsyncSession = Depends(get_db)) -> MessageService:
    return MessageService(UnitOfWork(db))


async def verify_project_access(
    project_id: UUID,
    user_id: str,
    db: AsyncSession,
    required_roles: List[ProjectRole] = None
) -> Project:
    """Helper to verify user has access to project."""
    from app.core.access_control import verify_project_access as base_verify
    return await base_verify(project_id, user_id, db, required_roles)


@router.patch("/{project_id}/customers/{profile_id}/toggle-ai")
async def toggle_customer_ai(
    project_id: UUID,
    profile_id: UUID,
    enabled: bool,
    context: TenantContext = Depends(get_tenant_context),
    service: MessageService = Depends(get_message_service)
) -> Any:
    """Enable or disable AI automation for a specific customer."""
    return await service.toggle_customer_ai(str(project_id), str(profile_id), enabled, context)


@router.post("/{project_id}/customers/{profile_id}/takeover")
async def activate_human_takeover(
    project_id: UUID,
    profile_id: UUID,
    body: Optional[TakeoverRequest] = None,
    context: TenantContext = Depends(get_tenant_context),
    service: MessageService = Depends(get_message_service),
) -> Any:
    """Atomically transition conversation ownership to human control."""
    return await service.toggle_customer_ai(
        str(project_id), str(profile_id), enabled=False, context=context, reason=body.reason if body else None
    )


@router.post("/{project_id}/customers/{profile_id}/return-to-ai")
async def return_to_ai_control(
    project_id: UUID,
    profile_id: UUID,
    body: Optional[TakeoverRequest] = None,
    context: TenantContext = Depends(get_tenant_context),
    service: MessageService = Depends(get_message_service),
) -> Any:
    """Safely return conversation ownership to AI automation."""
    return await service.toggle_customer_ai(
        str(project_id), str(profile_id), enabled=True, context=context, reason=body.reason if body else None
    )


def _sanitize_name(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    cleaned = name.strip()
    placeholders = ["Instagram User", "Facebook User", "WhatsApp User", "Unknown", "User"]
    if not cleaned or cleaned in placeholders:
        return None
    return cleaned


def _get_api_base_url(request: Request) -> str:
    """Resolve the absolute base URL for the API."""
    if settings.API_BASE_URL:
        return settings.API_BASE_URL.rstrip("/")
    # Fallback to current request URL host
    scheme = request.url.scheme
    host = request.url.netloc
    return f"{scheme}://{host}"


def _to_absolute_url(url: Optional[str], base_url: str) -> Optional[str]:
    """Convert relative storage paths to absolute URLs."""
    if not url:
        return None
    if url.startswith("http"):
        return url
    path = url.lstrip("/")
    return f"{base_url}/{path}"


def _resolve_customer_payload(msg: Message) -> Dict[str, Any]:
    if msg.direction == MessageDirection.INBOUND:
        return msg.sender or {}
    return msg.recipient or {}


def _resolve_conversation_id(msg: Message, customer_payload: Dict[str, Any]) -> str:
    # 1. Prefer linked Customer Profile ID (Gold Standard)
    if msg.customer_id:
        return str(msg.customer_id)

    # 2. Extract platform ID from payload
    # Payload usually comes from 'sender' (inbound) or 'recipient' (outbound)
    platform_id = customer_payload.get("id") or customer_payload.get("customer_id")

    candidate_fields = [
        platform_id,
        customer_payload.get("profile_id"),
        customer_payload.get("conversation_id"),
        customer_payload.get("phone"),
        customer_payload.get("email"),
        customer_payload.get("username"),
        # Fallback to order ID last to prevent splitting
        str(msg.order_id) if msg.order_id else None,
    ]

    for candidate in candidate_fields:
        if candidate:
            return str(candidate)

    # Fallback to message id to ensure uniqueness
    return f"message-{msg.id}"


from app.api.dependencies.subscription_check import check_message_limit

@router.post("/{project_id}/send", response_model=MessageResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(check_message_limit)])
async def send_message(
    project_id: UUID,
    message_data: MessageSend,
    context: TenantContext = Depends(get_tenant_context),
    service: MessageService = Depends(get_message_service)
) -> Any:
    """
    Send a message to a customer via specified provider.

    Supported providers: whatsapp, telegram, sms, instagram, facebook

    This creates a database record and queues the actual sending via background worker.
    """
    return await service.send_message(context, message_data)


@router.get("/{project_id}/inbox", response_model=List[MessageResponse])
async def get_inbox(
    project_id: UUID,
    request: Request,
    direction: Optional[str] = Query(None, description="Filter by direction: inbound or outbound"),
    provider: Optional[str] = Query(None, description="Filter by provider"),
    order_id: Optional[UUID] = Query(None, description="Filter by order ID"),
    is_read: Optional[bool] = Query(None, description="Filter by read status"),
    days: int = Query(7, description="Number of days to look back", ge=1, le=90),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Get unified inbox with messages from all channels.
    """
    from app.domains.messages.repository import MessageRepository
    repo = MessageRepository(db)

    # Fetch messages strictly scoped to the tenant context
    messages = await repo.get_inbox_messages_by_context(
        context=context,
        direction=direction,
        provider=provider,
        order_id=order_id,
        is_read=is_read,
        days=days,
        page=page,
        page_size=page_size
    )

    # Manually populate avatar_url from customer profile for MessageResponse
    base_url = _get_api_base_url(request)
    for msg in messages:
        if getattr(msg, "customer", None):
            msg.avatar_url = _to_absolute_url(msg.customer.avatar_url, base_url)

    return messages


@router.get("/{project_id}/conversations", response_model=List[ConversationSummary])
async def get_conversations(
    project_id: UUID,
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    provider: Optional[str] = Query(None, description="Filter by provider/channel"),
    days: int = Query(30, description="Number of days to look back", ge=1, le=180),
    limit: int = Query(50, description="Maximum conversations to return", ge=1, le=200),
    search: Optional[str] = Query(None, description="Search by customer name, email, phone, or message"),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Return aggregated conversation summaries for messaging inbox."""

    repo = MessageRepository(db)
    messages = await repo.get_inbox_by_context(
        context=context,
        limit=limit * 10,
        provider=provider,
        days=days
    )

    conversations: dict[str, dict[str, Any]] = {}

    # Resolve absolute URL base for avatars
    base_url = _get_api_base_url(request)
    orphan_customers = await _prefetch_orphan_customers(db, project_id, messages, include_email=True)

    for msg in messages:
        try:
            customer_payload = _resolve_customer_payload(msg)
            conversation_id = _resolve_conversation_id(msg, customer_payload)

            real_name = None
            customer_email = None
            customer_phone = None
            customer_avatar = None
            customer_profile_id = None
            overall_sentiment = None
            is_vip = False
            prof_ai_enabled: Optional[bool] = None
            prof_ownership_state = "AI_ACTIVE"
            prof_assigned_agent_id = None
            prof_assigned_agent_name = None
            prof_takeover_at = None
            prof_takeover_version = 1

            # --- HISTORICAL RECONCILIATION ---
            # If the database foreign key is missing, try a dynamic lookup
            # This 'connects' orphan historical messages to the latest database data.
            current_customer = msg.customer
            if not current_customer:
                platform_id = customer_payload.get("id") or customer_payload.get("customer_id")
                if platform_id:
                    current_customer = orphan_customers.get(str(platform_id))

            try:
                if current_customer:
                    real_name = current_customer.name
                    customer_email = current_customer.email
                    customer_phone = current_customer.phone
                    customer_avatar = current_customer.avatar_url
                    customer_profile_id = str(current_customer.id)
                    overall_sentiment = current_customer.overall_sentiment
                    is_vip = bool(current_customer.is_vip)
                    extra = dict(current_customer.extra_data or {})
                    takeover_flag = (not bool(current_customer.ai_enabled)) or bool(extra.get("human_takeover"))
                    prof_ai_enabled = not takeover_flag
                    prof_ownership_state = extra.get("ownership_state") or ("HUMAN_ACTIVE" if takeover_flag else "AI_ACTIVE")
                    prof_assigned_agent_id = extra.get("assigned_agent_id")
                    prof_assigned_agent_name = extra.get("assigned_agent_name")
                    prof_takeover_at = extra.get("last_takeover_at")
                    prof_takeover_version = int(extra.get("takeover_version", 1))
            except Exception:
                pass

            convo = conversations.get(conversation_id)
            if not convo:
                convo = {
                    "channel": msg.platform or msg.provider or "unknown",
                    "customer_name": _sanitize_name(real_name)
                    or _sanitize_name(customer_payload.get("name"))
                    or _sanitize_name(customer_payload.get("customer_name"))
                    or _sanitize_name(customer_payload.get("username")),
                    "customer_email": customer_email or customer_payload.get("email"),
                    "customer_phone": customer_phone or customer_payload.get("phone"),
                    "customer_avatar": _to_absolute_url(
                        customer_avatar
                        or customer_payload.get("avatar_url")
                        or customer_payload.get("profile_pic")
                        or customer_payload.get("profile_picture_url"),
                        base_url
                    ),
                    "customer_id": (customer_payload.get("customer_id") if customer_payload else None)
                    or customer_payload.get("id")
                    or customer_payload.get("phone")
                    or customer_payload.get("email"),
                    "order_id": str(msg.order_id) if msg.order_id else None,
                    "last_message": None,
                    "last_message_at": None,
                    "unread_count": 0,
                    "total_messages": 0,
                    "ai_messages": 0,
                    "ai_enabled": prof_ai_enabled if prof_ai_enabled is not None else True,
                    "ownership_state": prof_ownership_state,
                    "assigned_agent_id": prof_assigned_agent_id,
                    "assigned_agent_name": prof_assigned_agent_name,
                    "takeover_at": prof_takeover_at,
                    "takeover_version": prof_takeover_version,
                    "recipient": customer_payload or {},
                    "profile_id": customer_profile_id or customer_payload.get("profile_id"),
                    "overall_sentiment": overall_sentiment,
                    "is_vip": is_vip,
                }
                conversations[conversation_id] = convo

            convo["total_messages"] += 1
            if msg.ai_generated:
                convo["ai_messages"] += 1

            if msg.direction == MessageDirection.INBOUND and not msg.is_read:
                convo["unread_count"] += 1

            created_at = msg.created_at
            if created_at and (
                convo["last_message_at"] is None or created_at > convo["last_message_at"]
            ):
                convo["last_message_at"] = created_at
                convo["last_message"] = msg.content
                convo["channel"] = msg.platform or msg.provider or convo["channel"]

                sanitized_real = _sanitize_name(real_name)
                if sanitized_real:
                    convo["customer_name"] = sanitized_real
                elif not convo["customer_name"]:
                    convo["customer_name"] = (
                        _sanitize_name(customer_payload.get("name"))
                        or _sanitize_name(customer_payload.get("customer_name"))
                    )

                convo["customer_email"] = (
                    customer_email or customer_payload.get("email") or convo["customer_email"]
                )
                convo["customer_phone"] = (
                    customer_phone or customer_payload.get("phone") or convo["customer_phone"]
                )
                convo["customer_avatar"] = (
                    _to_absolute_url(customer_avatar, base_url) or convo["customer_avatar"]
                )
                convo["customer_id"] = (
                    customer_payload.get("customer_id")
                    or customer_payload.get("id")
                    or convo["customer_id"]
                )
                if msg.order_id:
                    convo["order_id"] = str(msg.order_id)

                if customer_profile_id:
                    convo["profile_id"] = customer_profile_id
                    convo["ai_enabled"] = prof_ai_enabled if prof_ai_enabled is not None else convo["ai_enabled"]
                    convo["ownership_state"] = prof_ownership_state
                    convo["assigned_agent_id"] = prof_assigned_agent_id
                    convo["assigned_agent_name"] = prof_assigned_agent_name
                    convo["takeover_at"] = prof_takeover_at
                    convo["takeover_version"] = prof_takeover_version
                elif not convo["profile_id"] and customer_payload.get("profile_id"):
                    convo["profile_id"] = customer_payload.get("profile_id")

                convo["overall_sentiment"] = (
                    overall_sentiment or convo["overall_sentiment"]
                )
                convo["is_vip"] = (
                    is_vip or convo["is_vip"]
                )
                convo["recipient"] = customer_payload or {}
        except Exception as e:
            logger.error(f"Error processing message {msg.id}: {str(e)}")
            continue

    summaries: List[ConversationSummary] = []
    search_term = search.lower() if search else None

    import traceback

    for convo_id, data in conversations.items():
        try:
            if not data["last_message_at"]:
                continue

            if search_term:
                haystack = " ".join(
                    filter(
                        None,
                        [
                            data.get("customer_name"),
                            data.get("customer_email"),
                            data.get("customer_phone"),
                            data.get("last_message"),
                        ],
                    )
                ).lower()

                if search_term not in haystack:
                    continue

            # Ensure all fields match the schema
            summary = ConversationSummary(
                id=convo_id,
                channel=data["channel"],
                customer_name=data["customer_name"],
                customer_email=data["customer_email"],
                customer_phone=data["customer_phone"],
                customer_id=data["customer_id"],
                customer_avatar=data["customer_avatar"],
                order_id=data["order_id"],
                last_message=data["last_message"],
                last_message_at=data["last_message_at"],
                unread_count=data["unread_count"],
                total_messages=data["total_messages"],
                ai_messages=data["ai_messages"],
                ai_enabled=data["ai_enabled"],
                recipient=data["recipient"] or {}, # Ensure dict
                profile_id=data["profile_id"],
                overall_sentiment=data["overall_sentiment"],
                is_vip=data["is_vip"],
                ownership_state=data.get("ownership_state", "AI_ACTIVE"),
                assigned_agent_id=data.get("assigned_agent_id"),
                assigned_agent_name=data.get("assigned_agent_name"),
                takeover_at=data.get("takeover_at"),
                takeover_version=data.get("takeover_version", 1),
            )
            summaries.append(summary)
        except Exception as e:
            logger.error(f"Error creating summary for convo {convo_id}: {str(e)}")
            traceback.print_exc()
            continue

    # Sort by last message time
    summaries.sort(key=lambda x: x.last_message_at or datetime.min, reverse=True)

    if limit:
        return summaries[:limit]
    return summaries


@router.get(
    "/{project_id}/conversations/{conversation_id}/messages",
    response_model=List[ConversationMessage],
)
async def get_conversation_messages(
    project_id: UUID,
    conversation_id: str,
    request: Request,
    provider: Optional[str] = Query(None, description="Filter by provider/channel"),
    days: int = Query(30, description="Number of days to look back", ge=1, le=180),
    limit: int = Query(200, description="Maximum messages to inspect", ge=50, le=500),
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Return messages belonging to the resolved conversation identifier."""
    repo = MessageRepository(db)
    matched: List[Message] = []
    try:
        conv_uuid = UUID(conversation_id)
        from sqlalchemy.orm import selectinload
        from datetime import timedelta
        start_date = datetime.utcnow() - timedelta(days=days)
        stmt = (
            select(Message)
            .options(selectinload(Message.customer))
            .where(
                Message.project_id == context.project_id,
                Message.customer_id == conv_uuid,
                Message.created_at >= start_date,
            )
            .order_by(Message.created_at.asc())
            .limit(limit)
        )
        res = await db.execute(stmt)
        matched = list(res.scalars().all())
    except ValueError:
        messages = await repo.get_recent_messages_by_context(
            context=context,
            provider=provider,
            days=days,
            limit=limit
        )
        for msg in messages:
            payload = _resolve_customer_payload(msg)
            if _resolve_conversation_id(msg, payload) == conversation_id:
                matched.append(msg)
        matched.sort(key=lambda item: item.created_at or datetime.min)

    # --- BATCH SENDER RECONCILIATION ---
    # For all matched messages, ensure we have the latest name/avatar from the profile DB
    # even if the message itself is an orphan.
    final_messages = []
    base_url = _get_api_base_url(request)

    # Pre-fetch profiles for orphan messages in a single batch query to avoid N+1 lookups
    orphan_customers = await _prefetch_orphan_customers(db, project_id, matched, include_email=False)

    for message in matched:
        msg_customer = message.customer
        if not msg_customer:
            c_payload = _resolve_customer_payload(message)
            p_id = c_payload.get("id") or c_payload.get("customer_id")
            if p_id:
                msg_customer = orphan_customers.get(str(p_id))

        # Build consistent sender object
        sender_info = {**(message.sender or {})}
        if msg_customer and message.direction == MessageDirection.INBOUND:
            # Override with latest DB values
            sender_info["name"] = _sanitize_name(msg_customer.name) or sender_info.get("name")
            sender_info["avatar_url"] = _to_absolute_url(
                msg_customer.avatar_url or sender_info.get("avatar_url"),
                base_url
            )
        else:
            # Still sanitize name and resolve avatar to absolute for non-inbound or no-customer cases
            if not sender_info.get("name"):
                sender_info["name"] = _sanitize_name(sender_info.get("name"))

            if sender_info.get("avatar_url"):
                sender_info["avatar_url"] = _to_absolute_url(sender_info["avatar_url"], base_url)

        final_messages.append(
            ConversationMessage(
                id=message.id,
                direction=message.direction,
                provider=message.provider,
                content=message.content,
                content_type=message.content_type,
                created_at=message.created_at,
                ai_generated=message.ai_generated,
                status=message.status,
                sender=sender_info,
                recipient=message.recipient or {},
                metadata=message.extra_data or {},
                attachments=message.attachments
            )
        )

    return final_messages


@router.get("/{project_id}/{message_id}", response_model=MessageResponse)
async def get_message(
    project_id: UUID,
    message_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    service: MessageService = Depends(get_message_service)
) -> Any:
    """
    Get a single message by ID.
    """
    return await service.get_message(context, message_id)


@router.patch("/{project_id}/{message_id}/read", response_model=MessageResponse)
async def mark_message_read(
    project_id: UUID,
    message_id: UUID,
    context: TenantContext = Depends(get_tenant_context),
    service: MessageService = Depends(get_message_service)
) -> Any:
    """
    Mark a message as read.
    """
    return await service.mark_message_read(context, message_id)


@router.get("/{project_id}/conversation/{order_id}", response_model=List[MessageResponse])
async def get_conversation(
    project_id: UUID,
    order_id: UUID,
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Get full conversation thread for an order.
    """
    # Verify order exists
    result = await db.execute(
        select(Order)
        .where(Order.id == order_id)
        .where(Order.project_id == project_id)
    )
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    # Get all messages for this order
    result = await db.execute(
        select(Message)
        .where(Message.order_id == order_id)
        .order_by(Message.created_at.asc())
    )
    messages = result.scalars().all()

    # Normalize avatar URLs
    base_url = _get_api_base_url(request)
    for msg in messages:
        if hasattr(msg, 'avatar_url') and msg.avatar_url:
            msg.avatar_url = _to_absolute_url(msg.avatar_url, base_url)
        if msg.sender and msg.sender.get("avatar_url"):
            msg.sender["avatar_url"] = _to_absolute_url(msg.sender["avatar_url"], base_url)

    return messages


async def _prefetch_orphan_customers(
    db: AsyncSession,
    project_id: UUID,
    messages: list[Message],
    include_email: bool = False,
) -> dict[str, CustomerProfile]:
    """Batch-fetch CustomerProfile records for orphan messages to avoid N+1 queries."""
    platform_ids: set[str] = set()
    for msg in messages:
        if not msg.customer:
            payload = _resolve_customer_payload(msg)
            pid = payload.get("id") or payload.get("customer_id")
            if pid:
                platform_ids.add(str(pid))

    if not platform_ids:
        return {}

    pid_list = list(platform_ids)
    filters = [
        CustomerProfile.customer_id.in_(pid_list),
        CustomerProfile.phone.in_(pid_list),
    ]
    if include_email:
        filters.append(CustomerProfile.email.in_(pid_list))

    res = await db.execute(
        select(CustomerProfile).where(
            CustomerProfile.project_id == project_id,
            or_(*filters),
        )
    )
    profiles = res.scalars().all()
    lookup: dict[str, CustomerProfile] = {}
    for prof in profiles:
        if prof.customer_id:
            lookup.setdefault(str(prof.customer_id), prof)
        if prof.phone:
            lookup.setdefault(str(prof.phone), prof)
        if include_email and prof.email:
            lookup.setdefault(str(prof.email), prof)
    return lookup


@router.get("/{project_id}/stats/summary")
async def get_message_stats(
    project_id: UUID,
    days: int = Query(30, description="Number of days to analyze", ge=1, le=365),
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Get message statistics for a project using SQL aggregation.
    """
    now = datetime.utcnow()
    start_date = now - timedelta(days=days)

    agg_stmt = (
        select(
            func.count(Message.id).label("total_messages"),
            func.coalesce(
                func.sum(case((Message.direction == MessageDirection.INBOUND, 1), else_=0)),
                0,
            ).label("inbound_count"),
            func.coalesce(
                func.sum(case((Message.direction == MessageDirection.OUTBOUND, 1), else_=0)),
                0,
            ).label("outbound_count"),
            func.coalesce(
                func.sum(case((Message.ai_generated.is_(True), 1), else_=0)),
                0,
            ).label("ai_generated_count"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                Message.is_read.is_(False),
                                Message.direction == MessageDirection.INBOUND,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("unread_count"),
            func.coalesce(func.sum(Message.ai_cost), 0).label("total_ai_cost"),
        )
        .where(Message.project_id == project_id)
        .where(Message.created_at >= start_date)
    )
    agg_row = (await db.execute(agg_stmt)).one()

    provider_stmt = (
        select(Message.provider, func.count(Message.id))
        .where(Message.project_id == project_id)
        .where(Message.created_at >= start_date)
        .group_by(Message.provider)
    )
    provider_rows = (await db.execute(provider_stmt)).all()
    messages_by_provider = {provider: count for provider, count in provider_rows}

    total_messages = int(agg_row.total_messages or 0)
    inbound_count = int(agg_row.inbound_count or 0)
    outbound_count = int(agg_row.outbound_count or 0)
    ai_generated_count = int(agg_row.ai_generated_count or 0)
    unread_count = int(agg_row.unread_count or 0)
    total_ai_cost = float(agg_row.total_ai_cost or 0.0)

    return {
        "period_days": days,
        "start_date": start_date.isoformat(),
        "end_date": now.isoformat(),
        "total_messages": total_messages,
        "inbound_messages": inbound_count,
        "outbound_messages": outbound_count,
        "ai_generated_messages": ai_generated_count,
        "unread_messages": unread_count,
        "messages_by_provider": messages_by_provider,
        "total_ai_cost": total_ai_cost,
        "automation_rate": (ai_generated_count / outbound_count * 100) if outbound_count > 0 else 0.0
    }


@router.patch("/{project_id}/conversations/{conversation_id}/read", status_code=status.HTTP_200_OK)
async def mark_conversation_read(
    project_id: UUID,
    conversation_id: str,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Mark all unread inbound messages in a conversation as read.
    """
    repo = MessageRepository(db)

    # 1. Establish ownership explicitly using real SQL schema bounds
    owns_conversation = await repo.check_conversation_ownership(context, conversation_id)
    if not owns_conversation:
        from fastapi import HTTPException
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    # 2. Perform SQL-bound mutation (no Python filtering)
    updated_count = await repo.mark_conversation_read_by_context(context, conversation_id)
    await db.commit()

    return {"count": updated_count, "status": "success"}


@router.delete("/{project_id}/conversations/{conversation_id}", status_code=status.HTTP_200_OK)
async def delete_conversation_messages(
    project_id: UUID,
    conversation_id: str,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Delete all messages belonging to a specific conversation.
    """
    from app.domains.messages.repository import MessageRepository
    repo = MessageRepository(db)

    # 1. Fetch the matched messages securely using tenant scoping in SQL
    messages = await repo.get_conversation_messages_by_context(context, conversation_id)
    
    # 2. Identify messages for external unsend
    message_ids_to_delete = []
    outbound_meta_messages = [] # Track outbound messages for unsend

    for msg in messages:
        message_ids_to_delete.append(msg.id)
        if msg.direction == MessageDirection.OUTBOUND and msg.provider == "meta" and msg.external_id:
            outbound_meta_messages.append({
                "id": msg.external_id,
                "platform": msg.platform
            })

    # 3. Attempt platform-side unsend for outbound messages
    if outbound_meta_messages:
        try:
            from app.domains.ai.orchestrator import AIOrchestrator
            orchestrator = AIOrchestrator(db)
            await orchestrator.initialize_integrations(context.project_id)

            for meta_msg in outbound_meta_messages:
                client = orchestrator.integration_clients.get(meta_msg["platform"])
                if client and hasattr(client, "unsend_message"):
                    await client.unsend_message(meta_msg["id"])
        except Exception as e:
            logger.warning("Failed to unsend some messages on platform", error=str(e))

    # 4. Perform bulk deletion securely
    count = 0
    if message_ids_to_delete:
        count = await repo.delete_messages_by_ids_and_context(context, message_ids_to_delete)
        await db.commit()

    logger.info(
        "Conversation cleared",
        project_id=str(context.project_id),
        conversation_id=conversation_id,
        deleted_count=count
    )

    return {
        "status": "success",
        "message": f"Successfully deleted {count} messages",
        "deleted_count": count
    }
@router.get("/{project_id}/customers/{profile_id}", response_model=CustomerProfileResponse)
async def get_customer_profile(
    project_id: UUID,
    profile_id: UUID,
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Return detailed customer profile for intelligence sidebar."""
    from app.domains.customers.repository import CustomerProfileRepository

    repo = CustomerProfileRepository(db)
    profile = await repo.get_profile_by_context(context, profile_id)

    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer profile not found or access denied"
        )

    # Normalize avatar_url to absolute
    if profile.avatar_url:
        base_url = _get_api_base_url(request)
        profile.avatar_url = _to_absolute_url(profile.avatar_url, base_url)

    return profile
