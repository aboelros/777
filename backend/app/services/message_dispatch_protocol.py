"""Atomic PostgreSQL dispatch claim, fencing, and stale-lease recovery protocol."""

from datetime import datetime, timezone
import json
import time
from typing import Any, Callable, Dict, Optional, Tuple
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings

logger = structlog.get_logger(__name__)

MAX_RECOVERY_ATTEMPTS = getattr(settings, "MAX_RECOVERY_ATTEMPTS", 5)


def build_dispatch_id(project_id: Any, message_id: Any, retry_generation: int = 0) -> str:
    """Build deterministic, stable dispatch identity (and generation-scoped retry identity)."""
    base = f"disp:{project_id}:{message_id}"
    return f"{base}:r{int(retry_generation)}" if int(retry_generation or 0) > 0 else base


async def atomic_claim_message_dispatch(
    db: AsyncSession,
    project_id: Any,
    message_id: Any,
    lease_owner: str,
    lease_seconds: int = 60,
) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
    """Atomically claim a human outbound message for dispatch using database time and monotonic fencing.

    Returns:
        (claimed, row_dict, rejection_reason)
    """
    base_dispatch_id = build_dispatch_id(project_id, message_id)
    claim_sql = text("""
        UPDATE public.messages
        SET status = 'sending',
            extra_data = jsonb_set(
                jsonb_set(
                    jsonb_set(
                        jsonb_set(
                            jsonb_set(
                                COALESCE(extra_data, '{}'::jsonb),
                                '{dispatch_id}', to_jsonb(
                                    CASE
                                        WHEN COALESCE((extra_data->>'retry_generation')::int, 0) > 0
                                        THEN CAST(:base_dispatch_id AS text) || chr(58) || 'r' || (extra_data->>'retry_generation')
                                        ELSE CAST(:base_dispatch_id AS text)
                                    END
                                )
                            ),
                            '{fencing_token}', to_jsonb(COALESCE((extra_data->>'fencing_token')::bigint, 0) + 1)
                        ),
                        '{lease_owner}', to_jsonb(CAST(:lease_owner AS text))
                    ),
                    '{lease_expires_at}', to_jsonb((NOW() + (CAST(:lease_sec AS text) || ' seconds')::interval)::text)
                ),
                '{attempts}', to_jsonb(COALESCE((extra_data->>'attempts')::int, 0) + 1)
            )
        WHERE id = CAST(:mid AS uuid)
          AND project_id = CAST(:pid AS uuid)
          AND direction = 'OUTBOUND'
          AND (
              (
                  (sender->>'type') = 'human'
                  AND COALESCE(sender->>'user_id', '') <> ''
              )
              OR (
                  (sender->>'type') = 'ai_assistant'
                  AND COALESCE(sender->>'source', '') = 'smart_tracker'
                  AND COALESCE(sender->>'rule_id', '') <> ''
              )
          )
          -- Only recovery can requeue an expired send after resolving its outcome.
          AND status = 'queued'
        RETURNING id, project_id, platform, provider, content, recipient, extra_data,
                  (extra_data->>'fencing_token')::bigint AS fencing_token,
                  (extra_data->>'dispatch_id') AS dispatch_id,
                  (EXTRACT(EPOCH FROM (extra_data->>'lease_expires_at')::timestamptz) * 1000)::bigint AS lease_expires_at_ms;
    """)

    res = await db.execute(
        claim_sql,
        {
            "mid": str(message_id),
            "pid": str(project_id),
            "base_dispatch_id": base_dispatch_id,
            "lease_owner": lease_owner,
            "lease_sec": str(int(lease_seconds)),
        },
    )
    row = res.fetchone()
    if row is not None:
        from app.services.integration_policy_service import normalize_provider, resolve_effective_policy
        from app.services.beta_quota import QuotaDenied
        from app.services.subscription_service import SubscriptionService
        rejection = None
        try:
            platform, provider = row[2], row[3]
            channel = normalize_provider(platform or provider)
            if not channel or (provider != "meta" and normalize_provider(provider) != channel):
                rejection = "integration_disabled"
            else:
                policy = await resolve_effective_policy(db, project_id, channel, admission=True)
                if policy["blocked_by"] == "policy_store_error":
                    raise RuntimeError("Dispatch policy unavailable")
                if not policy["effective_enabled"]:
                    rejection = "integration_disabled"
            if rejection is None:
                await SubscriptionService(db).dispatch_quota(project_id, message_id)
        except QuotaDenied as exc:
            rejection = f"quota:{exc}"
        except Exception:
            await db.rollback()
            raise
        if rejection:
            # Commit the terminal disposition with the claim. Preserve any earlier hold.
            from sqlalchemy import update
            from app.domains.messages.models import Message
            review = rejection in {"quota:uncertain", "quota:reserved", "quota:confirmed"} or (row[6] or {}).get("attempts", 1) > 1
            rejected = await db.execute(
                update(Message.__table__).where(
                    Message.id == row[0], Message.project_id == row[1],
                    Message.status == "sending", Message.extra_data["fencing_token"].astext == str(row[7]),
                ).values(status="manual_review" if review else "failed", error_message=rejection)
            )
            if rejected.rowcount != 1:
                await db.rollback()
                raise RuntimeError("Rejection lost the dispatch claim")
            await db.commit()
            return False, None, rejection
        await db.commit()
        claimed = {
            "id": row[0],
            "project_id": row[1],
            "platform": row[2],
            "provider": row[3],
            "content": row[4],
            "recipient": row[5] or {},
            "extra_data": row[6] or {},
            "fencing_token": int(row[7]),
            "dispatch_id": str(row[8]) if len(row) > 8 and row[8] else base_dispatch_id,
            "lease_expires_at_ms": int(row[9]) if len(row) > 9 and row[9] is not None else 0,
        }
        return True, claimed, None

    # Diagnose why claim did not match
    diag_sql = text("""
        SELECT status, direction, sender, extra_data
        FROM public.messages
        WHERE id = CAST(:mid AS uuid)
          AND project_id = CAST(:pid AS uuid);
    """)
    diag_res = await db.execute(diag_sql, {"mid": str(message_id), "pid": str(project_id)})
    diag_row = diag_res.fetchone()
    if diag_row is None:
        return False, None, "not_found"

    status_val, direction_val, sender_val, _ = diag_row
    if status_val == "sent":
        return False, None, "already_sent"

    sender_meta = sender_val if isinstance(sender_val, dict) else {}
    sender_type = str(sender_meta.get("type") or "").strip().lower()
    is_authorized_human = sender_type == "human" and bool(sender_meta.get("user_id"))
    is_authorized_smart_tracker = (
        sender_type == "ai_assistant"
        and str(sender_meta.get("source") or "").strip() == "smart_tracker"
        and bool(sender_meta.get("rule_id"))
    )
    if (
        (not is_authorized_human and not is_authorized_smart_tracker)
        or str(direction_val).lower() != "outbound"
    ):
        if status_val == "queued":
            await db.execute(
                text("""
                    UPDATE public.messages
                    SET status = 'failed', error_message = 'durable_dispatch_authorization_required'
                    WHERE id = CAST(:mid AS uuid) AND project_id = CAST(:pid AS uuid) AND status = 'queued';
                """),
                {"mid": str(message_id), "pid": str(project_id)},
            )
            await db.commit()
        return False, None, "durable_dispatch_authorization_required"

    if status_val == "manual_review":
        return False, None, "manual_review_required"

    if status_val == "uncertain":
        return False, None, "uncertain_pending_reconciliation"

    return False, None, "concurrent_lease_active"


