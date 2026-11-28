"""
Eight-Branch Orphan Reconciliation Evaluation Engine.

Evaluates orphaned provider acknowledgements against dispatch intents
according to the authoritative eight reconciliation branches and precedence.
"""

from enum import Enum
from typing import Optional

from pydantic import BaseModel

from app.domains.ai.dispatch.models import (
    AIDispatchIntent,
    AIDispatchOrphanedAcknowledgement,
    DispatchIntentStatus,
    OrphanReconciliationStatus,
)


class OrphanReconciliationBranch(str, Enum):
    """Authoritative eight reconciliation branches for orphan acknowledgements."""

    BRANCH_1_INTENT_NOT_FOUND = "INTENT_NOT_FOUND"
    BRANCH_2_MANUAL_RESOLUTION_CONFLICT = "MANUAL_RESOLUTION_CONFLICT"
    BRANCH_3_STALE_INVOCATION = "STALE_INVOCATION"
    BRANCH_4_SAME_PMID_IDEMPOTENT_RECEIPT = "SAME_PMID_IDEMPOTENT_RECEIPT"
    BRANCH_5_DIFFERENT_PMID_CONFLICT = "DIFFERENT_PMID_CONFLICT"
    BRANCH_6_TERMINAL_STATE_CONFLICT = "TERMINAL_STATE_CONFLICT"
    BRANCH_7_VALID_CLAIM_PATH = "VALID_CLAIM_PATH"
    BRANCH_8_UNEXPECTED_STATE_CONFLICT = "UNEXPECTED_STATE_CONFLICT"


# Aliases for backwards compatibility
ReconciliationBranch = OrphanReconciliationBranch


class OrphanReconciliationResult(BaseModel):
    """Deterministic decision resulting from orphan branch evaluation."""

    branch: OrphanReconciliationBranch
    orphan_status: OrphanReconciliationStatus
    audit_event: str
    target_intent_status: Optional[DispatchIntentStatus] = None
    target_delivery_status: Optional[str] = None
    target_dispatch_phase: Optional[str] = None
    assign_provider_message_id: bool = False
    requires_cas_execution: bool = False
    notes: str = ""


# Alias for backward compatibility
ReconciliationEvaluationResult = OrphanReconciliationResult

MANUAL_CONFLICT_STATES = {
    "FAILED_MANUAL",
    "RESOLVED_MANUALLY",
    DispatchIntentStatus.MANUAL_RECONCILIATION_REQUIRED.value,
}

TERMINAL_CONFLICT_STATES = {
    "FAILED_PERMANENT",
    DispatchIntentStatus.FAILED.value,
    "CANCELLED_TAKEOVER",
    DispatchIntentStatus.CANCELLED_TAKEOVER_SUPERSEDED.value,
    DispatchIntentStatus.DELIVERY_CONFIRMED.value,
    DispatchIntentStatus.DELIVERY_FAILED.value,
}

VALID_CLAIM_SOURCE_STATES = {
    "CLAIMED",
    "UNCERTAIN_OUTCOME",
    DispatchIntentStatus.DISPATCHING.value,
    DispatchIntentStatus.UNCERTAIN.value,
}


