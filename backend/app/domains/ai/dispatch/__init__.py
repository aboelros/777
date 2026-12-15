"""AI Dispatch Domain Package.

Provides models, schemas, repository, and orphan reconciliation
for durable outbound message and media dispatch.
"""

from importlib import import_module
from typing import Any

_EXPORT_MAP = {
    "AIDispatchAuditLog": ("app.domains.ai.dispatch.models", "AIDispatchAuditLog"),
    "AIDispatchIntent": ("app.domains.ai.dispatch.models", "AIDispatchIntent"),
    "AIDispatchOrphanedAcknowledgement": ("app.domains.ai.dispatch.models", "AIDispatchOrphanedAcknowledgement"),
    "DispatchAuditEventType": ("app.domains.ai.dispatch.models", "DispatchAuditEventType"),
    "DispatchIntentStatus": ("app.domains.ai.dispatch.models", "DispatchIntentStatus"),
    "OrphanReconciliationStatus": ("app.domains.ai.dispatch.models", "OrphanReconciliationStatus"),
    "TakeoverQuarantine": ("app.domains.ai.dispatch.models", "TakeoverQuarantine"),
    "OrphanReconciliationService": ("app.domains.ai.dispatch.reconciliation", "OrphanReconciliationService"),
    "ReconciliationReport": ("app.domains.ai.dispatch.reconciliation", "ReconciliationReport"),
    "OrphanReconciliationBranch": ("app.domains.ai.dispatch.reconciliation_branches", "OrphanReconciliationBranch"),
    "OrphanReconciliationResult": ("app.domains.ai.dispatch.reconciliation_branches", "OrphanReconciliationResult"),
    "ReconciliationBranch": ("app.domains.ai.dispatch.reconciliation_branches", "ReconciliationBranch"),
    "ReconciliationEvaluationResult": ("app.domains.ai.dispatch.reconciliation_branches", "ReconciliationEvaluationResult"),
    "evaluate_intent_reconciliation": ("app.domains.ai.dispatch.reconciliation_branches", "evaluate_intent_reconciliation"),
    "evaluate_orphan_branch": ("app.domains.ai.dispatch.reconciliation_branches", "evaluate_orphan_branch"),
    "CASPreconditionFailedError": ("app.domains.ai.dispatch.repository", "CASPreconditionFailedError"),
    "DispatchIntentRepository": ("app.domains.ai.dispatch.repository", "DispatchIntentRepository"),
    "DispatchAuditLogCreate": ("app.domains.ai.dispatch.schemas", "DispatchAuditLogCreate"),
    "DispatchAuditLogRead": ("app.domains.ai.dispatch.schemas", "DispatchAuditLogRead"),
    "DispatchIntentCreate": ("app.domains.ai.dispatch.schemas", "DispatchIntentCreate"),
    "DispatchIntentRead": ("app.domains.ai.dispatch.schemas", "DispatchIntentRead"),
    "DispatchIntentStatusUpdate": ("app.domains.ai.dispatch.schemas", "DispatchIntentStatusUpdate"),
    "LeaseClaimRequest": ("app.domains.ai.dispatch.schemas", "LeaseClaimRequest"),
    "LeaseClaimResponse": ("app.domains.ai.dispatch.schemas", "LeaseClaimResponse"),
    "OrphanAcknowledgementCreate": ("app.domains.ai.dispatch.schemas", "OrphanAcknowledgementCreate"),
    "OrphanAcknowledgementRead": ("app.domains.ai.dispatch.schemas", "OrphanAcknowledgementRead"),
    "OrphanAcknowledgementUpdate": ("app.domains.ai.dispatch.schemas", "OrphanAcknowledgementUpdate"),
    "ProviderVerificationStatus": ("app.domains.ai.dispatch.schemas", "ProviderVerificationStatus"),
    "ReconciliationDecision": ("app.domains.ai.dispatch.schemas", "ReconciliationDecision"),
    "TakeoverQuarantineCreate": ("app.domains.ai.dispatch.schemas", "TakeoverQuarantineCreate"),
}

__all__ = list(_EXPORT_MAP.keys())


def __getattr__(name: str) -> Any:
    """Lazily resolve dispatch package exports without eager typing/service side-effects."""
    target = _EXPORT_MAP.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    val = getattr(import_module(mod_name), attr_name)
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    """Include lazy exports in dir()."""
    return sorted(set(globals()) | set(__all__))
