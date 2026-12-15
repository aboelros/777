"""Seven-day beta ledger. All mutations serialize on the existing subscription row."""
import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


logger = structlog.get_logger(__name__)


class QuotaDenied(Exception):
    pass


def allowance(row, resource):
    return max(0, min(1000, row["limit_" + resource] or 0))


def eligible(row, now):
    dates = [row[k] for k in ("started_at", "trial_ends_at", "expires_at")]
    status = getattr(row["status"], "value", row["status"])
    if not all(dates) or str(status).lower() != "trial":
        return False
    start, trial, expiry = (d if d.tzinfo else d.replace(tzinfo=timezone.utc) for d in dates)
    return start <= now < min(trial, expiry, start + timedelta(days=7))


RESOURCES = ("ai_requests", "messages")
REVIEW_AFTER = timedelta(minutes=15)
MAX_LEDGER_BYTES = 1024 * 1024


def opening_ready(opening):
    # Older snapshots without a review marker need explicit verification too.
    return opening.get("review") == "verified" or (
        opening.get("review") == "automatic" and not opening.get("flags")
        and all(opening.get(key) == 0 for key in RESOURCES)
    )


def generation_outcome(response):
    """Only explicit non-execution or rejection permits returning capacity."""
    if not isinstance(response, dict):
        return "uncertain"
    if "error" in response:
        if response["error"] in ("limit_exceeded", "rejected", "OpenRouter API key not configured"):
            return "released"
        return "uncertain"
    if response.get("text") or response.get("function_calls") or response.get("sentiment"):
        return "confirmed"
    return "uncertain"


def counts(data, resource, now=None):
    ledger = data.get("quota_v1", {})
    result = {"confirmed": ledger.get("opening", {}).get(resource, 0),
              "reserved": 0, "uncertain": 0, "review_required": 0}
    for entry in ledger.get(resource, {}).values():
        state = entry["state"]
        if state not in ("confirmed", "reserved", "uncertain"):
            raise QuotaDenied("invalid_quota_state")
        result[state] += 1
        if state == "uncertain" or (now and state == "reserved"
                                    and datetime.fromisoformat(entry["at"]) <= now - REVIEW_AFTER):
            result["review_required"] += 1
    result["occupied"] = sum(result[k] for k in ("confirmed", "reserved", "uncertain"))
    return result


def snapshot(data):
    return {resource: counts(data, resource)["occupied"] for resource in RESOURCES}


async def _accepted_history(db, owner, start, cutoff):
    """Count each owned project's accepted rows once, using transaction-local RLS."""
    previous = await db.scalar(text("SELECT current_setting('app.current_project_id',true)"))
    bind = text("SELECT set_config('app.current_project_id', :pid, true)")
    try:
        # Owner-level project discovery. Membership alone does not imply billing ownership.
        await db.execute(bind, {"pid": ""})
        projects = (await db.execute(text("""
            SELECT id FROM projects WHERE owner_id=:owner ORDER BY id
        """), {"owner": owner})).scalars().all()
        total = 0
        for project in projects:
            await db.execute(bind, {"pid": str(project)})
            total += await db.scalar(text("""
                SELECT count(*) FROM messages
                 WHERE project_id=:project AND direction='OUTBOUND'
                   AND status IN ('sent','delivered','read')
                   AND COALESCE(sent_at,created_at) >= :start
                   AND COALESCE(sent_at,created_at) < :cutoff
            """), {"project": project, "start": start, "cutoff": cutoff})
        return total, len(projects)
    finally:
        await db.execute(bind, {"pid": previous or ""})


