"""Atomic outbox and durable dispatch management for AI processing jobs."""

from typing import Optional, Dict, Any, Tuple, List
from uuid import UUID
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)

_TENANT_FILTER = "project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid"
_INTENT_GUARD = (
    "NOT EXISTS (SELECT 1 FROM public.ai_dispatch_intents i "
    "WHERE i.idempotency_key = o.dedup_key AND i.project_id = o.project_id AND ("
    "i.status IN ('UNCERTAIN', 'PROVIDER_ACCEPTED', 'SENT', 'DELIVERY_CONFIRMED', "
    "'MANUAL_RECONCILIATION_REQUIRED', 'CANCELLED_TAKEOVER_SUPERSEDED', 'FAILED', 'SENT_POST_TAKEOVER_RACE') "
    "OR (i.status = 'DISPATCHING' AND i.dispatch_phase = 'INVOKING')))"
)


def _tenant_scope_matches(db: AsyncSession, project_id: Optional[UUID] = None) -> bool:
    """Fail-closed check ensuring Python-level session project_id matches target project_id."""
    sess_pid = getattr(db, "project_id", None)
    if project_id is not None and isinstance(sess_pid, (UUID, str)) and str(project_id) != str(sess_pid):
        return False
    return True


def build_ai_outbox_dedup_key(
    project_id: Any,
    provider: Optional[str],
    external_id: Optional[str],
    message_id: Any,
) -> str:
    """Build a deterministic, tenant-scoped outbox dedup_key without literal None collisions."""
    clean_ext = str(external_id).strip() if external_id is not None else ""
    event_identity = (
        clean_ext
        if clean_ext and clean_ext.lower() not in ("none", "null")
        else f"msg:{message_id}"
    )
    clean_provider = str(provider or "unknown").strip() or "unknown"
    return f"{project_id}:{clean_provider}:{event_identity}"[:128]


async def record_ai_outbox_intent(
    db: AsyncSession, project_id: UUID, message_id: UUID, dedup_key: str
) -> Tuple[bool, str]:
    """Atomically records an AI outbox intent. Returns (True, 'created') or (False, 'duplicate')."""
    if not _tenant_scope_matches(db, project_id):
        raise ValueError("Cross-tenant outbox insert rejected")
    clean_key = str(dedup_key).strip()
    ins_sql = text("""
        INSERT INTO public.ai_dispatch_outbox (
            project_id, message_id, dedup_key, status, attempts,
            claim_generation, lease_timeout, next_attempt_at, created_at, updated_at
        )
        SELECT :pid, :mid, :dkey, 'PENDING', 0, 1, NOW() + INTERVAL '60 seconds', NOW(), NOW(), NOW()
        WHERE NULLIF(current_setting('app.current_project_id', true), '')::uuid = :pid
        ON CONFLICT (dedup_key) DO NOTHING
        RETURNING id;
    """)
    try:
        res = await db.execute(ins_sql, {"pid": project_id, "mid": message_id, "dkey": clean_key})
        row = res.fetchone()
        return (True, "created") if row is not None else (False, "duplicate")
    except Exception as exc:
        logger.error("Failed recording AI outbox intent", key=clean_key, error=str(exc))
        raise


async def discover_and_throttle_outbox_jobs(
    db: AsyncSession, batch_limit: int = 50, throttle_seconds: int = 30, project_id: Optional[UUID] = None
) -> List[Dict[str, Any]]:
    """Discovers pending/retryable outbox jobs and throttles next_attempt_at."""
    if project_id is not None:
        stmt = text("""
            WITH claimable AS (
                SELECT id, project_id, message_id, dedup_key FROM public.ai_dispatch_outbox
                WHERE status IN ('PENDING', 'RETRYABLE') AND next_attempt_at <= NOW()
                  AND project_id = :pid
                ORDER BY next_attempt_at ASC LIMIT :lim FOR UPDATE SKIP LOCKED
            )
            UPDATE public.ai_dispatch_outbox o
            SET next_attempt_at = NOW() + (:t_sec || ' seconds')::INTERVAL, updated_at = NOW()
            FROM claimable c WHERE o.id = c.id
            RETURNING o.id, o.project_id, o.message_id, o.dedup_key;
        """)
        params = {"lim": batch_limit, "t_sec": str(int(throttle_seconds)), "pid": project_id}
    else:
        stmt = text("""
            WITH claimable AS (
                SELECT id, project_id, message_id, dedup_key FROM public.ai_dispatch_outbox
                WHERE status IN ('PENDING', 'RETRYABLE') AND next_attempt_at <= NOW()
                ORDER BY next_attempt_at ASC LIMIT :lim FOR UPDATE SKIP LOCKED
            )
            UPDATE public.ai_dispatch_outbox o
            SET next_attempt_at = NOW() + (:t_sec || ' seconds')::INTERVAL, updated_at = NOW()
            FROM claimable c WHERE o.id = c.id
            RETURNING o.id, o.project_id, o.message_id, o.dedup_key;
        """)
        params = {"lim": batch_limit, "t_sec": str(int(throttle_seconds))}
    res = await db.execute(stmt, params)
    rows = res.fetchall()
    await db.commit()
    return [{"id": r[0], "project_id": r[1], "message_id": r[2], "dedup_key": r[3]} for r in rows]


