"""
Conversation Control Service.
Enforces human takeover safety, monotonic versioning, and single-use signed send tokens.
"""

import time
import hmac
import hashlib
import json
import base64
import uuid
from collections import OrderedDict
from typing import Dict, Any, Tuple, Optional
from uuid import UUID
from datetime import datetime, timezone
import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.tenant_session import TenantSession, tenant_database_session
from app.domains.customers.models import CustomerProfile

logger = structlog.get_logger(__name__)
_MAX_LOCAL_CONSUMED_TOKENS = 4096
_CONSUMED_TOKENS: "OrderedDict[str, None]" = OrderedDict()


def _mark_local_consumed(token_id: str) -> None:
    if token_id in _CONSUMED_TOKENS:
        _CONSUMED_TOKENS.move_to_end(token_id)
        return
    while len(_CONSUMED_TOKENS) >= _MAX_LOCAL_CONSUMED_TOKENS:
        _CONSUMED_TOKENS.popitem(last=False)
    _CONSUMED_TOKENS[token_id] = None


class ConversationControlService:
    """Manages takeover state and issues/validates atomic outbound send tokens."""

    TOKEN_TTL_SECONDS = 90
    _SECRET = getattr(settings, "SECRET_KEY", "automio-control-secret-key-fallback")

    @classmethod
    async def _safe_rollback(cls, session: AsyncSession) -> None:
        """Rolls back only if there are no pending uncommitted caller mutations."""
        try:
            if not (session.dirty or session.new):
                await session.rollback()
        except Exception:
            pass

    @classmethod
    def _sign_payload(cls, payload_str: str) -> str:
        secret_bytes = cls._SECRET.encode("utf-8") if isinstance(cls._SECRET, str) else cls._SECRET
        sig = hmac.new(secret_bytes, payload_str.encode("utf-8"), hashlib.sha256).hexdigest()
        return sig

    @classmethod
    async def get_control_state(
        cls,
        session: AsyncSession,
        project_id: UUID,
        customer_id: UUID
    ) -> Dict[str, Any]:
        """Fetch persistent control state and monotonic version for a customer."""
        stmt = select(CustomerProfile).where(
            CustomerProfile.id == customer_id,
            CustomerProfile.project_id == project_id
        )
        res = await session.execute(stmt)
        customer = res.scalar_one_or_none()

        if not customer:
            return {"ai_enabled": False, "takeover_version": 0, "is_takeover": True}

        extra = dict(customer.extra_data or {})
        version = int(extra.get("takeover_version", 1))
        takeover_flag = (not bool(getattr(customer, "ai_enabled", True))) or bool(extra.get("human_takeover"))
        ownership_state = extra.get("ownership_state") or ("HUMAN_ACTIVE" if takeover_flag else "AI_ACTIVE")

        return {
            "ai_enabled": not takeover_flag,
            "takeover_version": version,
            "is_takeover": takeover_flag,
            "ownership_state": ownership_state,
            "assigned_agent_id": extra.get("assigned_agent_id"),
            "assigned_agent_name": extra.get("assigned_agent_name"),
            "takeover_at": extra.get("last_takeover_at"),
            "takeover_reason": extra.get("takeover_reason"),
            "customer_id": str(customer.id),
        }

    @classmethod
    def issue_ai_send_token(
        cls, project_id: UUID, customer_id: UUID, channel: str, takeover_version: int, ttl_seconds: Optional[int] = None
    ) -> str:
        """Issue a cryptographically signed send token binding version and timestamp."""
        ttl = ttl_seconds or cls.TOKEN_TTL_SECONDS
        exp = int(time.time()) + ttl
        raw_payload = {
            "token_id": str(uuid.uuid4()),
            "nonce": str(uuid.uuid4()),
            "project_id": str(project_id),
            "customer_id": str(customer_id),
            "channel": channel,
            "takeover_version": int(takeover_version),
            "exp": exp,
        }
        sig = cls._sign_payload(json.dumps(raw_payload, sort_keys=True))
        envelope = {"p": raw_payload, "s": sig}
        return base64.urlsafe_b64encode(json.dumps(envelope).encode("utf-8")).decode("utf-8")

    @classmethod
    async def record_human_takeover(
        cls,
        session: AsyncSession,
        project_id: UUID,
        customer_id: UUID,
        disable_ai: bool = True,
        reason: Optional[str] = None,
        actor_user_id: Optional[UUID] = None,
        actor_name: Optional[str] = None,
        target_state: Optional[str] = None,
        preserve_ownership: bool = False,
    ) -> int:
        """Atomically transition conversation control and increment takeover version."""
        stmt = select(CustomerProfile).where(
            CustomerProfile.id == customer_id, CustomerProfile.project_id == project_id
        ).with_for_update()
        res = await session.execute(stmt)
        customer = res.scalar_one_or_none()
        if not customer:
            return 0

        extra = dict(customer.extra_data or {})
        new_version = int(extra.get("takeover_version", 1)) + 1
        now_iso = datetime.now(timezone.utc).isoformat()
        extra["takeover_version"] = new_version
        extra["last_takeover_at"] = now_iso

        if not preserve_ownership:
            prev_state = extra.get("ownership_state") or ("HUMAN_ACTIVE" if (not getattr(customer, "ai_enabled", True) or extra.get("human_takeover")) else "AI_ACTIVE")
            resolved_state = target_state or ("HUMAN_ACTIVE" if disable_ai else "AI_ACTIVE")
            extra["ownership_state"] = resolved_state
            extra["human_takeover"] = bool(disable_ai)

            if disable_ai:
                if actor_user_id:
                    extra["assigned_agent_id"] = str(actor_user_id)
                if actor_name:
                    extra["assigned_agent_name"] = actor_name
                if reason:
                    extra["takeover_reason"] = str(reason)
            else:
                extra.pop("assigned_agent_id", None)
                extra.pop("assigned_agent_name", None)
                if reason:
                    extra["takeover_reason"] = str(reason)

            audit = list(extra.get("takeover_audit") or [])
            audit.append({
                "from": prev_state,
                "to": resolved_state,
                "version": new_version,
                "actor_id": str(actor_user_id) if actor_user_id else None,
                "actor_name": actor_name,
                "reason": str(reason) if reason else None,
                "at": now_iso,
            })
            extra["takeover_audit"] = audit[-50:]
            customer.ai_enabled = not disable_ai

        customer.extra_data = extra
        await session.flush()
        logger.info(
            "Human takeover state transitioned",
            project_id=str(project_id), customer_id=str(customer_id), new_version=new_version,
            ai_enabled=customer.ai_enabled, ownership_state=extra.get("ownership_state"),
            preserve_ownership=preserve_ownership,
        )
        return new_version

    @classmethod
    async def _consume_on_session(
        cls, session: AsyncSession, payload: Dict[str, Any], token_id: str, project_id: UUID, customer_id: UUID
    ) -> Tuple[bool, str]:
        """Execute row-locked validation and single-use consumption on an isolated session."""
        try:
            stmt = select(CustomerProfile).where(
                CustomerProfile.id == customer_id, CustomerProfile.project_id == project_id
            ).with_for_update()
            res = await session.execute(stmt)
            customer = res.scalar_one_or_none()

            if not customer:
                await cls._safe_rollback(session)
                return False, "customer_not_found"

            extra = dict(customer.extra_data or {})
            if not getattr(customer, "ai_enabled", True) or bool(extra.get("human_takeover")):
                await cls._safe_rollback(session)
                return False, "human_takeover_active"
            db_version = int(extra.get("takeover_version", 1))
            token_version = int(payload.get("takeover_version", 0))

            if token_version != db_version:
                await cls._safe_rollback(session)
                return False, f"takeover_version_superseded: token={token_version} db={db_version}"

            consumed_list = list(extra.get("consumed_tokens") or [])
            if token_id in consumed_list or token_id in _CONSUMED_TOKENS:
                await cls._safe_rollback(session)
                return False, "token_already_consumed"

            try:
                async with session.begin_nested():
                    ins_sql = text(
                        "INSERT INTO ai_consumed_tokens (token_id, project_id, customer_id, channel, takeover_version, expires_at) "
                        "VALUES (:tid, :pid, :cid, :ch, :ver, :exp)"
                    )
                    await session.execute(ins_sql, {
                        "tid": token_id, "pid": project_id, "cid": customer_id,
                        "ch": payload.get("channel", "unknown"), "ver": db_version,
                        "exp": datetime.fromtimestamp(payload.get("exp", 0), tz=timezone.utc),
                    })
            except Exception as d_err:
                await cls._safe_rollback(session)
                err_str = str(d_err).lower()
                if "unique" in err_str or "duplicate" in err_str or "primary key" in err_str:
                    return False, "token_already_consumed"
                return False, f"storage_error: {err_str}"

            consumed_list.append(token_id)
            extra["consumed_tokens"] = consumed_list[-50:]
            customer.extra_data = extra
            await session.commit()

            _mark_local_consumed(token_id)
            return True, "authorized"
        except Exception as e:
            await cls._safe_rollback(session)
            logger.error("Error in token validation gate; failing closed", error=str(e))
            return False, f"authorization_error: {str(e)}"

    @classmethod
    async def validate_and_consume_token(
        cls,
        session: Optional[AsyncSession] = None,
        token_str: Optional[str] = None,
        project_id: Optional[UUID] = None,
        customer_id: Optional[UUID] = None,
        *,
        owns_session: bool = False,
    ) -> Tuple[bool, str]:
        """Revalidates control state immediately before dispatch. Fails closed on errors or mismatches."""
        if not token_str:
            return False, "missing_send_token"

        try:
            raw_bytes = base64.urlsafe_b64decode(token_str.encode("utf-8"))
            envelope = json.loads(raw_bytes.decode("utf-8"))
            payload = envelope.get("p", {})
            sig = envelope.get("s", "")

            expected_sig = cls._sign_payload(json.dumps(payload, sort_keys=True))
            if not hmac.compare_digest(sig, expected_sig):
                return False, "invalid_token_signature"
            if time.time() > payload.get("exp", 0):
                return False, "token_expired"

            token_id = payload.get("token_id")
            if not token_id or token_id in _CONSUMED_TOKENS:
                return False, "token_already_consumed"
            if payload.get("project_id") != str(project_id) or payload.get("customer_id") != str(customer_id):
                return False, "tenant_or_customer_mismatch"
        except Exception as e:
            logger.error("Error in token validation gate; failing closed", error=str(e))
            return False, f"authorization_error: {str(e)}"

        if session is None or (not owns_session and isinstance(session, (AsyncSession, TenantSession))):
            async with tenant_database_session(project_id) as dedicated_db:
                return await cls._consume_on_session(dedicated_db, payload, token_id, project_id, customer_id)
        return await cls._consume_on_session(session, payload, token_id, project_id, customer_id)