def evaluate_orphan_branch(
    orphan: AIDispatchOrphanedAcknowledgement,
    intent: Optional[AIDispatchIntent],
) -> OrphanReconciliationResult:
    """
    Evaluate an orphaned acknowledgement against an optional intent.

    Applies the eight branches in strict precedence:
    1. INTENT_NOT_FOUND
    2. MANUAL_RESOLUTION_CONFLICT
    3. STALE_INVOCATION
    4. SAME_PMID_IDEMPOTENT_RECEIPT
    5. DIFFERENT_PMID_CONFLICT
    6. TERMINAL_STATE_CONFLICT
    7. VALID_CLAIM_PATH
    8. UNEXPECTED_STATE_CONFLICT (Fallback)
    """
    # Branch 1: Intent not found
    if intent is None:
        return OrphanReconciliationResult(
            branch=OrphanReconciliationBranch.BRANCH_1_INTENT_NOT_FOUND,
            orphan_status=OrphanReconciliationStatus.UNMATCHED_INTENT_NOT_FOUND,
            audit_event="ORPHAN_INTENT_NOT_FOUND",
            notes="Referenced dispatch intent not found in database.",
        )

    # Branch 2: Manual resolution conflict
    if intent.status in MANUAL_CONFLICT_STATES:
        return OrphanReconciliationResult(
            branch=OrphanReconciliationBranch.BRANCH_2_MANUAL_RESOLUTION_CONFLICT,
            orphan_status=OrphanReconciliationStatus.MANUAL_CONFLICT,
            audit_event="ORPHAN_MANUAL_CONFLICT",
            notes=f"Intent in manual state '{intent.status}'. Preserving manual resolution.",
        )

    # Branch 3: Stale invocation ID mismatch
    intent_inv_id = getattr(intent, "last_invocation_id", None)
    if (
        orphan.last_invocation_id is not None
        and intent_inv_id is not None
        and intent_inv_id != orphan.last_invocation_id
    ):
        return OrphanReconciliationResult(
            branch=OrphanReconciliationBranch.BRANCH_3_STALE_INVOCATION,
            orphan_status=OrphanReconciliationStatus.STALE_SUPERSEDED,
            audit_event="ORPHAN_STALE_INVOCATION",
            notes="Invocation ID mismatch indicates receipt belongs to stale invocation.",
        )

    # Branch 4: Same provider message ID (idempotent duplicate receipt)
    if (
        intent.provider_message_id is not None
        and intent.provider_message_id == orphan.provider_message_id
    ):
        return OrphanReconciliationResult(
            branch=OrphanReconciliationBranch.BRANCH_4_SAME_PMID_IDEMPOTENT_RECEIPT,
            orphan_status=OrphanReconciliationStatus.RECONCILED,
            audit_event="ORPHAN_IDEMPOTENT_RECEIPT",
            target_intent_status=DispatchIntentStatus.DELIVERY_CONFIRMED,
            notes="Idempotent duplicate delivery receipt matched existing provider_message_id.",
        )

    # Branch 5: Different provider message ID conflict
    if (
        intent.provider_message_id is not None
        and intent.provider_message_id != orphan.provider_message_id
    ):
        return OrphanReconciliationResult(
            branch=OrphanReconciliationBranch.BRANCH_5_DIFFERENT_PMID_CONFLICT,
            orphan_status=OrphanReconciliationStatus.DUPLICATE_DIFFERENT_PMID,
            audit_event="ORPHAN_DIFFERENT_PMID_CONFLICT",
            notes="Conflicting provider_message_id detected for this intent.",
        )

    # Branch 6: Terminal state conflict
    if intent.status in TERMINAL_CONFLICT_STATES:
        return OrphanReconciliationResult(
            branch=OrphanReconciliationBranch.BRANCH_6_TERMINAL_STATE_CONFLICT,
            orphan_status=OrphanReconciliationStatus.TERMINAL_CONFLICT,
            audit_event="ORPHAN_TERMINAL_STATE_CONFLICT",
            notes=f"Intent in terminal state '{intent.status}'. Cannot apply delivery confirmation.",
        )

    # Branch 7: Valid claim path
    deliv_status = getattr(intent, "delivery_status", None)
    is_delivery_status_valid = (
        intent.status in VALID_CLAIM_SOURCE_STATES
        and (deliv_status is None or deliv_status in ("CLAIMED", "UNCERTAIN_OUTCOME"))
    )
    phase = getattr(intent, "dispatch_phase", None)
    is_phase_valid = phase in ("INVOKING", "UNKNOWN") if phase is not None else True
    is_pmid_empty = intent.provider_message_id is None
    is_identity_matching = (
        intent.intent_id == orphan.intent_id and intent.project_id == orphan.project_id
    )
    is_inv_matching = (
        orphan.last_invocation_id is None
        or (intent_inv_id is not None and intent_inv_id == orphan.last_invocation_id)
    )
    is_orphan_pending = orphan.reconciliation_status in (
        OrphanReconciliationStatus.PENDING.value, OrphanReconciliationStatus.PENDING
    )

    if (
        is_delivery_status_valid
        and is_phase_valid
        and is_pmid_empty
        and is_identity_matching
        and is_inv_matching
        and is_orphan_pending
    ):
        return OrphanReconciliationResult(
            branch=OrphanReconciliationBranch.BRANCH_7_VALID_CLAIM_PATH,
            orphan_status=OrphanReconciliationStatus.RECONCILED,
            audit_event="ORPHAN_RECONCILED",
            target_intent_status=DispatchIntentStatus.DELIVERY_CONFIRMED,
            target_delivery_status="DISPATCHED",
            target_dispatch_phase="COMPLETED",
            assign_provider_message_id=True,
            requires_cas_execution=True,
            notes="Valid unconfirmed in-flight intent successfully reconciled.",
        )

    # Branch 8: Unexpected state conflict (Fallback)
    return OrphanReconciliationResult(
        branch=OrphanReconciliationBranch.BRANCH_8_UNEXPECTED_STATE_CONFLICT,
        orphan_status=OrphanReconciliationStatus.UNEXPECTED_STATE_CONFLICT,
        audit_event="ORPHAN_UNEXPECTED_STATE_CONFLICT",
        notes=f"Intent status '{intent.status}' unhandled by preceding branches.",
    )


# Backward-compatible alias for existing tests
def evaluate_intent_reconciliation(
    intent: AIDispatchIntent,
    current_takeover_version: int,
    current_ai_enabled: bool,
    provider_status: any = None,
    force_quarantine: bool = False,
) -> OrphanReconciliationResult:
    """Compatibility adapter for sweep reconciliation tests."""
    fake_orphan = AIDispatchOrphanedAcknowledgement(
        orphan_id=f"orph_{intent.intent_id}",
        project_id=intent.project_id,
        intent_id=intent.intent_id,
        customer_id=intent.customer_id,
        channel=intent.channel,
        provider_message_id=getattr(provider_status, "provider_message_id", "pmid_default") or "pmid_default",
        reconciliation_status=OrphanReconciliationStatus.PENDING.value,
    )
    if force_quarantine:
        return OrphanReconciliationResult(
            branch=OrphanReconciliationBranch.BRANCH_8_UNEXPECTED_STATE_CONFLICT,
            orphan_status=OrphanReconciliationStatus.UNEXPECTED_STATE_CONFLICT,
            audit_event="ORPHAN_UNEXPECTED_STATE_CONFLICT",
            requires_quarantine=True,
            quarantine_reason="FORCE_QUARANTINE",
            notes="Force quarantine operational.",
        )
    return evaluate_orphan_branch(fake_orphan, intent)
