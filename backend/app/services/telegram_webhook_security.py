"""Cryptographic helpers for per-integration Telegram webhook secret tokens."""

import hashlib
import hmac
import re
import secrets
from typing import Any, Optional, Tuple

# Telegram Bot API setWebhook secret_token allows 1-256 chars of [A-Za-z0-9_-].
TELEGRAM_SECRET_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


def generate_telegram_secret_token() -> str:
    """Generate a cryptographically random Telegram webhook secret_token."""
    return secrets.token_urlsafe(32)


def is_valid_telegram_secret_token(token: Optional[str]) -> bool:
    """Validate Telegram X-Telegram-Bot-Api-Secret-Token syntax."""
    if not token or not isinstance(token, str):
        return False
    return bool(TELEGRAM_SECRET_TOKEN_RE.fullmatch(token))


def hash_telegram_secret(token: str) -> str:
    """Return the SHA-256 hex digest of a Telegram webhook secret_token."""
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def verify_telegram_secret_hash(token: Optional[str], expected_hash: Optional[str]) -> bool:
    """Constant-time verification of a Telegram header token against stored SHA-256 hash."""
    if not is_valid_telegram_secret_token(token) or not expected_hash:
        return False
    return hmac.compare_digest(
        hash_telegram_secret(str(token)),
        str(expected_hash).strip().lower(),
    )


def authenticate_telegram_gateway_header(request: Any, adapter: Any) -> Tuple[bool, Optional[str]]:
    """Require a valid X-Telegram-Bot-Api-Secret-Token header and return its SHA-256 hash."""
    token = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
    if not is_valid_telegram_secret_token(token):
        return False, None
    return True, hash_telegram_secret(str(token))