async def with_opening(db, row, now):
    """Read-only preview until frozen under the subscription lock.

    Legacy usage rows are cumulative snapshots. Collapse duplicate period starts
    by high-water mark. Without event-level evidence an overlapping period is
    provisional, never a claim of exact reconstruction.
    """
    data = row["extra_data"] or {}
    ledger = data.setdefault("quota_v1", {})
    if "opening" in ledger:
        return data
    start = row["started_at"]
    if not start:
        raise QuotaDenied("missing_start")
    ends = [now, start + timedelta(days=7), row["expires_at"], row["trial_ends_at"]]
    prior = [e for r in RESOURCES for e in ledger.get(r, {}).values()]
    ends.extend(datetime.fromisoformat(e["at"]) for e in prior if e.get("at"))
    cutoff = min(d for d in ends if d is not None)
    periods = (await db.execute(text("""
        SELECT period_start, max(period_end) AS period_end, count(*) AS snapshots,
               max(greatest(ai_requests,0)) AS ai, max(greatest(messages_sent,0)) AS sent,
               max(coalesce(updated_at,created_at)) AS last_change
          FROM usage_tracking
         WHERE subscription_id=:sid AND user_id=:owner
           AND period_end > :start AND period_start < :cutoff AND created_at < :cutoff
           AND (ai_requests > 0 OR messages_sent > 0)
         GROUP BY period_start ORDER BY period_start
    """), {"sid": row["id"], "owner": row["user_id"], "start": start,
           "cutoff": cutoff})).mappings().all()
    accepted, projects = await _accepted_history(db, row["user_id"], start, cutoff)
    flags = set()
    if any(not e.get("at") for e in prior):
        flags.add("incomplete_ledger_dates")
    ai = sent = 0
    previous_end = None
    for period in periods:
        if period["snapshots"] > 1:
            flags.add("duplicate_snapshots")
        if previous_end and previous_end > period["period_start"]:
            flags.add("overlapping_periods")
        if (period["period_start"] < start or period["period_end"] > cutoff
                or period["last_change"] >= cutoff):
            flags.add("partial_period")
        previous_end = max(previous_end or period["period_end"], period["period_end"])
        ai += period["ai"]
        sent += period["sent"]
    if sent != accepted:
        flags.add("message_sources_differ")
    if sent or accepted:
        flags.add("historical_messages")
    if ai:
        flags.add("aggregate_ai_history")
    ledger["opening"] = {
        "version": 2, "ai_requests": ai, "messages": max(sent, accepted),
        "cutoff": cutoff.isoformat(), "review": "pending" if flags else "automatic",
        "flags": sorted(flags), "sources": {"periods": len(periods), "projects": projects,
        "ai_requests": ai, "messages_sent": sent, "accepted_outbound": accepted},
    }
    return data


async def write_ledger(db, subscription_id, ledger):
    """Persist only the quota subtree. Caller holds the owner lock and commits."""
    result = await db.execute(text("""
        UPDATE subscriptions SET extra_data = jsonb_set(extra_data, '{quota_v1}', CAST(:body AS jsonb))
        WHERE id = :id
    """), {"id": subscription_id, "body": ledger_body(ledger)})
    if result.rowcount != 1:
        raise QuotaDenied("accounting_unavailable")


def ledger_body(ledger):
    body = json.dumps(ledger, separators=(",", ":"))
    if len(body) > MAX_LEDGER_BYTES:
        raise QuotaDenied("ledger_storage_limit")
    return body


def operation_key(project_id, operation):
    # Keep existing short keys readable, bound external identifiers.
    operation = str(operation)
    if len(json.dumps(operation)) > 130:
        operation = "sha256:" + sha256(operation.encode()).hexdigest()
    return f"{project_id}:{operation}"


def receipt_id(token):
    return sha256(token.encode()).hexdigest()


def check_tenant(db, project_id):
    if not project_id or str(getattr(db, "project_id", project_id)) != str(project_id):
        raise QuotaDenied("tenant_mismatch")


async def bind_worker_billing_owner(db, project_id):
    """Bind a worker only within its current tenant transaction. Preserve existing actors."""
    check_tenant(db, project_id)
    await db.execute(text("""
        SELECT set_config('app.current_user_id', public.current_project_billing_owner()::text, true)
        WHERE current_setting('app.current_project_id', true) = :pid
          AND nullif(current_setting('app.current_user_id', true), '') IS NULL
    """), {"pid": str(project_id)})


