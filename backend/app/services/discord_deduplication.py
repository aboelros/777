"""Atomic deduplication, lease fencing, and state machine replay protection for Discord interactions."""

from typing import Tuple, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
import structlog

logger = structlog.get_logger(__name__)


async def record_discord_interaction_atomic(db: AsyncSession, interaction_id: str) -> bool:
    """Backward-compatible wrapper returning boolean claim outcome."""
    claimed, _, _ = await claim_discord_interaction_atomic(db, interaction_id)
    return claimed


async def claim_discord_interaction_atomic(
    db: AsyncSession, interaction_id: str, lease_seconds: int = 60
) -> Tuple[bool, str, Optional[int]]:
    """
    Atomically claim a Discord interaction using a lease-based state machine with fencing tokens.

    Returns:
        (True, "claimed", claim_generation): Fresh claim or recovered expired lease.
        (False, "in_progress", None): Active processing lease exists under another worker.
        (False, "completed", None): Already processed to completion. Dropped idempotently.

    Raises:
        RuntimeError: Deduplication storage is unavailable (fail-closed).
    """
    if not interaction_id or not str(interaction_id).strip():
        raise ValueError("Discord interaction_id must be a non-empty string")

    clean_id = str(interaction_id).strip()

    claim_sql = text("""
        INSERT INTO public.discord_interaction_deliveries (
            interaction_id, status, claim_generation, lease_timeout, created_at, updated_at
        )
        VALUES (
            :iid, 'PROCESSING', 1, NOW() + (INTERVAL '1 second' * :lease_sec), NOW(), NOW()
        )
        ON CONFLICT (interaction_id) DO UPDATE
        SET status = 'PROCESSING',
            claim_generation = discord_interaction_deliveries.claim_generation + 1,
            lease_timeout = NOW() + (INTERVAL '1 second' * :lease_sec),
            updated_at = NOW()
        WHERE discord_interaction_deliveries.status = 'FAILED'
           OR (
               discord_interaction_deliveries.status = 'PROCESSING'
               AND discord_interaction_deliveries.lease_timeout < NOW()
           )
        RETURNING interaction_id, status, claim_generation;
    """)

    check_sql = text("""
        SELECT status, (lease_timeout < NOW()) AS is_expired
        FROM public.discord_interaction_deliveries
        WHERE interaction_id = :iid;
    """)

    try:
        res = await db.execute(claim_sql, {"iid": clean_id, "lease_sec": lease_seconds})
        claimed_row = res.fetchone()
        await db.commit()

        if claimed_row is not None:
            # claimed_row is (interaction_id, status, claim_generation)
            return True, "claimed", int(claimed_row[2])

        status_res = await db.execute(check_sql, {"iid": clean_id})
        status_row = status_res.fetchone()
        await db.commit()

        if status_row and status_row[0] == "COMPLETED":
            return False, "completed", None
        return False, "in_progress", None

    except Exception as exc:
        await db.rollback()
        logger.error("Deduplication storage unavailable", interaction_id=clean_id, error=str(exc))
        raise RuntimeError(f"Deduplication storage unavailable: {str(exc)}") from exc


async def complete_discord_interaction(
    db: AsyncSession, interaction_id: str, fencing_token: Optional[int] = None
) -> int:
    """
    Mark an interaction as COMPLETED upon successful downstream dispatch.
    If fencing_token is provided, only updates if claim_generation matches current ownership.
    Returns rowcount (1 if completed, 0 if stale/unowned).
    """
    clean_id = str(interaction_id).strip()
    if fencing_token is not None:
        stmt = text("""
            UPDATE public.discord_interaction_deliveries
            SET status = 'COMPLETED', updated_at = NOW()
            WHERE interaction_id = :iid AND claim_generation = :gen;
        """)
        params = {"iid": clean_id, "gen": fencing_token}
    else:
        stmt = text("""
            UPDATE public.discord_interaction_deliveries
            SET status = 'COMPLETED', updated_at = NOW()
            WHERE interaction_id = :iid;
        """)
        params = {"iid": clean_id}

    try:
        res = await db.execute(stmt, params)
        await db.commit()
        return res.rowcount or 0
    except Exception as exc:
        await db.rollback()
        logger.warning("Failed to mark interaction completed", interaction_id=clean_id, error=str(exc))
        return 0


