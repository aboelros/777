"""AES-256-GCM + Scrypt backup encryption, decryption, and SHA-256 verification."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"AUTOMIO_ENC_V1\x00\x01"
SALT_LEN = 16
NONCE_LEN = 12
SCRYPT_N = 2**17
SCRYPT_R = 8
SCRYPT_P = 1


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    """Derive a 256-bit AES key from passphrase using Scrypt."""
    kdf = Scrypt(salt=salt, length=32, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)
    return kdf.derive(passphrase.encode("utf-8"))


def sha256_file(path: Path) -> str:
    """Compute hex SHA-256 digest of a file using 1 MiB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def encrypt_file(src: Path, dst: Path, passphrase: str) -> tuple[str, str]:
    """Encrypt src to dst with AES-256-GCM; return (plaintext_sha256, ciphertext_sha256)."""
    if not passphrase:
        raise ValueError("Encryption passphrase must be non-empty.")
    plaintext = src.read_bytes()
    plain_sha = hashlib.sha256(plaintext).hexdigest()
    salt = os.urandom(SALT_LEN)
    nonce = os.urandom(NONCE_LEN)
    key = _derive_key(passphrase, salt)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, MAGIC)
    dst.write_bytes(MAGIC + salt + nonce + ciphertext)
    return plain_sha, sha256_file(dst)


def decrypt_file(src: Path, dst: Path, passphrase: str) -> str:
    """Decrypt src to dst with AES-256-GCM and return decrypted plaintext SHA-256."""
    blob = src.read_bytes()
    header_len = len(MAGIC) + SALT_LEN + NONCE_LEN
    if len(blob) <= header_len or not blob.startswith(MAGIC):
        raise ValueError("Invalid encrypted backup header.")
    salt = blob[len(MAGIC) : len(MAGIC) + SALT_LEN]
    nonce = blob[len(MAGIC) + SALT_LEN : header_len]
    ciphertext = blob[header_len:]
    key = _derive_key(passphrase, salt)
    plaintext = AESGCM(key).decrypt(nonce, ciphertext, MAGIC)
    dst.write_bytes(plaintext)
    return hashlib.sha256(plaintext).hexdigest()


def encrypt_and_verify(
    src: Path,
    dst: Path,
    passphrase: str,
    *,
    delete_plaintext: bool = False,
) -> dict[str, str]:
    """Encrypt src -> dst, decrypt to temp file, verify SHA-256, and optionally unlink src."""
    plain_sha, cipher_sha = encrypt_file(src, dst, passphrase)
    with tempfile.TemporaryDirectory(prefix="automio_verify_", dir=dst.parent) as tmp_dir:
        verify_path = Path(tmp_dir) / "verified.dump"
        roundtrip_sha = decrypt_file(dst, verify_path, passphrase)
        if roundtrip_sha != plain_sha:
            raise RuntimeError("Decryption verification failed: SHA-256 mismatch.")
    manifest_path = dst.with_suffix(dst.suffix + ".sha256")
    manifest_path.write_text(
        f"plaintext_sha256={plain_sha}\nciphertext_sha256={cipher_sha}\n",
        encoding="utf-8",
    )
    if delete_plaintext:
        src.unlink()
    return {
        "plaintext_sha256": plain_sha,
        "ciphertext_sha256": cipher_sha,
        "manifest": str(manifest_path),
    }


def _read_passphrase(confirm: bool) -> str:
    env_pass = os.environ.get("AUTOMIO_RECOVERY_PASSPHRASE")
    if env_pass:
        return env_pass
    first = getpass.getpass("Backup encryption passphrase: ")
    if not first:
        raise ValueError("Passphrase cannot be empty.")
    if confirm:
        second = getpass.getpass("Confirm passphrase: ")
        if first != second:
            raise ValueError("Passphrases do not match.")
    return first


def main() -> int:
    parser = argparse.ArgumentParser(description="Encrypt or verify AUTOMIO recovery dumps.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    enc = sub.add_parser("encrypt-and-verify")
    enc.add_argument("--src", type=Path, required=True)
    enc.add_argument("--dst", type=Path, required=True)
    enc.add_argument("--delete-plaintext", action="store_true")

    dec = sub.add_parser("decrypt")
    dec.add_argument("--src", type=Path, required=True)
    dec.add_argument("--dst", type=Path, required=True)

    args = parser.parse_args()
    passphrase = _read_passphrase(confirm=(args.cmd == "encrypt-and-verify"))
    if args.cmd == "encrypt-and-verify":
        res = encrypt_and_verify(
            args.src,
            args.dst,
            passphrase,
            delete_plaintext=args.delete_plaintext,
        )
        print(f"ENCRYPT_VERIFY_OK plaintext_sha256={res['plaintext_sha256']} ciphertext_sha256={res['ciphertext_sha256']}")
    else:
        plain_sha = decrypt_file(args.src, args.dst, passphrase)
        print(f"DECRYPT_OK plaintext_sha256={plain_sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
