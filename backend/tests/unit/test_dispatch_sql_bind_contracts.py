"""AUTH-017.10.1 regression tests for SQLAlchemy text() bind parsing in message_dispatch_protocol.py.

Uses real SQLAlchemy postgresql.dialect() compilation and construct_params() to prove
no unintended bind parameters (such as ':r') exist, while preserving byte-for-byte
dispatch identity, retry-generation, claim, idempotency, and fencing contracts.
"""

import ast
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from app.services.message_dispatch_protocol import build_dispatch_id


PROTOCOL_PATH = Path(__file__).resolve().parents[2] / "app" / "services" / "message_dispatch_protocol.py"

EXPECTED_BIND_PARAMS_BY_ORDER = [
    {"base_dispatch_id", "lease_owner", "lease_sec", "mid", "pid"},  # atomic_claim_message_dispatch
    {"mid", "pid"},  # diag_sql
    {"mid", "pid"},  # unauthorized queued fail update
    {"ext_id", "mid", "patch", "pid", "token"},  # fenced_complete_message_dispatch
    {"err_msg", "mid", "new_status", "patch", "pid", "token"},  # fenced_fail_message_dispatch
    {"lease_sec", "mid", "pid", "reason"},  # atomic_claim_recovery_lease
    {"mid", "patch", "pid", "reason", "token"},  # fenced_escalate_to_manual_review
    {"base_dispatch_id", "mid", "patch", "pid"},  # authorize_manual_review_retry
    {"mid", "patch", "pid", "token"},  # fenced_requeue_message
]


def _extract_text_sql_literals():
    src = PROTOCOL_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    literals = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "text":
            assert node.args, f"text() call at line {node.lineno} has no arguments"
            arg = node.args[0]
            assert isinstance(arg, ast.Constant) and isinstance(arg.value, str), (
                f"text() call at line {node.lineno} must use a static string literal (no f-string interpolation)"
            )
            literals.append((node.lineno, arg.value))
    literals.sort(key=lambda item: item[0])
    return literals


def test_01_all_text_statements_compile_without_spurious_bind_params():
    dialect = postgresql.dialect()
    literals = _extract_text_sql_literals()
    assert len(literals) == len(EXPECTED_BIND_PARAMS_BY_ORDER)

    for (lineno, sql_str), expected_params in zip(literals, EXPECTED_BIND_PARAMS_BY_ORDER):
        assert "':r'" not in sql_str, f"Ambiguous ':r' literal found in text() at line {lineno}"
        compiled = text(sql_str).compile(dialect=dialect)
        assert "r" not in compiled.params, f"Spurious bind parameter 'r' compiled at line {lineno}"
        assert set(compiled.params.keys()) == expected_params, (
            f"Unexpected bind params at line {lineno}: {set(compiled.params.keys())} != {expected_params}"
        )


def test_02_atomic_claim_construct_params_succeeds_with_exact_caller_params():
    dialect = postgresql.dialect()
    _, claim_sql = _extract_text_sql_literals()[0]
    compiled = text(claim_sql).compile(dialect=dialect)
    assert "chr(58) || 'r'" in str(compiled)

    pid = str(uuid4())
    mid = str(uuid4())
    supplied = {
        "mid": mid,
        "pid": pid,
        "base_dispatch_id": build_dispatch_id(pid, mid),
        "lease_owner": "sync_api:test",
        "lease_sec": "60",
    }
    bound = compiled.construct_params(supplied)
    for k, v in supplied.items():
        assert bound[k] == v


def test_03_retry_identity_byte_for_byte_equivalence():
    pid = uuid4()
    mid = uuid4()
    base = f"disp:{pid}:{mid}"

    assert build_dispatch_id(pid, mid) == base
    assert build_dispatch_id(pid, mid, retry_generation=0) == base
    assert build_dispatch_id(pid, mid, retry_generation=None) == base

    for gen in (1, 2, 10):
        # PostgreSQL expression: CAST(:base_dispatch_id AS text) || chr(58) || 'r' || (extra_data->>'retry_generation')
        pg_rendered = base + chr(58) + "r" + str(gen)
        assert pg_rendered == build_dispatch_id(pid, mid, retry_generation=gen)
        assert pg_rendered == f"{base}:r{gen}"