async def recover_pending(db, project_id, owner=None):
    """Reconcile only operations backed by matching durable evidence.

    A timeout or crashed generator alone cannot prove rejection. The service
    retains those units for review. No transport is called from recovery.
    """
    from app.services.subscription_service import SubscriptionService
    check_tenant(db, project_id)
    if owner:
        await db.execute(text("SELECT set_config('app.current_user_id', :u, true)"), {"u": str(owner)})
    await db.execute(text("SELECT set_config('app.current_project_id', :pid, true)"), {"pid": str(project_id)})
    if not owner:
        await bind_worker_billing_owner(db, project_id)
    row = (await db.execute(text("""
        SELECT s.extra_data->'quota_v1' AS ledger, clock_timestamp() AS observed
          FROM subscriptions s JOIN projects p ON s.user_id=p.owner_id
         WHERE p.id=:p AND s.extra_data->>'plan'='beta_trial'
           AND s.extra_data ? 'quota_v1'
         FOR UPDATE OF s
    """), {"p": project_id})).mappings().one_or_none()
    if not row:
        return 0
    service = SubscriptionService(db)
    prefix = f"{project_id}:"
    resolved = 0
    for resource in RESOURCES:
        for key, entry in row["ledger"].get(resource, {}).items():
            if not key.startswith(prefix) or entry["state"] == "confirmed":
                continue
            stale = datetime.fromisoformat(entry["at"]) <= row["observed"] - REVIEW_AFTER
            if not stale and entry["state"] == "reserved":
                continue
            operation = key[len(prefix):]
            token = entry["token"]
            if resource == "messages" and operation.startswith("reply:"):
                # Only the exact attempt receipt is evidence. Another message
                # from the same reply (e.g. media) must never settle this unit.
                accepted = await db.scalar(text("""
                    SELECT EXISTS(SELECT FROM messages WHERE project_id=:p
                     AND direction='OUTBOUND' AND status IN ('sent','delivered','read')
                     AND extra_data->>'quota_receipt'=:receipt)
                """), {"p": project_id, "receipt": receipt_id(token)})
                if accepted:
                    await service.reconcile_usage(project_id, resource, operation, token, accepted=True)
                    resolved += 1
                    continue
            if stale and entry["state"] == "reserved" and not operation.startswith("send:"):
                await mutate(db, project_id, resource, operation, "uncertain", token=token)
                logger.warning("Quota operation requires verified outcome", project_id=str(project_id),
                               resource=resource, operation=operation)
    return resolved


async def mutate(db, project_id, resource, operation, outcome=None, *, token=None, expected_owner=None):
    """Caller owns transaction. A retained uncertain entry also occupies one unit."""
    if not project_id or resource not in ("messages", "ai_requests"):
        raise QuotaDenied("missing_identity")
    check_tenant(db, project_id)
    await db.execute(text("SELECT set_config('app.current_project_id', :pid, true)"),
                     {"pid": str(project_id)})
    if expected_owner:
        await db.execute(text("SELECT set_config('app.current_user_id', :u, true)"),
                         {"u": str(expected_owner)})
    else:
        await bind_worker_billing_owner(db, project_id)
    owner = await db.scalar(text("SELECT owner_id FROM projects WHERE id = :p"),
                            {"p": project_id})
    if not owner or (expected_owner and str(owner) != str(expected_owner)):
        raise QuotaDenied("missing_owner")
    await db.execute(text("SELECT set_config('app.current_user_id', :u, true)"),
                     {"u": str(owner)})
    row = (await db.execute(text("""
        SELECT id, user_id, status::text AS status, started_at, expires_at, trial_ends_at,
               limit_messages, limit_ai_requests, extra_data
        FROM subscriptions WHERE user_id = :owner FOR UPDATE
    """), {"owner": owner})).mappings().one_or_none()
    if not row:
        raise QuotaDenied("missing_subscription")
    data = row["extra_data"] or {}
    now = await db.scalar(text("SELECT clock_timestamp()"))
    if data.get("plan") != "beta_trial":
        if not outcome and (row["status"].lower() not in ("active", "trial")
                            or (row["expires_at"] and now >= row["expires_at"])
                            or (row["status"].lower() == "trial" and
                                (not row["trial_ends_at"] or now >= row["trial_ends_at"]))):
            raise QuotaDenied("inactive")
        return None  # legacy plan retains its existing accounting
    if not operation:
        raise QuotaDenied("missing_operation")
    if outcome is None and not eligible(row, now):
        raise QuotaDenied("expired")
    initializing = "opening" not in data.get("quota_v1", {})
    data = await with_opening(db, row, now)
    ledger = data["quota_v1"]
    if initializing:
        # Also freeze a balance that already exhausts capacity at cutover.
        await write_ledger(db, row["id"], ledger)
    entries = ledger.setdefault(resource, {})
    key = operation_key(project_id, operation)
    entry = entries.get(key)
    if outcome is None:
        if not opening_ready(ledger["opening"]):
            raise QuotaDenied("opening_review_required")
        if entry:
            # An existing-message retry already won the message-row fencing update.
            if token and entry["state"] == "reserved" and token == entry["token"]:
                return token
            raise QuotaDenied(entry["state"])
        if ledger["opening"][resource] + len(entries) >= allowance(row, resource):
            raise QuotaDenied("quota_exhausted")
        if (resource == "ai_requests" and not str(operation).startswith("assistant:")
                and ledger["opening"]["messages"] + len(ledger.get("messages", {})) >= allowance(row, "messages")):
            raise QuotaDenied("messages_exhausted")
        token = token or uuid4().hex
        entries[key] = {"state": "reserved", "token": token, "at": now.isoformat()}
    else:
        if outcome not in ("confirmed", "released", "uncertain"):
            raise ValueError(outcome)
        if not entry or entry["state"] == "confirmed":
            return
        if not token or token != entry["token"]:
            raise QuotaDenied("stale_reservation")
        if outcome == "released":
            del entries[key]
        elif outcome == "confirmed":
            # Retain idempotency identity, discard transient lease data.
            entries[key] = {"state": "confirmed"}
        else:
            entry["state"] = outcome
    await write_ledger(db, row["id"], ledger)
    return token


