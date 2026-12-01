"""Password hashing (Argon2id) and Personal API Token helpers."""

import hashlib
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_password_hasher = PasswordHasher()
API_TOKEN_PREFIX = "dt_live_"  # noqa: S105 (public non-secret key format prefix)


def hash_password(plain_password: str) -> str:
    return _password_hasher.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, plain_password)
    except (VerificationError, InvalidHashError):
        return False


def hash_api_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_api_token() -> tuple[str, str, str]:
    """Return (raw_token, display_prefix, sha256_hash)."""
    raw_token = f"{API_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    token_prefix = raw_token[:16]
    return raw_token, token_prefix, hash_api_token(raw_token)