async def fenced_complete_message_dispatch(
    db: AsyncSession,
    project_id: Any,
    message_id: Any,
    fencing_token: int,
    external_id: Optional[str],
) -> bool:
    """Atomically mark message as sent only if caller still holds the current fencing_token."""
    patch = json.dumps({"last_dispatch_success": datetime.now(timezone.utc).isoformat()})
    stmt = text("""
        UPDATE public.messages
        SET status = 'sent',
            external_id = COALESCE(:ext_id, external_id),
            sent_at = NOW(),
            error_message = NULL,
            extra_data = COALESCE(extra_data, '{}'::jsonb) || CAST(:patch AS jsonb)
        WHERE id = CAST(:mid AS uuid)
          AND project_id = CAST(:pid AS uuid)
          AND status IN ('sending', 'uncertain')
          AND (extra_data->>'fencing_token')::bigint = :token
        RETURNING id;
    """)
    res = await db.execute(
        stmt,
        {
            "mid": str(message_id),
            "pid": str(project_id),
            "ext_id": external_id,
            "patch": patch,
            "token": int(fencing_token),
        },
    )
    row = res.fetchone()
    if row is None:
        await db.rollback()
        return False
    from app.services.subscription_service import SubscriptionService
    await SubscriptionService(db).dispatch_quota(project_id, message_id, "confirmed")
    await db.commit()
    return True


