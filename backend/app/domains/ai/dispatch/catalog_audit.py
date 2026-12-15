"""
PostgreSQL System Catalog Auditor for AI Dispatch Domain.

Performs read-only inspection of PostgreSQL system catalogs (pg_class, pg_policies,
information_schema.table_privileges, pg_roles, pg_trigger, pg_proc) to verify RLS
enablement, force-RLS, tenant scoping, least-privilege role boundaries, and SECDEF safety.
Guarantees zero database mutations and provides deterministic offline UNVERIFIED classification.
"""

from datetime import datetime, timezone
from enum import Enum
from typing import Dict, List, Optional
import structlog
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)

TARGET_DISPATCH_TABLES = (
    "ai_dispatch_intents", "ai_dispatch_orphaned_acknowledgements",
    "ai_dispatch_audit_log", "customer_profiles_migration_quarantine",
)

EXPECTED_ROLE_PRIVILEGES = {
    "ai_dispatch_intents": {"SELECT", "INSERT", "UPDATE"},
    "ai_dispatch_orphaned_acknowledgements": {"SELECT", "INSERT", "UPDATE"},
    "ai_dispatch_audit_log": {"SELECT", "INSERT"},
    "customer_profiles_migration_quarantine": {"SELECT", "INSERT"},
}

BASELINE_SECDEF_SPECS = {
    "auth_lookup_user_by_email": "p_email text",
    "verify_developer_app_key": "p_api_key text",
}


def _is_safe_search_path(proconfig: Optional[List[str]]) -> bool:
    """Verify function search_path is explicitly pinned to pg_catalog, public, pg_temp."""
    if not proconfig:
        return False
    for item in proconfig:
        cleaned = "".join(item.split()).replace("'", "").replace('"', "").lower()
        if cleaned in ("search_path=pg_catalog,public,pg_temp", "search_path=pg_catalog,pg_temp,public"):
            return True
    return False


class AuditStatus(str, Enum):
    """Evaluation status for system catalog assertions."""
    PASS = "PASS"
    FAIL = "FAIL"
    UNVERIFIED = "UNVERIFIED"


class TableSecurityAudit(BaseModel):
    """Security assertion results for an audited database table."""
    table_name: str
    status: AuditStatus
    table_exists: bool = False
    rls_enabled: bool = False
    rls_forced: bool = False
    tenant_policy_valid: bool = False
    privileges_valid: bool = False
    no_public_access: bool = True
    notes: List[str] = Field(default_factory=list)


class SystemCatalogAuditReport(BaseModel):
    """Comprehensive system catalog security audit report."""
    overall_status: AuditStatus
    audited_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    is_offline: bool = False
    role_valid: bool = True
    trigger_count: int = 0
    tables: Dict[str, TableSecurityAudit] = Field(default_factory=dict)
    findings: List[str] = Field(default_factory=list)


