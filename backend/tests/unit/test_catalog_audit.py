"""
Unit tests for PostgreSQL System Catalog Auditor (AUTH-007B / AUDIT-001-02).

All tests execute strictly offline with mocked AsyncSession objects (zero live PostgreSQL connections).
Verifies RLS enablement, force-RLS, tenant isolation policies, least-privilege role boundaries
(including rolbypassrls), trigger suppression, SECDEF baseline attestation, and fail-closed None handling.
"""

from unittest.mock import AsyncMock, MagicMock
import pytest
from app.domains.ai.dispatch.catalog_audit import (
    AuditStatus,
    PostgreSQLCatalogAuditor,
    TARGET_DISPATCH_TABLES,
    EXPECTED_ROLE_PRIVILEGES,
)


def _build_mock_catalog_session(
    class_results=None, policy_results=None, priv_results=None,
    roles_results=None, trigger_results=None, proc_results=None,
):
    """Construct mock AsyncSession with configurable system catalog query results (no live DB)."""
    session = AsyncMock()
    if class_results is None:
        class_results = [(t, True, True) for t in TARGET_DISPATCH_TABLES]
    if policy_results is None:
        policy_results = [(t, f"rls_{t}_tenant", "project_id = NULLIF(current_setting('app.current_project_id', true), '')::uuid", "") for t in TARGET_DISPATCH_TABLES]
    if priv_results is None:
        priv_results = [(t, "automio_app", p) for t, privs in EXPECTED_ROLE_PRIVILEGES.items() for p in privs]
    if roles_results is None:
        roles_results = [("automio_app", False, False, False, True, False)]
    if trigger_results is None:
        trigger_results = []
    if proc_results is None:
        proc_results = [
            ("auth_lookup_user_by_email", "public", True, "postgres", "p_email text", ["search_path=pg_catalog, public, pg_temp"], False),
            ("verify_developer_app_key", "public", True, "postgres", "p_api_key text", ["search_path=pg_catalog, public, pg_temp"], False),
        ]

    session.execute.side_effect = [
        MagicMock(fetchall=MagicMock(return_value=class_results)),
        MagicMock(fetchall=MagicMock(return_value=policy_results)),
        MagicMock(fetchall=MagicMock(return_value=priv_results)),
        MagicMock(fetchall=MagicMock(return_value=roles_results)),
        MagicMock(fetchall=MagicMock(return_value=trigger_results)),
        MagicMock(fetchall=MagicMock(return_value=proc_results)),
    ]
    return session


@pytest.mark.asyncio
async def test_offline_unverified_fallback_when_session_none():
    """Verify deterministic UNVERIFIED classification when session is None (mocked offline)."""
    report = await PostgreSQLCatalogAuditor.audit_system_catalog(None)
    assert report.is_offline is True
    assert report.overall_status == AuditStatus.UNVERIFIED
    assert len(report.tables) == 4
    for t_name in TARGET_DISPATCH_TABLES:
        assert report.tables[t_name].status == AuditStatus.UNVERIFIED


@pytest.mark.asyncio
async def test_audit_system_catalog_all_pass():
    """Verify clean PASS when all security invariants and baseline SECDEF functions match (mocked session)."""
    session = _build_mock_catalog_session()
    report = await PostgreSQLCatalogAuditor.audit_system_catalog(session)
    assert report.is_offline is False
    assert report.overall_status == AuditStatus.PASS
    assert len(report.findings) == 0
    for t_name in TARGET_DISPATCH_TABLES:
        audit = report.tables[t_name]
        assert audit.status == AuditStatus.PASS
        assert audit.rls_enabled and audit.rls_forced and audit.privileges_valid


