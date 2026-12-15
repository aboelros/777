"""
Orphan Reconciliation Service.

Sweeps stuck, leased, or uncertain dispatch intents and resolves them
according to the eight-branch precedence under caller-owned transaction semantics.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional
from uuid import UUID

import structlog
from pydantic import BaseModel
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.ai.dispatch.models import AIDispatchIntent, DispatchIntentStatus, OrphanReconciliationStatus
from app.domains.ai.dispatch.reconciliation_branches import (
    OrphanReconciliationResult,
    ReconciliationBranch,
    evaluate_intent_reconciliation,
    evaluate_orphan_branch,
)
from app.domains.ai.dispatch.repository import DispatchIntentRepository
from app.domains.ai.dispatch.schemas import (
    DispatchAuditLogCreate,
    ProviderVerificationStatus,
    ReconciliationDecision,
    TakeoverQuarantineCreate,
)
from app.domains.customers.models import CustomerProfile

logger = structlog.get_logger(__name__)

ProviderCheckerFunc = Callable[[AIDispatchIntent], Awaitable[ProviderVerificationStatus]]


class ReconciliationReport(BaseModel):
    """Execution summary of an orphan reconciliation sweep."""

    scanned_count: int = 0
    reconciled_count: int = 0
    branch_counts: Dict[str, int] = {}
    decisions: List[ReconciliationDecision] = []


class OrphanReconciliationService:
    """
    Reconciles orphan and stuck dispatch intents against external provider state.

    Adheres strictly to caller-owned transaction semantics: executes flushes
    but never commits or rolls back the caller's session.
    """

    def __init__(
        self,
        session: AsyncSession,
        provider_checker: Optional[ProviderCheckerFunc] = None,
    ) -> None:
        self.session = session
        self.repository = DispatchIntentRepository(session)
        self.provider_checker = provider_checker

    async def reconcile_orphan(self, orphan_id: str) -> OrphanReconciliationResult:
        """
        Reconcile an orphaned provider acknowledgement against its intent.

        Executes the atomic 7-step sequence under caller-owned transaction semantics:
        1. Lock orphan (FOR UPDATE) and verify PENDING status.
        2. Lock referenced intent (FOR UPDATE) if intent_id is present.
        3. Evaluate against the authoritative eight branches.
        4. If Branch 7: execute CAS update (asserts rowcount == 1).
        5. Update orphan status and resolved_at.
        6. Persist immutable audit log entry in AIDispatchAuditLog.
        7. Flush session (commit/rollback strictly caller-owned).
        """
        orphan = await self.repository.get_orphan_by_id_for_update(orphan_id)
        if not orphan:
            raise ValueError(f"Orphan acknowledgement '{orphan_id}' not found.")

        pending_val = OrphanReconciliationStatus.PENDING.value
        if orphan.reconciliation_status != pending_val and orphan.reconciliation_status != OrphanReconciliationStatus.PENDING:
            raise ValueError(
                f"Orphan acknowledgement '{orphan_id}' is not in PENDING status (current: {orphan.reconciliation_status})."
            )

        intent: Optional[AIDispatchIntent] = None
        if orphan.intent_id:
            intent = await self.repository.get_intent_by_id_for_update(orphan.intent_id)

        eval_result = evaluate_orphan_branch(orphan, intent)

        if eval_result.requires_cas_execution and intent is not None:
            await self.repository.execute_branch_7_cas(
                intent_id=intent.intent_id,
                project_id=intent.project_id,
                invocation_id=orphan.last_invocation_id,
                provider_message_id=orphan.provider_message_id,
                observed_at=orphan.observed_at,
            )

        previous_status = orphan.reconciliation_status
        await self.repository.update_orphan_status(
            orphan_id=orphan.orphan_id,
            new_status=eval_result.orphan_status,
        )

        audit_create = DispatchAuditLogCreate(
            project_id=orphan.project_id,
            intent_id=orphan.intent_id,
            orphan_id=orphan.orphan_id,
            event_type=eval_result.audit_event,
            previous_state=previous_status,
            new_state=eval_result.orphan_status.value if hasattr(eval_result.orphan_status, "value") else str(eval_result.orphan_status),
            payload_hash=intent.payload_hash if intent else None,
            provider_message_id=orphan.provider_message_id,
            event_metadata={"branch": eval_result.branch.value, "notes": eval_result.notes},
        )
        await self.repository.create_audit_entry(audit_create)

        await self.session.flush()
        logger.info(
            "Orphan acknowledgement reconciled",
            orphan_id=orphan_id,
            branch=eval_result.branch.value,
            orphan_status=eval_result.orphan_status.value,
        )
        return eval_result

    async def _resolve_customer_control(self, project_id: UUID, customer_id: UUID) -> tuple[int, bool]:
        stmt = select(CustomerProfile).where(CustomerProfile.id == customer_id, CustomerProfile.project_id == project_id)
        res = await self.session.execute(stmt)
        customer = res.scalar_one_or_none()
        if not customer:
            return 0, False
        extra = dict(customer.extra_data or {})
        try:
            version = int(extra.get("takeover_version", 1))
        except (ValueError, TypeError):
            version = 1
        return version, bool(getattr(customer, "ai_enabled", True))

    async def _check_provider_status(self, intent: AIDispatchIntent) -> ProviderVerificationStatus:
        if self.provider_checker:
            try:
                return await self.provider_checker(intent)
            except Exception as e:
                logger.warning("Provider status checker error", intent_id=intent.intent_id, error=str(e))
                return ProviderVerificationStatus(is_unverifiable=True, raw_details=str(e))
        return ProviderVerificationStatus(is_unverifiable=True, raw_details="No provider verification client")

    async def _sync_outbox_terminal_state(self, dedup_key: str, status_val: str) -> None:
        """Sync legacy ai_dispatch_outbox when an intent reaches a terminal state."""
        if status_val in {
            DispatchIntentStatus.DELIVERY_CONFIRMED.value,
            DispatchIntentStatus.PROVIDER_ACCEPTED.value,
            DispatchIntentStatus.SENT_POST_TAKEOVER_RACE.value,
        }:
            outbox_status = "COMPLETED"
        elif status_val in {
            DispatchIntentStatus.FAILED.value,
            DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED.value,
        }:
            outbox_status = "FAILED"
        else:
            return
        await self.session.execute(
            text("UPDATE public.ai_dispatch_outbox SET status = :st, updated_at = NOW() WHERE dedup_key = :dkey AND status != :st AND project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid"),
            {"st": outbox_status, "dkey": dedup_key},
        )

    async def reconcile_intent(self, intent: AIDispatchIntent, force_quarantine: bool = False) -> ReconciliationDecision:
        current_version, current_ai_enabled = await self._resolve_customer_control(intent.project_id, intent.customer_id)
        provider_status = await self._check_provider_status(intent)
        eval_res = evaluate_intent_reconciliation(
            intent=intent,
            current_takeover_version=current_version,
            current_ai_enabled=current_ai_enabled,
            provider_status=provider_status,
            force_quarantine=force_quarantine,
        )
        target_status = getattr(eval_res, "target_intent_status", None) or getattr(eval_res, "target_status", None)
        if target_status == DispatchIntentStatus.DELIVERY_CONFIRMED and not getattr(provider_status, "is_confirmed_sent", False):
            target_status = DispatchIntentStatus.UNCERTAIN
        if target_status is not None:
            target_val = target_status.value if hasattr(target_status, "value") else str(target_status)
            if target_val == DispatchIntentStatus.DELIVERY_CONFIRMED.value:
                pmid = getattr(provider_status, "provider_message_id", None) or intent.provider_message_id or f"reconciled:{intent.intent_id}"
                await self.repository.execute_branch_7_cas(
                    intent_id=intent.intent_id, project_id=intent.project_id, invocation_id=intent.last_invocation_id,
                    provider_message_id=pmid, observed_at=datetime.now(timezone.utc), expected_lease_token=intent.lease_token,
                )
            elif intent.lease_token and intent.status == DispatchIntentStatus.DISPATCHING.value:
                await self.repository.update_status(
                    intent_id=intent.intent_id, expected_lease_token=intent.lease_token,
                    new_status=target_status, error_details=getattr(eval_res, "error_details", None),
                )
            else:
                await self.session.execute(
                    update(AIDispatchIntent).where(AIDispatchIntent.intent_id == intent.intent_id)
                    .values(status=target_val, updated_at=datetime.now(timezone.utc))
                )
            await self._sync_outbox_terminal_state(intent.idempotency_key, target_val)
        if force_quarantine or getattr(eval_res, "requires_quarantine", False):
            await self.repository.create_quarantine_record(
                TakeoverQuarantineCreate(
                    customer_profile_id=intent.customer_id,
                    project_id=intent.project_id,
                    quarantine_reason=getattr(eval_res, "quarantine_reason", None) or ("FORCE_QUARANTINE" if force_quarantine else "ORPHAN_RECONCILIATION"),
                    original_extra_data={"intent_id": intent.intent_id, "original_status": intent.status},
                )
            )
        status_val = target_status.value if hasattr(target_status, "value") else str(target_status or intent.status)
        return ReconciliationDecision(
            intent_id=intent.intent_id,
            branch=eval_res.branch.value,
            action_taken=f"Transitioned to {status_val}",
            new_status=status_val,
            notes=eval_res.notes,
        )

    async def sweep_and_reconcile(
        self,
        current_time: Optional[datetime] = None,
        stale_pending_cutoff_seconds: int = 90,
        uncertain_cutoff_seconds: int = 300,
        batch_limit: int = 50,
    ) -> ReconciliationReport:
        now = current_time or datetime.now(timezone.utc)
        pending_cutoff = now - timedelta(seconds=stale_pending_cutoff_seconds)
        uncertain_cutoff = now - timedelta(seconds=uncertain_cutoff_seconds)
        stale_dispatching = await self.repository.get_stale_dispatching(now, limit=batch_limit)
        stale_pending = await self.repository.get_stale_pending(pending_cutoff, limit=batch_limit)
        uncertain_intents = await self.repository.get_uncertain_intents(uncertain_cutoff, limit=batch_limit)
        all_candidates = stale_dispatching + stale_pending + uncertain_intents
        report = ReconciliationReport(scanned_count=len(all_candidates))
        for intent in all_candidates:
            try:
                async with self.session.begin_nested():
                    decision = await self.reconcile_intent(intent)
                report.reconciled_count += 1
                report.decisions.append(decision)
                branch = decision.branch
                report.branch_counts[branch] = report.branch_counts.get(branch, 0) + 1
            except Exception as exc:
                logger.warning("Failed reconciling intent in sweep", intent_id=intent.intent_id, error=str(exc))
        return report
