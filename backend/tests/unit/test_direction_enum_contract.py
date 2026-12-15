"""AUTH-017.3.3 Direction Enum Contract & Regression Tests.

Verifies that all raw SQL queries against public.messages.direction use the declared
PostgreSQL messagedirection enum values ('OUTBOUND', 'INBOUND'), and tests outbound
claim, inbound rejection, concurrent claim exclusion, stale fencing, and retry generation.

Note: Live PostgreSQL execution is mocked in unit tests when no isolated local PG DB is available.
"""

from pathlib import Path
import re
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.domains.messages.models import Message, MessageDirection
from app.services.message_dispatch_protocol import (
    atomic_claim_message_dispatch,
    authorize_manual_review_retry,
    build_dispatch_id,
    fenced_complete_message_dispatch,
)


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_01_sqlalchemy_model_and_migration_use_uppercase_enum_values():
    assert [m.name for m in MessageDirection] == ["INBOUND", "OUTBOUND"]
    assert list(Message.direction.type.enums) == ["INBOUND", "OUTBOUND"]


def test_02_no_lowercase_direction_enum_literals_in_backend_app_sql():
    app_dir = REPO_ROOT / "backend" / "app"
    violations = []
    for py_file in app_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8", errors="ignore")
        for idx, line in enumerate(text.splitlines(), 1):
            if re.search(r"direction\s*(=|!=|<>|IN)\s*['\"](outbound|inbound)['\"]", line):
                violations.append(f"{py_file.relative_to(REPO_ROOT).as_posix()}:{idx}: {line.strip()}")
    assert violations == []


def test_03_dispatch_protocol_and_sweeper_sql_use_uppercase_outbound():
    proto_src = (REPO_ROOT / "backend" / "app" / "services" / "message_dispatch_protocol.py").read_text(encoding="utf-8")
    core_src = (REPO_ROOT / "backend" / "app" / "workers" / "tasks" / "core.py").read_text(encoding="utf-8")
    assert "AND direction = 'OUTBOUND'" in proto_src
    assert "WHERE direction = 'OUTBOUND'" in core_src


@pytest.mark.asyncio
async def test_04_outbound_claim_succeeds_and_inbound_is_rejected():
    pid, mid_out, mid_in = uuid4(), uuid4(), uuid4()

    async def _exec(stmt, params=None):
        sql = str(stmt)
        if "RETURNING id" in sql:
            assert "direction = 'OUTBOUND'" in sql
            if params["mid"] == str(mid_out):
                return MagicMock(fetchone=MagicMock(return_value=(
                    mid_out, pid, "whatsapp", "whatsapp", "hi", {}, {}, 1, f"disp:{pid}:{mid_out}", 1700000060000
                )))
            return MagicMock(fetchone=MagicMock(return_value=None))
        if "SELECT status, direction, sender, extra_data" in sql:
            return MagicMock(fetchone=MagicMock(return_value=("queued", "INBOUND", {"type": "human", "user_id": "u1"}, {})))
        return MagicMock()

    db = MagicMock(execute=_exec, commit=AsyncMock())

    with patch("app.services.subscription_service.SubscriptionService.dispatch_quota", AsyncMock()) as quota:
        ok_out, claimed_out, reason_out = await atomic_claim_message_dispatch(db, pid, mid_out, "worker-1")
        quota.assert_awaited_once_with(pid, mid_out)
    assert ok_out is True and reason_out is None and claimed_out["fencing_token"] == 1

    ok_in, claimed_in, reason_in = await atomic_claim_message_dispatch(db, pid, mid_in, "worker-1")
    assert ok_in is False and claimed_in is None and reason_in == "durable_dispatch_authorization_required"


@pytest.mark.asyncio
async def test_05_concurrent_claims_stale_fencing_and_retry_generation():
    pid, mid = uuid4(), uuid4()
    state = {"status": "queued", "fencing_token": 0, "retry_generation": 0}

    async def _exec(stmt, params=None):
        sql = str(stmt)
        if "RETURNING id" in sql and "status = 'sending'" in sql:
            if state["status"] == "queued":
                state["status"] = "sending"
                state["fencing_token"] += 1
                gen = state["retry_generation"]
                disp = build_dispatch_id(pid, mid, retry_generation=gen)
                return MagicMock(fetchone=MagicMock(return_value=(
                    mid, pid, "whatsapp", "whatsapp", "hi", {}, {}, state["fencing_token"], disp, 1700000060000
                )))
            return MagicMock(fetchone=MagicMock(return_value=None))
        if "SELECT status, direction, sender, extra_data" in sql:
            return MagicMock(fetchone=MagicMock(return_value=(state["status"], "OUTBOUND", {"type": "human", "user_id": "u1"}, {})))
        if "SET status = 'sent'" in sql:
            if int(params["token"]) != state["fencing_token"]:
                return MagicMock(fetchone=MagicMock(return_value=None))
            state["status"] = "sent"
            return MagicMock(fetchone=MagicMock(return_value=(mid,)))
        if "SET status = 'queued'" in sql and "status = 'manual_review'" in sql:
            state["status"] = "queued"
            state["fencing_token"] += 1
            state["retry_generation"] += 1
            return MagicMock(fetchone=MagicMock(return_value=(state["fencing_token"], state["retry_generation"])))
        return MagicMock()

    db = MagicMock(execute=_exec, commit=AsyncMock(), rollback=AsyncMock())

    # Competing claims: only first succeeds
    with patch("app.services.subscription_service.SubscriptionService.dispatch_quota", AsyncMock()) as quota:
        ok1, c1, _ = await atomic_claim_message_dispatch(db, pid, mid, "w1")
        quota.assert_awaited_once_with(pid, mid)
    ok2, _, r2 = await atomic_claim_message_dispatch(db, pid, mid, "w2")
    assert ok1 is True and ok2 is False and r2 == "concurrent_lease_active"

    # Simulate manual_review -> retry_generation 1 -> stale token 1 rejected
    state["status"] = "manual_review"
    retry_res = await authorize_manual_review_retry(db, pid, mid, "op-1", "confirmed not sent")
    assert retry_res["retry_generation"] == 1
    assert retry_res["next_dispatch_id"].endswith(":r1")

    stale_done = await fenced_complete_message_dispatch(db, pid, mid, c1["fencing_token"], "ext-stale")
    assert stale_done is False