@pytest.mark.asyncio
async def test_audit_system_catalog_table_and_privilege_failures():
    """Verify audit fails on missing table, unforced RLS, forbidden DELETE, or PUBLIC grants (mocked session)."""
    # 1. Missing table
    s1 = _build_mock_catalog_session(class_results=[(t, True, True) for t in TARGET_DISPATCH_TABLES[:-1]])
    r1 = await PostgreSQLCatalogAuditor.audit_system_catalog(s1)
    assert r1.overall_status == AuditStatus.FAIL and TARGET_DISPATCH_TABLES[-1] in r1.findings[0]

    # 2. RLS not forced
    s2 = _build_mock_catalog_session(class_results=[(t, True, i != 0) for i, t in enumerate(TARGET_DISPATCH_TABLES)])
    r2 = await PostgreSQLCatalogAuditor.audit_system_catalog(s2)
    assert r2.overall_status == AuditStatus.FAIL and any("RLS not forced" in f for f in r2.findings)

    # 3. DELETE granted
    p_bad = [(t, "automio_app", p) for t, privs in EXPECTED_ROLE_PRIVILEGES.items() for p in privs] + [(TARGET_DISPATCH_TABLES[0], "automio_app", "DELETE")]
    s3 = _build_mock_catalog_session(priv_results=p_bad)
    r3 = await PostgreSQLCatalogAuditor.audit_system_catalog(s3)
    assert r3.overall_status == AuditStatus.FAIL and any("DELETE privilege improperly granted" in f for f in r3.findings)

    # 4. PUBLIC access
    p_pub = [(t, "automio_app", p) for t, privs in EXPECTED_ROLE_PRIVILEGES.items() for p in privs] + [(TARGET_DISPATCH_TABLES[0], "PUBLIC", "SELECT")]
    s4 = _build_mock_catalog_session(priv_results=p_pub)
    r4 = await PostgreSQLCatalogAuditor.audit_system_catalog(s4)
    assert r4.overall_status == AuditStatus.FAIL and any("Unintended PUBLIC privileges" in f for f in r4.findings)


@pytest.mark.parametrize("param_idx,catalog_name", [
    (0, "pg_class"), (1, "pg_policies"), (2, "table_privileges"),
    (3, "pg_roles"), (4, "pg_trigger"), (5, "pg_proc"),
])
def test_audit_catalog_none_inputs_fail_closed(param_idx, catalog_name):
    """Verify audit fails closed when any catalog query result is None (mocked evaluation)."""
    args = [
        {t: (True, True) for t in TARGET_DISPATCH_TABLES},
        {t: [(t, "pol", "app.current_project_id", "")] for t in TARGET_DISPATCH_TABLES},
        {t: {"automio_app": list(EXPECTED_ROLE_PRIVILEGES[t])} for t in TARGET_DISPATCH_TABLES},
        [("automio_app", False, False, False, True, False)],
        [],
        [("auth_lookup_user_by_email", "public", True, "postgres", "p_email text", ["search_path=pg_catalog, public, pg_temp"], False)],
    ]
    args[param_idx] = None
    report = PostgreSQLCatalogAuditor._evaluate_audit_results(*args)
    assert report.overall_status == AuditStatus.FAIL
    assert any(f"missing/unverified for {catalog_name}" in f for f in report.findings)


@pytest.mark.parametrize("role_row,err_snippet", [
    (("automio_app", True, False, False, True, False), "super=True"),
    (("automio_app", False, True, False, True, False), "createrole=True"),
    (("automio_app", False, False, True, True, False), "createdb=True"),
    (("automio_app", False, False, False, False, False), "canlogin=False"),
    (("automio_app", False, False, False, True, True), "bypassrls=True"),
    (("automio_app", False, False, False, True), "incomplete (<6 columns"),
])
def test_audit_catalog_role_boundaries_fail_closed(role_row, err_snippet):
    """Verify role audit fails closed on privilege escalation or incomplete catalog row (mocked evaluation)."""
    report = PostgreSQLCatalogAuditor._evaluate_audit_results(
        {t: (True, True) for t in TARGET_DISPATCH_TABLES},
        {t: [(t, "pol", "app.current_project_id", "")] for t in TARGET_DISPATCH_TABLES},
        {t: {"automio_app": list(EXPECTED_ROLE_PRIVILEGES[t])} for t in TARGET_DISPATCH_TABLES},
        role_rows=[role_row], trigger_rows=[], proc_rows=[],
    )
    assert report.overall_status == AuditStatus.FAIL and report.role_valid is False
    assert any(err_snippet in f for f in report.findings)


@pytest.mark.parametrize("role_rows,err_snippet", [
    ([], "expected 1 matching role, found 0"),
    ([("automio_app", False, False, False, True, False), ("automio_app", False, False, False, True, False)], "expected 1 matching role, found 2"),
])
def test_audit_catalog_role_missing_and_ambiguous(role_rows, err_snippet):
    """Verify role audit fails closed on missing or duplicate automio_app roles (mocked evaluation)."""
    report = PostgreSQLCatalogAuditor._evaluate_audit_results(
        {t: (True, True) for t in TARGET_DISPATCH_TABLES},
        {t: [(t, "pol", "app.current_project_id", "")] for t in TARGET_DISPATCH_TABLES},
        {t: {"automio_app": list(EXPECTED_ROLE_PRIVILEGES[t])} for t in TARGET_DISPATCH_TABLES},
        role_rows=role_rows, trigger_rows=[], proc_rows=[],
    )
    assert report.overall_status == AuditStatus.FAIL and report.role_valid is False
    assert any(err_snippet in f for f in report.findings)