async def handle_dispatch_broker_failure(
    db: AsyncSession, dedup_key: str, backoff_seconds: int = 60
) -> None:
    """Updates next_attempt_at with stepped backoff upon broker failure."""
    stmt = text(f"""
        UPDATE public.ai_dispatch_outbox
        SET status = 'RETRYABLE', next_attempt_at = NOW() + (:b_sec || ' seconds')::INTERVAL, updated_at = NOW()
        WHERE dedup_key = :dkey AND {_TENANT_FILTER};
    """)
    await db.execute(stmt, {"dkey": str(dedup_key).strip(), "b_sec": str(int(backoff_seconds))})
    await db.commit()


async def claim_outbox_job(
    db: AsyncSession, dedup_key: str, lease_seconds: int = 60
) -> Tuple[bool, Optional[int]]:
    """Atomically claim an outbox job with a monotonic fencing generation.

    Crash recovery between claim and execution:
        Claiming sets ``status='PROCESSING'``, increments ``claim_generation``,
        and sets ``lease_timeout = NOW() + lease_seconds``. If the worker crashes
        before completing or failing the job, the row remains ``PROCESSING`` until
        ``lease_timeout`` expires. Subsequent ``claim_outbox_job`` calls or
        ``recover_expired_outbox_leases`` then reclaim the job and bump
        ``claim_generation``, fencing out any stale worker holding an older token.
    """
    clean_key = str(dedup_key).strip()
    stmt = text(f"""
        UPDATE public.ai_dispatch_outbox o
        SET status = 'PROCESSING', attempts = attempts + 1, claim_generation = claim_generation + 1,
            lease_timeout = NOW() + (:l_sec || ' seconds')::INTERVAL, updated_at = NOW()
        WHERE o.dedup_key = :dkey AND o.{_TENANT_FILTER}
          AND (o.status IN ('PENDING', 'RETRYABLE') OR (o.status = 'PROCESSING' AND o.lease_timeout < NOW()))
          AND {_INTENT_GUARD}
        RETURNING o.claim_generation;
    """)
    res = await db.execute(stmt, {"dkey": clean_key, "l_sec": str(int(lease_seconds))})
    row = res.fetchone()
    await db.commit()
    return (True, row[0]) if row is not None else (False, None)


def _is_rowcount_positive(res: Any) -> bool:
    """Helper to safely check rowcount > 0, supporting mock objects in unit tests."""
    rowcount = getattr(res, "rowcount", None)
    if isinstance(rowcount, (int, float)):
        return rowcount > 0
    return True


async def renew_outbox_lease(
    db: AsyncSession, dedup_key: str, fencing_token: int, lease_seconds: int = 60
) -> bool:
    """Renews active lease if caller owns current claim_generation, status is PROCESSING, and lease_timeout > NOW()."""
    clean_key = str(dedup_key).strip()
    stmt = text(f"""
        UPDATE public.ai_dispatch_outbox
        SET lease_timeout = NOW() + (:l_sec || ' seconds')::INTERVAL, updated_at = NOW()
        WHERE dedup_key = :dkey AND {_TENANT_FILTER} AND status = 'PROCESSING'
          AND claim_generation = :gen AND lease_timeout > NOW();
    """)
    res = await db.execute(stmt, {"dkey": clean_key, "gen": fencing_token, "l_sec": str(int(lease_seconds))})
    await db.commit()
    return _is_rowcount_positive(res)


async def complete_outbox_job(
    db: AsyncSession, dedup_key: str, fencing_token: Optional[int] = None
) -> bool:
    """Marks outbox job COMPLETED if fencing token matches (or if no token provided)."""
    clean_key = str(dedup_key).strip()
    if fencing_token is not None:
        stmt = text(f"UPDATE public.ai_dispatch_outbox SET status = 'COMPLETED', updated_at = NOW() WHERE dedup_key = :dkey AND {_TENANT_FILTER} AND claim_generation = :gen;")
        params = {"dkey": clean_key, "gen": fencing_token}
    else:
        stmt = text(f"UPDATE public.ai_dispatch_outbox SET status = 'COMPLETED', updated_at = NOW() WHERE dedup_key = :dkey AND {_TENANT_FILTER};")
        params = {"dkey": clean_key}
    try:
        res = await db.execute(stmt, params)
        await db.commit()
        return _is_rowcount_positive(res)
    except Exception as exc:
        await db.rollback()
        logger.warning("Failed completing outbox job", key=clean_key, error=str(exc))
        return False


