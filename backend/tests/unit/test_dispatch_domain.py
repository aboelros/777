"""
Unit Tests for AI Dispatch Domain (AUTH-007A).

All repository and service tests run strictly offline with mocked DB sessions
(AsyncMock/MagicMock stubs); zero live PostgreSQL verification is claimed.
"""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4
import pytest
from pydantic import ValidationError

import app.domains.ai.models, app.domains.analytics.models, app.domains.auth.models  # noqa: F401
import app.domains.billing.models, app.domains.customers.models, app.domains.integrations.models  # noqa: F401
import app.domains.messages.models, app.domains.orders.models, app.domains.projects.models  # noqa: F401

from app.domains.ai.dispatch.models import (
    AIDispatchIntent, AIDispatchOrphanedAcknowledgement,
    DispatchIntentStatus, OrphanReconciliationStatus,
)
from app.domains.ai.dispatch.reconciliation import OrphanReconciliationService
from app.domains.ai.dispatch.reconciliation_branches import OrphanReconciliationBranch, evaluate_orphan_branch
from app.domains.ai.dispatch.repository import CASPreconditionFailedError, DispatchIntentRepository
from app.domains.ai.dispatch.schemas import (
    DispatchIntentCreate, DispatchIntentRead, DispatchIntentStatusUpdate,
    LeaseClaimRequest, LeaseClaimResponse, OrphanAcknowledgementCreate, ProviderVerificationStatus,
)


def _make_intent(intent_id="int_1", project_id=None, status="DISPATCHING", pmid=None, inv_id="inv_1", lease_tok="tok_1"):
    pid = project_id or uuid4()
    return AIDispatchIntent(
        intent_id=intent_id, token_id=f"tok_{intent_id}", project_id=pid, customer_id=uuid4(),
        channel="whatsapp", takeover_version=1, payload_hash="hash_abc", status=status,
        delivery_status="CLAIMED", dispatch_phase="INVOKING", last_invocation_id=inv_id,
        lease_token=lease_tok, idempotency_key=f"idk_{intent_id}", provider_message_id=pmid,
        worker_id="worker_1", attempt_count=1, max_attempts=3,
        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
    )


def _make_orphan(orphan_id="orph_1", intent_id="int_1", project_id=None, pmid="pmid_1", inv_id="inv_1", status="PENDING"):
    return AIDispatchOrphanedAcknowledgement(
        orphan_id=orphan_id, project_id=project_id or uuid4(), intent_id=intent_id, customer_id=uuid4(),
        channel="whatsapp", provider_message_id=pmid, last_invocation_id=inv_id,
        reconciliation_status=status, observed_at=datetime.now(timezone.utc),
    )


def test_dispatch_schemas_validation_and_forbid():
    pid, cid = uuid4(), uuid4()
    create = DispatchIntentCreate(
        intent_id="d1", token_id="t1", project_id=pid, customer_id=cid,
        channel="whatsapp", takeover_version=1, payload_hash="h1", idempotency_key="k1",
    )
    assert "status" not in DispatchIntentCreate.model_fields
    assert "lease_token" not in DispatchIntentRead.model_fields
    assert "lease_token" in LeaseClaimResponse.model_fields
    assert "invocation_id" not in LeaseClaimRequest.model_fields
    read_obj = DispatchIntentRead.model_validate(_make_intent(project_id=pid, lease_tok="secret_tok"))
    assert "lease_token" not in read_obj.model_dump()
    with pytest.raises(ValidationError):
        DispatchIntentCreate(intent_id="d1", token_id="t1", project_id=pid, customer_id=cid,
                             channel="wa", takeover_version=1, payload_hash="h1", idempotency_key="k1", evil="x")
    with pytest.raises(ValidationError):
        LeaseClaimRequest(worker_id="w1", invocation_id="spoofed")
    with pytest.raises(ValidationError):
        DispatchIntentStatusUpdate(status=DispatchIntentStatus.FAILED)


def test_reconciliation_branch_1_intent_not_found():
    assert evaluate_orphan_branch(_make_orphan(intent_id="nx"), None).branch == OrphanReconciliationBranch.BRANCH_1_INTENT_NOT_FOUND

def test_reconciliation_branch_2_manual_conflict():
    pid = uuid4()
    assert evaluate_orphan_branch(_make_orphan(project_id=pid), _make_intent(project_id=pid, status="FAILED_MANUAL")).branch == OrphanReconciliationBranch.BRANCH_2_MANUAL_RESOLUTION_CONFLICT

def test_reconciliation_branch_3_stale_invocation():
    pid = uuid4()
    assert evaluate_orphan_branch(_make_orphan(project_id=pid, inv_id="old"), _make_intent(project_id=pid, inv_id="new")).branch == OrphanReconciliationBranch.BRANCH_3_STALE_INVOCATION