@pytest.mark.parametrize("tgenabled", ["O", "D", "R", "A"])
def test_audit_catalog_triggers_fail_closed(tgenabled):
    """Verify any trigger on dispatch tables fails closed regardless of enabled status (mocked evaluation)."""
    report = PostgreSQLCatalogAuditor._evaluate_audit_results(
        {t: (True, True) for t in TARGET_DISPATCH_TABLES},
        {t: [(t, "pol", "app.current_project_id", "")] for t in TARGET_DISPATCH_TABLES},
        {t: {"automio_app": list(EXPECTED_ROLE_PRIVILEGES[t])} for t in TARGET_DISPATCH_TABLES},
        role_rows=[("automio_app", False, False, False, True, False)],
        trigger_rows=[("ai_dispatch_intents", "trg_test", "func_notify", tgenabled)],
        proc_rows=[],
    )
    assert report.overall_status == AuditStatus.FAIL
    assert any(f"Unexpected trigger 'trg_test' (status='{tgenabled}')" in f for f in report.findings)


@pytest.mark.parametrize("proc_row,err_snippet", [
    (("unexpected_fn", "public", True, "postgres", "x text", ["search_path=pg_catalog, public, pg_temp"], False), "Unexpected SECURITY DEFINER function 'unexpected_fn'"),
    (("auth_lookup_user_by_email", "public", True, "postgres", "wrong_args text", ["search_path=pg_catalog, public, pg_temp"], False), "signature mismatch"),
    (("auth_lookup_user_by_email", "public", True, "postgres", "p_email text", None, False), "missing secure search_path"),
    (("auth_lookup_user_by_email", "public", True, "postgres", "p_email text", ["search_path=public"], False), "missing secure search_path"),
    (("auth_lookup_user_by_email", "public", True, "postgres", "p_email text", ["search_path=pg_catalog, public, pg_temp"], True), "grants EXECUTE to PUBLIC"),
    (("auth_lookup_user_by_email", "public", True, "postgres"), "catalog row incomplete (<7 columns)"),
])
def test_audit_catalog_secdef_functions_attestation(proc_row, err_snippet):
    """Verify SECDEF audit rigorously evaluates baseline functions and rejects unexpected/unpinned functions (mocked)."""
    report = PostgreSQLCatalogAuditor._evaluate_audit_results(
        {t: (True, True) for t in TARGET_DISPATCH_TABLES},
        {t: [(t, "pol", "app.current_project_id", "")] for t in TARGET_DISPATCH_TABLES},
        {t: {"automio_app": list(EXPECTED_ROLE_PRIVILEGES[t])} for t in TARGET_DISPATCH_TABLES},
        role_rows=[("automio_app", False, False, False, True, False)],
        trigger_rows=[], proc_rows=[proc_row],
    )
    assert report.overall_status == AuditStatus.FAIL
    assert any(err_snippet in f for f in report.findings)


@pytest.mark.asyncio
async def test_audit_system_catalog_handles_db_exception_gracefully():
    """Verify database exceptions cleanly produce an UNVERIFIED report (mocked session)."""
    session = AsyncMock()
    session.execute.side_effect = RuntimeError("Mock DB disconnect")
    report = await PostgreSQLCatalogAuditor.audit_system_catalog(session)
    assert report.is_offline is True
    assert report.overall_status == AuditStatus.UNVERIFIED
    assert any("Mock DB disconnect" in f for f in report.findings)


@pytest.mark.asyncio
async def test_audit_system_catalog_uses_proacl_aclexplode_for_public():
    """Verify proc_sql inspects proacl via aclexplode(grantee=0) rather than invalid role 'PUBLIC' (mocked)."""
    session = _build_mock_catalog_session()
    report = await PostgreSQLCatalogAuditor.audit_system_catalog(session)
    assert report.overall_status == AuditStatus.PASS
    proc_stmt = str(session.execute.call_args_list[-1].args[0])
    assert "aclexplode(p.proacl)" in proc_stmt
    assert "grantee = 0::oid" in proc_stmt
    assert "p.proacl IS NULL THEN TRUE" in proc_stmt
    assert "has_function_privilege('PUBLIC'" not in proc_stmt
