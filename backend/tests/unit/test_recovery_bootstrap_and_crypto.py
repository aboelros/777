"""Unit and contract tests for AUTH-013.2.2F recovery bootstrap SQL and AES-256-GCM crypto."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

BACKEND_DIR = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = BACKEND_DIR / "scripts"


def _load_crypto():
    path = SCRIPTS_DIR / "recovery_crypto.py"
    spec = importlib.util.spec_from_file_location("recovery_crypto", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_01_crypto_encrypt_and_verify_roundtrip_and_plaintext_guard(tmp_path: Path) -> None:
    crypto = _load_crypto()
    src = tmp_path / "sample.dump"
    dst = tmp_path / "sample.dump.enc"
    payload = b"PGDMP_SYNTHETIC_TEST_PAYLOAD_0123456789" * 64
    src.write_bytes(payload)

    res = crypto.encrypt_and_verify(src, dst, "unit-test-strong-passphrase", delete_plaintext=False)
    assert src.exists()
    assert dst.exists()
    assert Path(res["manifest"]).exists()
    assert len(res["plaintext_sha256"]) == 64
    assert len(res["ciphertext_sha256"]) == 64

    out = tmp_path / "restored.dump"
    dec_sha = crypto.decrypt_file(dst, out, "unit-test-strong-passphrase")
    assert dec_sha == res["plaintext_sha256"]
    assert out.read_bytes() == payload

    dst2 = tmp_path / "sample2.dump.enc"
    crypto.encrypt_and_verify(src, dst2, "unit-test-strong-passphrase", delete_plaintext=True)
    assert not src.exists()


def test_02_crypto_rejects_wrong_passphrase_and_tampered_ciphertext(tmp_path: Path) -> None:
    crypto = _load_crypto()
    src = tmp_path / "plain.dump"
    dst = tmp_path / "plain.dump.enc"
    src.write_bytes(b"secret-dump-bytes")
    crypto.encrypt_file(src, dst, "correct-passphrase")

    with pytest.raises(InvalidTag):
        crypto.decrypt_file(dst, tmp_path / "bad.dump", "wrong-passphrase")

    tampered = bytearray(dst.read_bytes())
    tampered[-1] ^= 0xFF
    tampered_path = tmp_path / "tampered.enc"
    tampered_path.write_bytes(bytes(tampered))
    with pytest.raises(InvalidTag):
        crypto.decrypt_file(tampered_path, tmp_path / "tampered.dump", "correct-passphrase")


def test_03_pre_restore_sql_provisions_stubs_runtime_roles_and_not_resolver() -> None:
    sql = (SCRIPTS_DIR / "recovery_pre_restore.sql").read_text(encoding="utf-8")
    for stub in ("anon", "authenticated", "service_role"):
        assert f"CREATE ROLE {stub} NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT" in sql
    assert "CREATE ROLE automio_app WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT" in sql
    assert "CREATE ROLE automio_scheduler WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT" in sql
    assert "GRANT automio_app TO recovery_dba WITH ADMIN OPTION" in sql
    assert "GRANT automio_scheduler TO recovery_dba WITH ADMIN OPTION" in sql
    assert "automio_webhook_resolver must not be pre-created before migration #20" in sql
    assert "CREATE ROLE automio_webhook_resolver" not in sql
    sql_no_comments = re.sub(r"--.*", "", sql)
    assert not re.search(r"\bPASSWORD\b", sql_no_comments, re.IGNORECASE)


def test_04_post_restore_sql_grants_dml_widens_alembic_and_asserts_least_privilege() -> None:
    sql = (SCRIPTS_DIR / "recovery_post_restore.sql").read_text(encoding="utf-8")
    assert "REVOKE CREATE ON SCHEMA public FROM PUBLIC" in sql
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO automio_app" in sql
    assert "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO automio_app" in sql
    assert "ALTER TABLE public.alembic_version ALTER COLUMN version_num TYPE VARCHAR(64)" in sql
    assert "RAISE EXCEPTION" in sql
    assert "rolsuper OR rolbypassrls" in sql
    assert "has_schema_privilege('public', 'public', 'CREATE')" in sql


def test_05_backup_ps1_defaults_to_dry_run_and_requires_explicit_prod_auth() -> None:
    ps1 = (SCRIPTS_DIR / "recovery_backup.ps1").read_text(encoding="utf-8")
    assert "[switch]$DryRun = $true" in ps1
    assert "AuthorizeProductionReadOnlyDump" in ps1
    assert "AuthorizationReference" in ps1
    assert "17\\." in ps1
    assert "--schema=public --no-owner --no-acl" in ps1
    assert "--delete-plaintext" in ps1