async def fenced_fail_message_dispatch(
    db: AsyncSession,
    project_id: Any,
    message_id: Any,
    fencing_token: int,
    error_message: str,
    is_uncertain: bool = False,
) -> bool:
    """Atomically mark message as failed or uncertain only if caller holds current fencing_token."""
    new_status = "uncertain" if is_uncertain else "failed"
    patch = json.dumps({"last_error": error_message, "last_error_at": datetime.now(timezone.utc).isoformat()})
    stmt = text("""
        UPDATE public.messages
        SET status = :new_status,
            error_message = :err_msg,
            extra_data = COALESCE(extra_data, '{}'::jsonb) || CAST(:patch AS jsonb)
        WHERE id = CAST(:mid AS uuid)
          AND project_id = CAST(:pid AS uuid)
          AND status IN ('sending', 'uncertain')
          AND (extra_data->>'fencing_token')::bigint = :token
        RETURNING id;
    """)
    res = await db.execute(
        stmt,
        {
            "mid": str(message_id),
            "pid": str(project_id),
            "new_status": new_status,
            "err_msg": error_message,
            "patch": patch,
            "token": int(fencing_token),
        },
    )
    row = res.fetchone()
    if row is None:
        await db.rollback()
        return False
    from app.services.subscription_service import SubscriptionService
    await SubscriptionService(db).dispatch_quota(project_id, message_id, "uncertain" if is_uncertain else "released")
    await db.commit()
    return True


async def atomic_claim_recovery_lease(
    db: AsyncSession,
    project_id: Any,
    message_id: Any,
    reason: str,
    lease_seconds: int = 60,
) -> Optional[Tuple[str, int, int, Dict[str, Any]]]:
    """Atomically claim a stale 'sending' or 'uncertain' message for reconciliation with exponential backoff."""
    stmt = text("""
        UPDATE public.messages
        SET extra_data = jsonb_set(
                jsonb_set(
                    jsonb_set(
                        jsonb_set(
                            COALESCE(extra_data, '{}'::jsonb),
                            '{fencing_token}', to_jsonb(COALESCE((extra_data->>'fencing_token')::bigint, 0) + 1)
                        ),
                        '{lease_expires_at}', to_jsonb((NOW() + (CAST(:lease_sec AS text) || ' seconds')::interval)::text)
                    ),
                    '{recovery_attempts}', to_jsonb(COALESCE((extra_data->>'recovery_attempts')::int, 0) + 1)
                ),
                '{next_recovery_at}', to_jsonb((
                    NOW() + (LEAST(3600, 60 * POWER(2, LEAST(COALESCE((extra_data->>'recovery_attempts')::int, 0), 6))) * INTERVAL '1 second')
                )::text)
            ) || jsonb_build_object(
                'last_recovery_reason', CAST(:reason AS text),
                'last_recovery_at', NOW()::text
            ),
            error_message = COALESCE(error_message, CAST(:reason AS text))
        WHERE id = CAST(:mid AS uuid)
          AND project_id = CAST(:pid AS uuid)
          AND status IN ('sending', 'uncertain')
          AND (
              (extra_data->>'lease_expires_at') IS NULL
              OR (extra_data->>'lease_expires_at')::timestamptz < NOW()
          )
          AND (
              (extra_data->>'next_recovery_at') IS NULL
              OR (extra_data->>'next_recovery_at')::timestamptz <= NOW()
          )
        RETURNING status,
                  (extra_data->>'fencing_token')::bigint AS fencing_token,
                  (extra_data->>'recovery_attempts')::int AS recovery_attempts,
                  jsonb_build_object('dispatch_id', extra_data->>'dispatch_id',
                      'identity', extra_data->'whatsapp_attempts'->(extra_data->>'dispatch_id'));
    """)
    res = await db.execute(
        stmt,
        {
            "mid": str(message_id),
            "pid": str(project_id),
            "reason": reason,
            "lease_sec": str(int(lease_seconds)),
        },
    )
    row = res.fetchone()
    if row is None:
        return None
    await db.commit()
    return str(row[0]), int(row[1]), int(row[2]), row[3]