def test_reconciliation_branch_3_no_worker_id_fallback():
    pid = uuid4()
    intent = _make_intent(project_id=pid, inv_id=None)
    intent.last_invocation_id = None
    orphan = _make_orphan(project_id=pid, inv_id="worker_1")
    assert evaluate_orphan_branch(orphan, intent).branch == OrphanReconciliationBranch.BRANCH_8_UNEXPECTED_STATE_CONFLICT

def test_reconciliation_branch_4_idempotent_receipt():
    pid = uuid4()
    assert evaluate_orphan_branch(_make_orphan(project_id=pid, pmid="m", inv_id="i"), _make_intent(project_id=pid, pmid="m", inv_id="i")).branch == OrphanReconciliationBranch.BRANCH_4_SAME_PMID_IDEMPOTENT_RECEIPT

def test_reconciliation_branch_5_different_pmid_conflict():
    pid = uuid4()
    assert evaluate_orphan_branch(_make_orphan(project_id=pid, pmid="p2", inv_id="i"), _make_intent(project_id=pid, pmid="p1", inv_id="i")).branch == OrphanReconciliationBranch.BRANCH_5_DIFFERENT_PMID_CONFLICT

def test_reconciliation_branch_6_terminal_state_conflict():
    pid = uuid4()
    assert evaluate_orphan_branch(_make_orphan(project_id=pid, inv_id="i"), _make_intent(project_id=pid, status="FAILED_PERMANENT", pmid=None, inv_id="i")).branch == OrphanReconciliationBranch.BRANCH_6_TERMINAL_STATE_CONFLICT

def test_reconciliation_branch_7_valid_claim_path():
    pid = uuid4()
    res = evaluate_orphan_branch(_make_orphan(intent_id="i7", project_id=pid, pmid="p7", inv_id="i", status="PENDING"), _make_intent(intent_id="i7", project_id=pid, status="DISPATCHING", pmid=None, inv_id="i"))
    assert res.branch == OrphanReconciliationBranch.BRANCH_7_VALID_CLAIM_PATH and res.requires_cas_execution is True

def test_reconciliation_branch_8_unexpected_state_fallback():
    pid = uuid4()
    assert evaluate_orphan_branch(_make_orphan(project_id=pid, inv_id="i"), _make_intent(project_id=pid, status="UNKNOWN", pmid=None, inv_id="i")).branch == OrphanReconciliationBranch.BRANCH_8_UNEXPECTED_STATE_CONFLICT

def test_branch_precedence_manual_over_stale():
    pid = uuid4()
    assert evaluate_orphan_branch(_make_orphan(project_id=pid, inv_id="old"), _make_intent(project_id=pid, status="RESOLVED_MANUALLY", inv_id="new")).branch == OrphanReconciliationBranch.BRANCH_2_MANUAL_RESOLUTION_CONFLICT


@pytest.mark.asyncio
async def test_create_intent_pre_dispatch_defaults():
    session = AsyncMock(add=MagicMock())
    repo = DispatchIntentRepository(session)
    data = DispatchIntentCreate(
        intent_id="i_new", token_id="t_new", project_id=uuid4(), customer_id=uuid4(),
        channel="whatsapp", takeover_version=0, payload_hash="h_new", idempotency_key="k_new",
    )
    res = await repo.create_intent(data)
    assert res.status == "AUTHORIZED" and res.delivery_status == "PENDING" and res.dispatch_phase == "AUTHORIZED"
    assert res.last_invocation_id is None and res.lease_token is None and res.provider_message_id is None


@pytest.mark.asyncio
async def test_claim_lease_predicates_and_distinct_tokens():
    """Mocked session test for server-side invocation_id/lease_token & reclaim SQL."""
    session = AsyncMock(execute=AsyncMock(return_value=MagicMock(rowcount=1)))
    repo = DispatchIntentRepository(session)
    repo.get_by_intent_id = AsyncMock(return_value=_make_intent())

    acq1, _ = await repo.claim_lease("i1", uuid4(), 1, "worker_1")
    sql_str = str(session.execute.call_args[0][0])
    assert "lease_expires_at <=" in sql_str and "attempt_count <" in sql_str and "provider_message_id IS NULL" in sql_str
    map1 = {c.name: getattr(v, "value", v) for c, v in session.execute.call_args[0][0]._values.items()}

    acq2, _ = await repo.claim_lease("i1", uuid4(), 1, "worker_1")
    map2 = {c.name: getattr(v, "value", v) for c, v in session.execute.call_args[0][0]._values.items()}

    acq3, _ = await repo.claim_lease("i1", uuid4(), 1, "worker_2")
    map3 = {c.name: getattr(v, "value", v) for c, v in session.execute.call_args[0][0]._values.items()}

    assert acq1 and acq2 and acq3
    assert len({map1["last_invocation_id"], map2["last_invocation_id"], map3["last_invocation_id"]}) == 3
    assert len({map1["lease_token"], map2["lease_token"], map3["lease_token"]}) == 3
    assert map1["worker_id"] == "worker_1" and map3["worker_id"] == "worker_2"
    assert map1["worker_id"] not in (map1["last_invocation_id"], map1["lease_token"])