class PostgreSQLCatalogAuditor:
    """Read-only PostgreSQL system catalog auditor enforcing dispatch security invariants."""

    @classmethod
    async def audit_system_catalog(cls, session: Optional[AsyncSession] = None) -> SystemCatalogAuditReport:
        """Audit PostgreSQL system catalogs. Returns UNVERIFIED if session is None."""
        if session is None:
            return cls._build_offline_report("Database session not provided; offline classification.")
        try:
            class_sql = text("SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relname IN ('ai_dispatch_intents', 'ai_dispatch_orphaned_acknowledgements', 'ai_dispatch_audit_log', 'customer_profiles_migration_quarantine');")
            class_rows = {r[0]: (bool(r[1]), bool(r[2])) for r in (await session.execute(class_sql)).fetchall()}

            policy_sql = text("SELECT tablename, policyname, qual, with_check FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('ai_dispatch_intents', 'ai_dispatch_orphaned_acknowledgements', 'ai_dispatch_audit_log', 'customer_profiles_migration_quarantine');")
            policy_rows: Dict[str, List[tuple]] = {}
            for r in (await session.execute(policy_sql)).fetchall():
                policy_rows.setdefault(r[0], []).append(r)

            priv_sql = text("SELECT table_name, grantee, privilege_type FROM information_schema.table_privileges WHERE table_schema = 'public' AND table_name IN ('ai_dispatch_intents', 'ai_dispatch_orphaned_acknowledgements', 'ai_dispatch_audit_log', 'customer_profiles_migration_quarantine') AND grantee IN ('automio_app', 'PUBLIC');")
            priv_rows: Dict[str, Dict[str, List[str]]] = {}
            for t_name, grantee, priv in (await session.execute(priv_sql)).fetchall():
                priv_rows.setdefault(t_name, {}).setdefault(grantee, []).append(priv)

            roles_sql = text("SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolcanlogin, rolbypassrls FROM pg_roles WHERE rolname = 'automio_app';")
            role_rows = list((await session.execute(roles_sql)).fetchall())

            trigger_sql = text("SELECT c.relname, t.tgname, p.proname, t.tgenabled FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace LEFT JOIN pg_proc p ON p.oid = t.tgfoid WHERE n.nspname = 'public' AND NOT t.tgisinternal AND c.relname IN ('ai_dispatch_intents', 'ai_dispatch_orphaned_acknowledgements', 'ai_dispatch_audit_log', 'customer_profiles_migration_quarantine');")
            trigger_rows = list((await session.execute(trigger_sql)).fetchall())

            proc_sql = text("SELECT p.proname, n.nspname, p.prosecdef, r.rolname as owner, pg_get_function_identity_arguments(p.oid) as args, p.proconfig, CASE WHEN p.proacl IS NULL THEN TRUE ELSE EXISTS (SELECT 1 FROM aclexplode(p.proacl) AS a WHERE a.grantee = 0::oid AND a.privilege_type = 'EXECUTE') END as public_exec FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace JOIN pg_roles r ON r.oid = p.proowner WHERE n.nspname = 'public';")
            proc_rows = list((await session.execute(proc_sql)).fetchall())

            return cls._evaluate_audit_results(class_rows, policy_rows, priv_rows, role_rows, trigger_rows, proc_rows)
        except Exception as exc:
            logger.warning("PostgreSQL system catalog audit encountered error", error=str(exc))
            return cls._build_offline_report(f"Database error during catalog audit: {str(exc)}")

    @classmethod
    def _evaluate_audit_results(
        cls,
        class_rows: Optional[Dict[str, tuple]],
        policy_rows: Optional[Dict[str, List[tuple]]],
        priv_rows: Optional[Dict[str, Dict[str, List[str]]]],
        role_rows: Optional[List[tuple]] = None,
        trigger_rows: Optional[List[tuple]] = None,
        proc_rows: Optional[List[tuple]] = None,
    ) -> SystemCatalogAuditReport:
        """Evaluate catalog query results against security invariants with strict fail-closed guards."""
        table_audits: Dict[str, TableSecurityAudit] = {}
        all_findings: List[str] = []
        overall_pass = True
        role_valid = True

        for name, val in [("pg_class", class_rows), ("pg_policies", policy_rows), ("table_privileges", priv_rows), ("pg_roles", role_rows), ("pg_trigger", trigger_rows), ("pg_proc", proc_rows)]:
            if val is None:
                all_findings.append(f"Catalog query result missing/unverified for {name}.")
                overall_pass = False

        if role_rows is None:
            role_valid = False
        elif len(role_rows) != 1:
            all_findings.append(f"Role automio_app verification failed: expected 1 matching role, found {len(role_rows)}.")
            role_valid = overall_pass = False
        else:
            r = role_rows[0]
            if len(r) < 6:
                all_findings.append("Role automio_app catalog row incomplete (<6 columns, missing rolbypassrls).")
                role_valid = overall_pass = False
            elif r[1] or r[2] or r[3] or not r[4] or r[5]:
                all_findings.append(f"Role {r[0]} violates least privilege: super={r[1]}, createrole={r[2]}, createdb={r[3]}, canlogin={r[4]}, bypassrls={r[5]}.")
                role_valid = overall_pass = False

        if trigger_rows:
            for tr in trigger_rows:
                t_en = tr[3] if len(tr) > 3 else "UNKNOWN"
                all_findings.append(f"Unexpected trigger '{tr[1]}' (status='{t_en}') on '{tr[0]}' invoking '{tr[2]}'.")
            overall_pass = False

        if proc_rows:
            for pr in proc_rows:
                if len(pr) < 7:
                    all_findings.append(f"Procedure '{pr[0]}' catalog row incomplete (<7 columns).")
                    overall_pass = False
                    continue
                p_name, _, p_secdef, p_owner, p_args, p_cfg, p_pub = pr[:7]
                if not p_secdef:
                    continue
                if p_name not in BASELINE_SECDEF_SPECS:
                    all_findings.append(f"Unexpected SECURITY DEFINER function '{p_name}' in public schema owned by '{p_owner}'.")
                    overall_pass = False
                    continue
                exp_arg = BASELINE_SECDEF_SPECS[p_name]
                if p_args != exp_arg:
                    all_findings.append(f"Baseline SECDEF function '{p_name}' signature mismatch: expected '{exp_arg}', got '{p_args}'.")
                    overall_pass = False
                if not _is_safe_search_path(p_cfg):
                    all_findings.append(f"Baseline SECDEF function '{p_name}' missing secure search_path pinning.")
                    overall_pass = False
                if p_pub:
                    all_findings.append(f"Baseline SECDEF function '{p_name}' grants EXECUTE to PUBLIC.")
                    overall_pass = False

        c_map, p_map, pr_map = class_rows or {}, policy_rows or {}, priv_rows or {}
        for t_name in TARGET_DISPATCH_TABLES:
            notes: List[str] = []
            if t_name not in c_map:
                overall_pass = False
                notes.append(f"Table {t_name} does not exist in public schema.")
                all_findings.extend(notes)
                table_audits[t_name] = TableSecurityAudit(table_name=t_name, status=AuditStatus.FAIL, table_exists=False, notes=notes)
                continue

            rls_enabled, rls_forced = c_map[t_name]
            if not rls_enabled:
                notes.append("RLS not enabled (relrowsecurity=False).")
                overall_pass = False
            if not rls_forced:
                notes.append("RLS not forced (relforcerowsecurity=False).")
                overall_pass = False

            t_policies = p_map.get(t_name, [])
            policy_valid = any("app.current_project_id" in ((str(p[2]) if p[2] else "") + (str(p[3]) if p[3] else "")) for p in t_policies)
            if not policy_valid:
                notes.append("Missing tenant isolation policy checking app.current_project_id.")
                overall_pass = False

            t_privs = pr_map.get(t_name, {})
            public_privs = t_privs.get("PUBLIC", [])
            no_public = len(public_privs) == 0
            if not no_public:
                notes.append(f"Unintended PUBLIC privileges granted: {public_privs}.")
                overall_pass = False

            app_privs = set(t_privs.get("automio_app", []))
            expected_privs = EXPECTED_ROLE_PRIVILEGES.get(t_name, set())
            privs_valid = expected_privs.issubset(app_privs) and ("DELETE" not in app_privs)
            if "DELETE" in app_privs:
                notes.append("DELETE privilege improperly granted to automio_app.")
                overall_pass = False
            if not expected_privs.issubset(app_privs):
                notes.append(f"Missing required privileges for automio_app: {expected_privs - app_privs}.")
                overall_pass = False

            t_status = AuditStatus.PASS if (rls_enabled and rls_forced and policy_valid and privs_valid and no_public) else AuditStatus.FAIL
            if notes:
                all_findings.extend([f"[{t_name}] {n}" for n in notes])

            table_audits[t_name] = TableSecurityAudit(
                table_name=t_name, status=t_status, table_exists=True,
                rls_enabled=rls_enabled, rls_forced=rls_forced, tenant_policy_valid=policy_valid,
                privileges_valid=privs_valid, no_public_access=no_public, notes=notes,
            )

        return SystemCatalogAuditReport(
            overall_status=AuditStatus.PASS if overall_pass else AuditStatus.FAIL,
            is_offline=False, role_valid=role_valid, trigger_count=len(trigger_rows or []),
            tables=table_audits, findings=all_findings,
        )

    @classmethod
    def _build_offline_report(cls, reason: str) -> SystemCatalogAuditReport:
        """Build deterministic UNVERIFIED report when offline or session is None."""
        return SystemCatalogAuditReport(
            overall_status=AuditStatus.UNVERIFIED, is_offline=True,
            tables={t: TableSecurityAudit(table_name=t, status=AuditStatus.UNVERIFIED, notes=[reason]) for t in TARGET_DISPATCH_TABLES},
            findings=[reason],
        )
