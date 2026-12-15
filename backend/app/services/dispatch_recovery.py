"""Outbox polling and stale dispatch intent recovery helpers."""

from typing import Any, Dict, Optional
import structlog
from sqlalchemy import select, text

from app.core.context import TenantContext
from app.core.scheduler_session import scheduler_discovery_session
from app.core.tenant_session import tenant_database_session
from app.domains.ai.dispatch.models import DispatchIntentStatus
from app.domains.ai.dispatch.reconciliation import OrphanReconciliationService
from app.domains.ai.dispatch.repository import DispatchIntentRepository
from app.domains.messages.models import Message
from app.services.ai_outbox_service import (
    claim_outbox_job,
    complete_outbox_job,
    discover_and_throttle_outbox_jobs,
    fail_outbox_job,
)
from app.services.takeover_guard import authorize_ai_dispatch

logger = structlog.get_logger(__name__)


async def finalize_runtime_dispatch(
    db: Any, msg_id: Any, dedup_key: str, fencing_token: Optional[int],
    lease_token: Optional[str], res: Any, bridge_complete_fn: Any,
) -> str:
    """Finalize outbox and dispatch intent based on runtime result status."""
    status = res.get("status") if isinstance(res, dict) else None
    if status in ("quota_denied", "integration_disabled"):
        reason = str(res.get("reason", "quota_denied"))
        review = reason in ("confirmed", "reserved", "uncertain")
        if lease_token:
            target = (DispatchIntentStatus.MANUAL_RECONCILIATION_REQUIRED if review
                      else DispatchIntentStatus.FAILED)
            await DispatchIntentRepository(db).update_status(
                f"msg:{msg_id}"[:64], lease_token, target, error_details=reason
            )
        await fail_outbox_job(db, dedup_key, reason, retryable=False, fencing_token=fencing_token)
        return status
    if status == "uncertain":
        reason = str(res.get("reason") or "uncertain_delivery")
        if lease_token:
            await DispatchIntentRepository(db).update_status(
                f"msg:{msg_id}"[:64], lease_token, DispatchIntentStatus.UNCERTAIN, error_details=reason
            )
        await fail_outbox_job(db, dedup_key, reason, retryable=False, fencing_token=fencing_token)
        return "uncertain"
    if status == "aborted":
        return "aborted"
    if status == "error":
        raise RuntimeError(res.get("message") or res.get("error") or "AI processing returned error status")
    await complete_outbox_job(db, dedup_key, fencing_token=fencing_token)
    provider_msg_id = res.get("id") or res.get("provider_message_id") if isinstance(res, dict) else None
    bridge_kwargs = {"provider_message_id": str(provider_msg_id)} if provider_msg_id else {}
    if await bridge_complete_fn(db, msg_id, lease_token, **bridge_kwargs):
        await db.commit()
    return "dispatched"