class BetaMeter:
    """One operation per instance. Never commit a caller's unrelated ORM work."""

    def __init__(self, db, project_id, resource, operation):
        check_tenant(db, project_id)
        self.bind = db.bind
        self.args = project_id, resource, operation
        self.token = None
        self.owner = None
        self.actor = None

    def authorizes(self, user_id):
        return bool(self.token and self.args[1] == "ai_requests" and self.owner and self.owner == user_id)

    async def reserve(self):
        async with AsyncSession(self.bind) as session, session.begin():
            if self.actor:
                await session.execute(text("SELECT set_config('app.current_user_id', :u, true)"),
                                      {"u": str(self.actor)})
            if self.args[1] == "ai_requests":
                await recover_pending(session, self.args[0], self.owner)
            try:
                token = await mutate(session, *self.args, expected_owner=self.owner)
            except QuotaDenied as exc:
                # Preserve settled receipts even if this new operation is denied.
                denial = exc
            else:
                denial = None
        if denial:
            raise denial
        self.token = token
        return token

    async def generate(self, primary, fallback, owner, **kwargs):
        """One reservation covers provider retries and model fallback."""
        if not owner:
            raise QuotaDenied("missing_owner")
        self.owner = owner
        await self.reserve()
        options = dict(kwargs, user_id=owner)
        if self.token:
            options["quota_meter"] = self
        uncertain = False
        for client in (primary, fallback):
            if client is None:
                continue
            try:
                response = await client.generate_response(**options)
            except Exception as exc:
                response = {"error": type(exc).__name__}
                uncertain = True
            state = generation_outcome(response)
            if isinstance(response, dict) and response.get("error") == "limit_exceeded":
                await self.settle("uncertain" if uncertain else "released")
                raise QuotaDenied("quota_exhausted")
            if state == "confirmed":
                await self.settle("confirmed")
                return client, response
            uncertain |= state == "uncertain"
            options["use_functions"] = False
        await self.settle("uncertain" if uncertain else "released")
        return None, {"status": "uncertain" if uncertain else "error", "reason": "generation_failed"}

    async def settle(self, outcome):
        if self.token:
            async with AsyncSession(self.bind) as session, session.begin():
                if self.actor:
                    await session.execute(text("SELECT set_config('app.current_user_id', :u, true)"),
                                          {"u": str(self.actor)})
                await mutate(session, *self.args, outcome, token=self.token, expected_owner=self.owner)
