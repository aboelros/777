"""Owner-scoped beta review. The admin router authenticates the reviewer.

Writes and the append-only audit record share one transaction. A caller must
commit both or roll back both. No provider calls or message dispatch occur here.
"""
from datetime import datetime, timedelta
import json
from uuid import UUID

from sqlalchemy import text

from app.domains.admin.models import AdminAuditLog
from app.services.beta_quota import (
    REVIEW_AFTER, RESOURCES, counts, opening_ready, receipt_id, with_opening, write_ledger,
)
from app.services.subscription_service import SubscriptionService


class ReviewNotFound(Exception):
    """No beta subscription exists for this owner."""


class ReviewConflict(Exception):
    """The referenced case or opening is no longer actionable."""


async def _load(db, owner, *, lock):
    # The platform-admin dependency has already authorized the target owner.
    await db.execute(text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(owner)})
    query = """
        SELECT id, user_id, started_at, expires_at, trial_ends_at, extra_data
          FROM public.subscriptions
         WHERE user_id=:uid AND extra_data->>'plan'='beta_trial'
    """
    if lock:
        query += " FOR UPDATE"
    row = (await db.execute(text(query), {"uid": owner})).mappings().one_or_none()
    if not row:
        raise ReviewNotFound("Beta subscription not found")
    now = await db.scalar(text("SELECT clock_timestamp()"))
    frozen = "opening" in row["extra_data"].get("quota_v1", {})
    data = await with_opening(db, row, now)
    return row, now, data["quota_v1"], frozen


def _revision(sid, opening):
    return receipt_id(f"{sid}:" + json.dumps(opening, sort_keys=True, separators=(",", ":")))


def _cases(sid, ledger, now):
    for key, entry in ledger.get("ai_requests", {}).items():
        if entry["state"] == "confirmed":
            continue
        at = datetime.fromisoformat(entry["at"])
        if entry["state"] != "uncertain" and at > now - REVIEW_AFTER:
            continue
        project, operation = key.split(":", 1)
        case_id = receipt_id(f"{sid}:{key}:{entry['token']}")
        yield case_id, UUID(project), operation, entry


def _report(row, now, ledger, frozen):
    sid = row["id"]
    opening = ledger["opening"]
    end = min(d for d in (row["started_at"] + timedelta(days=7),
                           row["expires_at"], row["trial_ends_at"]) if d)
    cases = []
    for case_id, project, operation, entry in _cases(sid, ledger, now):
        # Only disclose internal correlation IDs. Legacy external identifiers
        # and reservation tokens stay in the database.
        try:
            reference = str(UUID(operation.removeprefix("assistant:")))
        except ValueError:
            reference = None
        cases.append({"case_id": case_id, "project_id": str(project),
                      "source": "assistant" if operation.startswith("assistant:") else "inbound",
                      "reference": reference, "state": entry["state"], "at": entry["at"],
                      "age_seconds": int((now - datetime.fromisoformat(entry["at"])).total_seconds())})
    return {
        "subscription_id": str(sid), "owner_id": str(row["user_id"]),
        "trial_end": end.isoformat(), "expired": now >= end,
        "frozen": frozen, "revision": _revision(sid, opening) if frozen else None,
        "opening": {**opening, "review": opening["review"] if opening_ready(opening) else "pending"},
        "usage": {key: counts({"quota_v1": ledger}, key, now) for key in RESOURCES},
        "ai_cases": sorted(cases, key=lambda case: -case["age_seconds"]),
    }


async def inspect_quota(db, owner):
    return _report(*await _load(db, owner, lock=False))


async def _audit(db, actor, owner, action, **details):
    item = AdminAuditLog(actor_id=str(actor), action=action, target=str(owner),
                         outcome="success", safe_metadata=details)
    db.add(item)
    await db.flush()
    return str(item.id)


async def freeze_opening(db, owner, actor):
    row, now, ledger, frozen = await _load(db, owner, lock=True)
    if not frozen:
        await write_ledger(db, row["id"], ledger)
        await _audit(db, actor, owner, "BETA_OPENING_FROZEN",
                     subscription_id=str(row["id"]), opening=ledger["opening"])
    return _report(row, now, ledger, True)


async def verify_opening(db, owner, actor, decision):
    row, now, ledger, frozen = await _load(db, owner, lock=True)
    opening = ledger["opening"]
    if not frozen or _revision(row["id"], opening) != decision.revision:
        raise ReviewConflict("Refresh and review the frozen opening balance")
    before = {r: opening[r] for r in RESOURCES}
    # Never modify individual operations, expiry, tier, allowance, or overage.
    after = {r: getattr(decision, r) for r in RESOURCES}
    opening.update(after, review="verified", version=2,
                   sequence=opening.get("sequence", 0) + 1, verified_at=now.isoformat())
    await write_ledger(db, row["id"], ledger)
    audit_id = await _audit(db, actor, owner, "BETA_OPENING_VERIFIED",
                            subscription_id=str(row["id"]), before=before, after=after,
                            revision=decision.revision, evidence_ref=decision.evidence_ref,
                            cutoff=opening.get("cutoff"))
    return {"audit_id": audit_id, **_report(row, now, ledger, True)}


async def resolve_ai(db, owner, actor, decision):
    row, now, ledger, _ = await _load(db, owner, lock=True)
    for case_id, project, operation, entry in _cases(row["id"], ledger, now):
        if case_id != decision.case_id:
            continue
        # Confirm current ownership before using the original operation identity.
        await db.execute(text("SELECT set_config('app.current_project_id', :p, true)"), {"p": str(project)})
        if await db.scalar(text("SELECT owner_id FROM projects WHERE id=:p"), {"p": project}) != owner:
            raise ReviewConflict("Project ownership has changed")
        accepted = decision.outcome == "generation_succeeded"
        await SubscriptionService(db).reconcile_usage(
            project, "ai_requests", operation, entry["token"], accepted=accepted)
        action = "BETA_AI_CONFIRMED" if accepted else "BETA_AI_RELEASED"
        audit_id = await _audit(db, actor, owner, action, subscription_id=str(row["id"]),
                                project_id=str(project), case_id=case_id, previous=entry["state"],
                                observed_at=entry["at"], evidence_ref=decision.evidence_ref,
                                outcome_evidence=decision.outcome)
        return {"case_id": case_id, "audit_id": audit_id,
                "state": "confirmed" if accepted else "released"}
    raise ReviewConflict("Case is closed, stale, or not eligible for review")