@pytest.mark.asyncio
async def test_execute_branch_7_cas_with_lease_token_fencing():
    """Mocked session test verifying CAS validates invocation_id & lease_token and fails on stale."""
    session = AsyncMock(execute=AsyncMock(return_value=MagicMock(rowcount=1)))
    repo = DispatchIntentRepository(session)
    repo.get_by_intent_id = AsyncMock(return_value=_make_intent(intent_id="i7", status="DELIVERY_CONFIRMED"))

    res = await repo.execute_branch_7_cas("i7", uuid4(), "inv_1", "pmid_new", datetime.now(timezone.utc), expected_lease_token="tok_1")
    assert res.status == "DELIVERY_CONFIRMED"
    stmt = session.execute.call_args[0][0]
    sql_str = str(stmt)
    assert "lease_token =" in sql_str and "last_invocation_id =" in sql_str
    set_vals = {c.name: getattr(v, "value", v) for c, v in stmt._values.items()}
    assert set_vals.get("lease_token") is None and set_vals.get("worker_id") is None

    session.execute.return_value = MagicMock(rowcount=0)
    with pytest.raises(CASPreconditionFailedError):
        await repo.execute_branch_7_cas("i7", uuid4(), "inv_stale", "pmid_new", datetime.now(timezone.utc), expected_lease_token="tok_stale")


@pytest.mark.asyncio
async def test_update_status_fencing_and_rejection():
    session = AsyncMock(execute=AsyncMock(return_value=MagicMock(rowcount=1)))
    repo = DispatchIntentRepository(session)
    repo.get_by_intent_id = AsyncMock(return_value=_make_intent(status="FAILED"))

    with pytest.raises(ValueError, match="expected_lease_token"):
        await repo.update_status("i1", "", DispatchIntentStatus.FAILED)
    with pytest.raises(ValueError, match="not allowed"):
        await repo.update_status("i1", "tok_valid", DispatchIntentStatus.DELIVERY_CONFIRMED)

    res = await repo.update_status("i1", "tok_valid", DispatchIntentStatus.FAILED)
    assert res.status == "FAILED"
    sql_str = str(session.execute.call_args[0][0])
    assert "lease_token" in sql_str and "status" in sql_str

    session.execute.return_value = MagicMock(rowcount=0)
    with pytest.raises(CASPreconditionFailedError):
        await repo.update_status("i1", "tok_stale", DispatchIntentStatus.FAILED)


@pytest.mark.asyncio
async def test_reconcile_orphan_caller_owned_semantics():
    session = AsyncMock()
    service = OrphanReconciliationService(session)
    pid = uuid4()
    orphan = _make_orphan(orphan_id="o1", intent_id="i1", project_id=pid)
    intent = _make_intent(intent_id="i1", project_id=pid, status="DISPATCHING", pmid=None, lease_tok="tok_1")

    service.repository.get_orphan_by_id_for_update = AsyncMock(return_value=orphan)
    service.repository.get_intent_by_id_for_update = AsyncMock(return_value=intent)
    service.repository.execute_branch_7_cas = AsyncMock(return_value=intent)
    service.repository.update_orphan_status = AsyncMock(return_value=orphan)
    service.repository.create_audit_entry = AsyncMock()

    res = await service.reconcile_orphan("o1")
    assert res.branch == OrphanReconciliationBranch.BRANCH_7_VALID_CLAIM_PATH
    session.flush.assert_called_once()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_intent_quarantine():
    session = AsyncMock()
    service = OrphanReconciliationService(session)
    intent = _make_intent(intent_id="i1", status="DISPATCHING", lease_tok="tok_1")
    service._resolve_customer_control = AsyncMock(return_value=(1, True))
    service._check_provider_status = AsyncMock(return_value=ProviderVerificationStatus(is_unverifiable=True))
    service.repository.create_quarantine_record = AsyncMock()
    service.repository.update_status = AsyncMock()

    dec = await service.reconcile_intent(intent, force_quarantine=True)
    assert dec.intent_id == "i1"
    service.repository.create_quarantine_record.assert_called_once()


def test_normal_import_registration_and_fk_resolution():
    """Verify app.db.models registers ai_consumed_tokens and resolves AIDispatchIntent FK."""
    import app.db.models  # noqa: F401
    from app.core.database import Base

    assert "ai_consumed_tokens" in Base.metadata.tables
    assert "ai_dispatch_intents" in Base.metadata.tables

    token_fks = [fk for fk in AIDispatchIntent.__table__.foreign_keys if fk.parent.name == "token_id"]
    assert len(token_fks) == 1
    assert token_fks[0].target_fullname == "ai_consumed_tokens.token_id"
    assert token_fks[0].column.table.name == "ai_consumed_tokens"