async def poll_and_dispatch_outbox_batch(
    batch_limit: int = 50,
    throttle_seconds: int = 30,
) -> Dict[str, int]:
    """Discover due PENDING/RETRYABLE outbox jobs and dispatch via CanonicalAIRuntime."""
    from app.services.emergency_stop import is_emergency_stop_active
    if await is_emergency_stop_active():
        logger.warning("poll_and_dispatch_outbox_batch halted by global emergency stop")
        return {"discovered": 0, "dispatched": 0, "failed": 0, "halted": 1}

    from app.domains.ai.service_live_runtime import CanonicalAIRuntime
    from app.services.dispatch_bridge import (
        bridge_complete_intent,
        record_ai_failure_safely,
    )
    from app.services.integration_policy_service import is_integration_enabled

    async with scheduler_discovery_session() as sdb:
        jobs = await discover_and_throttle_outbox_jobs(
            sdb, batch_limit=batch_limit, throttle_seconds=throttle_seconds
        )

    dispatched = 0
    failed = 0
    for job in jobs:
        proj_id = str(job["project_id"])
        msg_id = str(job["message_id"])
        dedup_key = str(job["dedup_key"])
        fencing_token: Optional[int] = None
        lease_token: Optional[str] = None
        try:
            async with tenant_database_session(proj_id) as tdb:
                stmt = select(Message).where(
                    Message.id == job["message_id"],
                    Message.project_id == job["project_id"],
                )
                msg = (await tdb.execute(stmt)).scalar_one_or_none()
                if not msg:
                    await fail_outbox_job(tdb, dedup_key, "Message not found", retryable=False)
                    failed += 1
                    continue
                claimed, fencing_token = await claim_outbox_job(tdb, dedup_key)
                if not claimed:
                    continue
                authorized, lease_token = await authorize_ai_dispatch(
                    tdb, job["project_id"], msg.customer_id, msg.id, dedup_key, worker_id="outbox_poller"
                )
                if not authorized:
                    continue
                if not await is_integration_enabled(tdb, job["project_id"], msg.platform):
                    await finalize_runtime_dispatch(
                        tdb, msg.id, dedup_key, fencing_token, lease_token,
                        {"status": "integration_disabled", "reason": f"integration_disabled:{msg.platform}"},
                        bridge_complete_intent,
                    )
                    failed += 1
                    continue

                runtime = CanonicalAIRuntime(
                    tdb, context=TenantContext(project_id=job["project_id"], roles=["system"])
                )
                await runtime.initialize_integrations(job["project_id"])
                if hasattr(runtime, "bind_dispatch_lease"):
                    runtime.bind_dispatch_lease(msg.id, lease_token, require_lease=True)
                media_url = msg.attachments[0].get("url") if msg.attachments else None
                media_type = msg.attachments[0].get("type") if msg.attachments else msg.content_type
                res = await runtime.process_customer_message(
                    customer_id=msg.customer_id,
                    message_content=msg.content,
                    channel=msg.platform,
                    project_id=job["project_id"],
                    external_id=msg.external_id,
                    media_url=media_url,
                    media_type=media_type,
                )
                outcome = await finalize_runtime_dispatch(
                    tdb, msg.id, dedup_key, fencing_token, lease_token, res, bridge_complete_intent
                )
                if outcome in ("uncertain", "quota_denied", "integration_disabled"):
                    failed += 1
                elif outcome == "dispatched":
                    dispatched += 1
        except Exception as exc:
            failed += 1
            await record_ai_failure_safely(
                proj_id, dedup_key, fencing_token, msg_id, lease_token, exc, retryable=True
            )
            logger.error("Outbox poller dispatch failed", dedup_key=dedup_key, error=str(exc))

    return {"discovered": len(jobs), "dispatched": dispatched, "failed": failed}


async def sweep_stale_dispatch_intents(batch_limit: int = 50) -> Dict[str, Any]:
    """Discover projects with stale/uncertain dispatch intents and reconcile each tenant-safely."""
    async with scheduler_discovery_session() as sdb:
        res = await sdb.execute(
            text("""
                SELECT DISTINCT project_id FROM public.ai_dispatch_intents
                WHERE (status = 'DISPATCHING' AND lease_expires_at < NOW())
                   OR status IN ('PENDING', 'UNCERTAIN')
                LIMIT :lim
            """),
            {"lim": batch_limit},
        )
        project_ids = [row[0] for row in res.fetchall()]

    intents_scanned = 0
    intents_reconciled = 0
    projects_failed = 0
    for proj_id in project_ids:
        try:
            async with tenant_database_session(str(proj_id)) as tdb:
                report = await OrphanReconciliationService(tdb).sweep_and_reconcile(
                    batch_limit=batch_limit
                )
                await tdb.commit()
                from app.services.beta_quota import recover_pending
                await recover_pending(tdb, proj_id)
                await tdb.commit()
                intents_scanned += report.scanned_count
                intents_reconciled += report.reconciled_count
        except Exception as exc:
            projects_failed += 1
            logger.error("Failed sweeping dispatch intents for project", project_id=str(proj_id), error=str(exc))

    return {
        "projects_scanned": len(project_ids),
        "projects_failed": projects_failed,
        "intents_scanned": intents_scanned,
        "intents_reconciled": intents_reconciled,
    }
