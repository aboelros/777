"""
Conversation Rate and Admission Limiter for Pilot Merchants.
Enforces maximum active conversations per rolling window atomically.
"""
from datetime import datetime, timezone, timedelta
from uuid import UUID
from typing import Tuple
from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession
from app.domains.customers.models import CustomerProfile


class ConversationCapService:
    """Enforces server-side rolling conversation caps per tenant."""

    MAX_PILOT_CONVERSATIONS = 100
    WINDOW_HOURS = 24

    @classmethod
    async def get_active_count(
        cls,
        session: AsyncSession,
        project_id: UUID,
        window_hours: int = WINDOW_HOURS
    ) -> int:
        """Count active conversations created within rolling window."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
        stmt = select(func.count(CustomerProfile.id)).where(
            CustomerProfile.project_id == project_id,
            CustomerProfile.created_at >= cutoff
        )
        res = await session.execute(stmt)
        return int(res.scalar() or 0)

    @classmethod
    async def check_and_admit(
        cls,
        session: AsyncSession,
        project_id: UUID,
        customer_id: UUID,
        max_limit: int = MAX_PILOT_CONVERSATIONS,
        window_hours: int = WINDOW_HOURS
    ) -> Tuple[bool, str]:
        """
        Concurrency-safe admission check. If over limit, sets customer ai_enabled=False
        and records reason, routing them safely to human inbox.
        """
        stmt = select(CustomerProfile).where(
            CustomerProfile.id == customer_id,
            CustomerProfile.project_id == project_id
        ).with_for_update()
        res = await session.execute(stmt)
        customer = res.scalar_one_or_none()
        if not customer:
            return False, "customer_not_found"

        extra = dict(customer.extra_data or {})
        if extra.get("admitted_to_pilot"):
            return bool(getattr(customer, "ai_enabled", True)), "already_admitted"

        cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
        cnt_stmt = select(func.count(CustomerProfile.id)).where(
            CustomerProfile.project_id == project_id,
            CustomerProfile.created_at >= cutoff
        )
        cnt_res = await session.execute(cnt_stmt)
        current_count = int(cnt_res.scalar() or 0)

        if current_count >= max_limit:
            customer.ai_enabled = False
            extra["cap_exceeded"] = True
            extra["takeover_reason"] = "pilot_24h_cap_exceeded"
            customer.extra_data = extra
            await session.flush()
            return False, "pilot_conversation_cap_exceeded"

        extra["admitted_to_pilot"] = True
        customer.extra_data = extra
        await session.flush()
        return True, "admitted"