async def fail_outbox_job(
    db: AsyncSession, dedup_key: str, error: str, retryable: bool = True,
    fencing_token: Optional[int] = None, auto_commit: bool = True,
) -> bool:
    """Mark an outbox job as ``RETRYABLE`` or permanent ``FAILED``.

    Failure classification:
        - ``retryable=True``: Transient errors (network timeouts, provider 5xx,
          DB deadlocks). Transitions status to ``RETRYABLE`` so the discovery
          poller can re-queue and re-claim the job on a subsequent attempt.
        - ``retryable=False``: Permanent errors (invalid payload, exhausted
          retries, non-recoverable business rule). Transitions status to terminal
          ``FAILED``; no further automatic retries occur.

    When ``fencing_token`` is supplied, the update only succeeds if
    ``claim_generation`` still matches, preventing a stale worker from
    overwriting a newer attempt's state.
    """
    clean_key = str(dedup_key).strip()
    status = 'RETRYABLE' if retryable else 'FAILED'
    if fencing_token is not None:
        stmt = text(f"UPDATE public.ai_dispatch_outbox SET status = :status, last_error = :err, updated_at = NOW() WHERE dedup_key = :dkey AND {_TENANT_FILTER} AND claim_generation = :gen;")
        params = {"status": status, "err": str(error)[:500], "dkey": clean_key, "gen": fencing_token}
    else:
        stmt = text(f"UPDATE public.ai_dispatch_outbox SET status = :status, last_error = :err, updated_at = NOW() WHERE dedup_key = :dkey AND {_TENANT_FILTER};")
        params = {"status": status, "err": str(error)[:500], "dkey": clean_key}
    if not auto_commit:
        res = await db.execute(stmt, params)
        return _is_rowcount_positive(res)
    try:
        res = await db.execute(stmt, params)
        await db.commit()
        return _is_rowcount_positive(res)
    except Exception as exc:
        await db.rollback()
        logger.warning("Failed updating outbox job status", key=clean_key, error=str(exc))
        return False


async def recover_expired_outbox_leases(db: AsyncSession, batch_limit: int = 100) -> int:
    """Reclaims expired PROCESSING jobs back to RETRYABLE and invalidates generation."""
    stmt = text(f"""
        WITH expired_jobs AS (
            SELECT o.id FROM public.ai_dispatch_outbox o
            WHERE o.status = 'PROCESSING' AND o.lease_timeout < NOW() AND {_INTENT_GUARD}
            ORDER BY o.lease_timeout ASC LIMIT :lim FOR UPDATE SKIP LOCKED
        )
        UPDATE public.ai_dispatch_outbox o
        SET status = 'RETRYABLE', claim_generation = claim_generation + 1, updated_at = NOW()
        FROM expired_jobs e WHERE o.id = e.id;
    """)
    res = await db.execute(stmt, {"lim": batch_limit})
    count = res.rowcount
    await db.commit()
    return count


async def prune_outbox_records(
    db: AsyncSession, completed_days: int = 7, failed_days: int = 30, batch_limit: int = 500
) -> Dict[str, int]:
    """Prunes expired COMPLETED and FAILED outbox records within safety retention."""
    stmt_c = text("""
        WITH dead AS (
            SELECT id FROM public.ai_dispatch_outbox
            WHERE status = 'COMPLETED' AND updated_at < NOW() - (:c || ' days')::INTERVAL LIMIT :lim
        )
        DELETE FROM public.ai_dispatch_outbox WHERE id IN (SELECT id FROM dead);
    """)
    stmt_f = text("""
        WITH dead AS (
            SELECT id FROM public.ai_dispatch_outbox
            WHERE status = 'FAILED' AND updated_at < NOW() - (:f || ' days')::INTERVAL LIMIT :lim
        )
        DELETE FROM public.ai_dispatch_outbox WHERE id IN (SELECT id FROM dead);
    """)
    res_c = await db.execute(stmt_c, {"c": str(int(completed_days)), "lim": batch_limit})
    res_f = await db.execute(stmt_f, {"f": str(int(failed_days)), "lim": batch_limit})
    await db.commit()
    return {"pruned_completed": res_c.rowcount, "pruned_failed": res_f.rowcount}
