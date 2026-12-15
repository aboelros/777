"""
Redacted Secret & Credential Scanner for AUTOMIO.

Detects SQL role passwords, DSN credentials, hardcoded service passwords
across Python, SQL, YAML, JSON, and shell files, and default/placeholder
credentials, while classifying test fixtures vs immutable historical migrations
vs runtime credentials. Never prints matched secret values.
"""

from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass
from typing import Iterable, List, Tuple

SKIP_DIRS = frozenset({
    ".git", "venv", ".venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", "test_pg_data",
})

SCAN_EXTENSIONS = frozenset({
    ".py", ".sql", ".yml", ".yaml", ".json", ".sh", ".bash", ".ps1",
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
})

IMMUTABLE_MIGRATION_REVISIONS = frozenset({
    "2026_11_07_hardening_app_role_and_shopify_dedup.py",
    "2026_11_08_add_scheduler_role_and_policies.py",
})

_PLACEHOLDER_MARKERS = (
    "replace_with_", "your_", "<", "${", "{{", "example", "dummy", "mock",
    "optional[", "field(", "os.getenv", "none",
)

RULES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "vercel_api_token",
        re.compile(r"\bvcp_[A-Za-z0-9]{20,}\b"),
    ),
    (
        "sql_role_password",
        re.compile(
            r"(?i)\b(?:CREATE|ALTER)\s+ROLE\b[^;]*\bPASSWORD\s+'(?!REPLACE_WITH_)([^']+)'"
        ),
    ),
    (
        "dsn_embedded_credential",
        re.compile(
            r"(?i)\b(?:postgres(?:ql)?(?:\+\w+)?|mysql(?:\+\w+)?|redis|rediss|amqp)://[^:\s/]+:([^@\s/'\"]+)@"
        ),
    ),
    (
        "hardcoded_service_password",
        re.compile(
            r"""(?i)(?:^|[\s,{])["']?(?:db_password|database_password|service_password|scheduler_password|admin_password|smtp_password|redis_password)["']?\s*[:=]\s*(?:["']([^"'\n]{6,})["']|([^\s"'#;,}\n]{6,}))"""
        ),
    ),
    (
        "default_placeholder_credential",
        re.compile(
            r"(?i)\b(?:scheduler_local_pwd_123|automio_app_secure_pass|changeme|password123|admin123)\b"
        ),
    ),
)


@dataclass(frozen=True)
class SecretFinding:
    """Single redacted secret/credential finding."""

    path: str
    line: int
    rule: str
    classification: str  # runtime_credential | test_fixture | immutable_historical_migration
    redacted_preview: str


def classify_path(rel_path: str) -> str:
    """Classify a repository-relative path into runtime, test fixture, or immutable migration."""
    norm = rel_path.replace("\\", "/")
    name = pathlib.Path(norm).name
    if norm.startswith("backend/alembic/versions/") and name in IMMUTABLE_MIGRATION_REVISIONS:
        return "immutable_historical_migration"
    if "/tests/" in f"/{norm}" or name.startswith("test_") or norm.endswith(".example"):
        return "test_fixture"
    return "runtime_credential"


def _is_benign_placeholder(matched_secret: str) -> bool:
    low = matched_secret.strip().lower()
    return any(m in low for m in _PLACEHOLDER_MARKERS)


def scan_text(text: str, rel_path: str) -> List[SecretFinding]:
    """Scan file text and return redacted findings."""
    findings: List[SecretFinding] = []
    classification = classify_path(rel_path)

    in_forbidden_secret_list = False
    for idx, line in enumerate(text.splitlines(), 1):
        if "FORBIDDEN_SECRETS = new Set([" in line:
            in_forbidden_secret_list = True
        for rule_name, pattern in RULES:
            for match in pattern.finditer(line):
                if rule_name == "default_placeholder_credential" and in_forbidden_secret_list:
                    continue
                if rule_name == "default_placeholder_credential" and line.lstrip().startswith("#"):
                    continue
                if (rel_path.replace("\\", "/") == "backend/scripts/secret_scan.py"
                        and rule_name == "default_placeholder_credential"
                        and line.lstrip().startswith('r"(?i)\\b(?:scheduler_local_pwd_123')):
                    continue
                secret_val = next((g for g in match.groups() if g is not None), match.group(0)) if match.lastindex else match.group(0)
                if rule_name != "default_placeholder_credential" and _is_benign_placeholder(secret_val):
                    continue
                finding_classification = classification
                if rule_name == "dsn_embedded_credential" and rel_path.replace("\\", "/").startswith(".github/workflows/"):
                    host_match = re.match(r"([^:/?\s\"']+)", line[match.end():])
                    if host_match and host_match.group(1).lower() in {"localhost", "127.0.0.1", "postgres", "db"}:
                        finding_classification = "test_fixture"
                redacted = line.replace(secret_val, "<REDACTED>").strip()
                findings.append(
                    SecretFinding(
                        path=rel_path.replace("\\", "/"),
                        line=idx,
                        rule=rule_name,
                        classification=finding_classification,
                        redacted_preview=redacted[:160],
                    )
                )
        if in_forbidden_secret_list and "]);" in line:
            in_forbidden_secret_list = False
    return findings


def scan_paths(paths: Iterable[pathlib.Path], root: pathlib.Path | None = None) -> List[SecretFinding]:
    """Scan a collection of files, skipping excluded directories and binary files."""
    all_findings: List[SecretFinding] = []
    for p in paths:
        if any(part in SKIP_DIRS for part in p.parts) or not p.is_file():
            continue
        if p.suffix.lower() not in SCAN_EXTENSIONS:
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = str(p.relative_to(root) if root else p).replace("\\", "/")
        all_findings.extend(scan_text(txt, rel))
    return all_findings


def main(argv: List[str] | None = None) -> int:
    """CLI entrypoint returning nonzero when runtime_credential findings exist under --fail-on-runtime."""
    import argparse

    parser = argparse.ArgumentParser(description="Redacted secret and credential scanner.")
    parser.add_argument(
        "--fail-on-runtime",
        action="store_true",
        help="Exit with code 1 if any runtime_credential finding is detected.",
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="Optional relative paths under repo root to scan (defaults to backend/app and backend/alembic/versions).",
    )
    args = parser.parse_args(argv)

    repo_root = pathlib.Path(__file__).resolve().parents[2]
    scan_roots = (
        [repo_root / t for t in args.targets]
        if args.targets
        else [repo_root / "backend" / "app", repo_root / "backend" / "alembic" / "versions",
              repo_root / "check_deploy.py", repo_root / "find_beryl.py",
              repo_root / "check_projects.py"]
    )
    results: List[SecretFinding] = []
    for target in scan_roots:
        if target.is_file():
            results.extend(scan_paths([target], root=repo_root))
        elif target.is_dir():
            results.extend(scan_paths(target.rglob("*"), root=repo_root))

    runtime_hits = [r for r in results if r.classification == "runtime_credential"]
    migration_hits = [r for r in results if r.classification == "immutable_historical_migration"]
    fixture_hits = [r for r in results if r.classification == "test_fixture"]

    for item in results:
        label = (
            "REVIEWED_IMMUTABLE_EXCEPTION"
            if item.classification == "immutable_historical_migration"
            else item.classification
        )
        print(f"[{label}] {item.path}:{item.line} ({item.rule}) -> {item.redacted_preview}")

    print(
        f"SCAN_SUMMARY: runtime={len(runtime_hits)} "
        f"immutable_historical_migration={len(migration_hits)} test_fixture={len(fixture_hits)}"
    )
    if args.fail_on_runtime and runtime_hits:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