async def fail_discord_interaction(
    db: AsyncSession, interaction_id: str, fencing_token: Optional[int] = None
) -> int:
    """
    Mark interaction as FAILED on recoverable error to allow immediate retry.
    If fencing_token is provided, only updates if claim_generation matches current ownership.
    Returns rowcount (1 if failed, 0 if stale/unowned).
    """
    clean_id = str(interaction_id).strip()
    if fencing_token is not None:
        stmt = text("""
            UPDATE public.discord_interaction_deliveries
            SET status = 'FAILED', updated_at = NOW()
            WHERE interaction_id = :iid AND claim_generation = :gen;
        """)
        params = {"iid": clean_id, "gen": fencing_token}
    else:
        stmt = text("""
            UPDATE public.discord_interaction_deliveries
            SET status = 'FAILED', updated_at = NOW()
            WHERE interaction_id = :iid;
        """)
        params = {"iid": clean_id}

    try:
        res = await db.execute(stmt, params)
        await db.commit()
        return res.rowcount or 0
    except Exception as exc:
        await db.rollback()
        logger.warning("Failed to mark interaction failed", interaction_id=clean_id, error=str(exc))
        return 0


async def prune_expired_discord_interactions(
    db: AsyncSession,
    completed_retention_seconds: int = 86400,
    failed_retention_seconds: int = 604800,
    abandoned_retention_seconds: int = 1209600,
    batch_limit: int = 1000,
    retention_seconds: Optional[int] = None,
) -> int:
    """
    Prune interaction records with safe state-specific retention:
    - COMPLETED rows older than completed_retention_seconds (default 24h).
    - FAILED rows older than failed_retention_seconds (default 7d).
    - Terminal abandoned PROCESSING older than abandoned_retention_seconds (default 14d).
    - Active PROCESSING or unexpired leases are NEVER pruned.
    - Bound to batch_limit to prevent lock contention.
    """
    if retention_seconds is not None:
        stmt = text("""
            DELETE FROM public.discord_interaction_deliveries
            WHERE interaction_id IN (
                SELECT interaction_id FROM public.discord_interaction_deliveries
                WHERE created_at < NOW() - (INTERVAL '1 second' * :sec)
                LIMIT :limit
            );
        """)
        try:
            res = await db.execute(stmt, {"sec": retention_seconds, "limit": batch_limit})
            await db.commit()
            return res.rowcount or 0
        except Exception as exc:
            await db.rollback()
            logger.error("Failed to prune expired Discord interactions", error=str(exc))
            return 0

    stmt = text("""
        DELETE FROM public.discord_interaction_deliveries
        WHERE interaction_id IN (
            SELECT interaction_id FROM public.discord_interaction_deliveries
            WHERE (
                status = 'COMPLETED'
                AND (updated_at < NOW() - (INTERVAL '1 second' * :comp_sec) OR created_at < NOW() - (INTERVAL '1 second' * :comp_sec))
            ) OR (
                status = 'FAILED'
                AND (updated_at < NOW() - (INTERVAL '1 second' * :fail_sec) OR created_at < NOW() - (INTERVAL '1 second' * :fail_sec))
            ) OR (
                status = 'PROCESSING'
                AND lease_timeout < NOW()
                AND updated_at < NOW() - (INTERVAL '1 second' * :abandon_sec)
            )
            LIMIT :limit
        );
    """)
    try:
        res = await db.execute(stmt, {
            "comp_sec": completed_retention_seconds,
            "fail_sec": failed_retention_seconds,
            "abandon_sec": abandoned_retention_seconds,
            "limit": batch_limit,
        })
        await db.commit()
        return res.rowcount or 0
    except Exception as exc:
        await db.rollback()
        logger.error("Failed to prune expired Discord interactions", error=str(exc))
        return 0