async def fenced_escalate_to_manual_review(
    db: AsyncSession,
    project_id: Any,
    message_id: Any,
    fencing_token: int,
    reason: str,
    last_gateway_state: Optional[str] = None,
) -> bool:
    """Atomically move an unresolvable 'sending' or 'uncertain' message to non-dispatchable 'manual_review'."""
    patch = json.dumps({
        "manual_review_reason": reason,
        "manual_review_at": datetime.now(timezone.utc).isoformat(),
        "last_gateway_state": last_gateway_state,
    })
    stmt = text("""
        UPDATE public.messages
        SET status = 'manual_review',
            error_message = :reason,
            extra_data = COALESCE(extra_data, '{}'::jsonb) || CAST(:patch AS jsonb)
        WHERE id = CAST(:mid AS uuid)
          AND project_id = CAST(:pid AS uuid)
          AND status IN ('sending', 'uncertain')
          AND (extra_data->>'fencing_token')::bigint = :token
        RETURNING id;
    """)
    res = await db.execute(
        stmt,
        {
            "mid": str(message_id),
            "pid": str(project_id),
            "reason": reason,
            "patch": patch,
            "token": int(fencing_token),
        },
    )
    row = res.fetchone()
    if row is None:
        await db.rollback()
        return False
    await db.commit()
    return True


async def authorize_manual_review_retry(
    db: AsyncSession,
    project_id: Any,
    message_id: Any,
    operator_user_id: str,
    reason: str,
) -> Optional[Dict[str, Any]]:
    """Explicitly authorize a retry for a 'manual_review' message, issuing a new generation-scoped dispatch_id."""
    if not operator_user_id or not str(operator_user_id).strip():
        raise ValueError("operator_user_id is required to resolve manual_review")
    if not reason or not str(reason).strip():
        raise ValueError("resolution reason is required to resolve manual_review")

    base_dispatch_id = build_dispatch_id(project_id, message_id)
    patch = json.dumps({
        "manual_review_resolved_by": str(operator_user_id).strip(),
        "manual_review_resolved_at": datetime.now(timezone.utc).isoformat(),
        "manual_review_resolution_reason": str(reason).strip(),
    })
    stmt = text("""
        UPDATE public.messages
        SET status = 'queued',
            error_message = NULL,
            extra_data = (
                jsonb_set(
                    jsonb_set(
                        jsonb_set(
                            jsonb_set(
                                COALESCE(extra_data, '{}'::jsonb),
                                '{prior_dispatch_ids}',
                                COALESCE(extra_data->'prior_dispatch_ids', '[]'::jsonb) || to_jsonb(
                                    COALESCE(extra_data->>'dispatch_id', CAST(:base_dispatch_id AS text))
                                )
                            ),
                            '{retry_generation}', to_jsonb(COALESCE((extra_data->>'retry_generation')::int, 0) + 1)
                        ),
                        '{fencing_token}', to_jsonb(COALESCE((extra_data->>'fencing_token')::bigint, 0) + 1)
                    ),
                    '{recovery_attempts}', to_jsonb(0)
                ) - 'lease_expires_at' - 'next_recovery_at'
            ) || CAST(:patch AS jsonb)
        WHERE id = CAST(:mid AS uuid)
          AND project_id = CAST(:pid AS uuid)
          AND status = 'manual_review'
        RETURNING (extra_data->>'fencing_token')::bigint AS fencing_token,
                  (extra_data->>'retry_generation')::int AS retry_generation;
    """)
    res = await db.execute(
        stmt,
        {
            "mid": str(message_id),
            "pid": str(project_id),
            "base_dispatch_id": base_dispatch_id,
            "patch": patch,
        },
    )
    row = res.fetchone()
    if row is None:
        await db.rollback()
        return None
    await db.commit()
    new_tok = int(row[0])
    new_gen = int(row[1])
    return {
        "fencing_token": new_tok,
        "retry_generation": new_gen,
        "next_dispatch_id": build_dispatch_id(project_id, message_id, retry_generation=new_gen),
    }


async def fenced_requeue_message(
    db: AsyncSession,
    project_id: Any,
    message_id: Any,
    fencing_token: int,
    reason: str,
) -> bool:
    """Transition an expired 'sending' message back to 'queued' only if Gateway never received it."""
    patch = json.dumps({"requeued_reason": reason, "requeued_at": datetime.now(timezone.utc).isoformat()})
    stmt = text("""
        UPDATE public.messages
        SET status = 'queued',
            extra_data = COALESCE(extra_data, '{}'::jsonb) || CAST(:patch AS jsonb)
        WHERE id = CAST(:mid AS uuid)
          AND project_id = CAST(:pid AS uuid)
          AND status = 'sending'
          AND (extra_data->>'fencing_token')::bigint = :token
        RETURNING id;
    """)
    res = await db.execute(
        stmt,
        {
            "mid": str(message_id),
            "pid": str(project_id),
            "patch": patch,
            "token": int(fencing_token),
        },
    )
    row = res.fetchone()
    if row is None:
        await db.rollback()
        return False
    await db.commit()
    return True
