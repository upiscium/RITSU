"""Token format: ``ritsu_<token_id>_<secret>``.

``token_id`` is a non-secret identifier (used as actor id in logs and as the
lookup key). Only the SHA-256 of ``secret`` is stored; the plaintext is returned
exactly once, at issue time.
"""

from __future__ import annotations

import hashlib
import re
import secrets

PREFIX = "ritsu_"
_TOKEN_RE = re.compile(r"^ritsu_([0-9a-f]{12})_([A-Za-z0-9_-]{43})$")


def new_token() -> tuple[str, str, str]:
    """Return (token_id, plaintext_token, secret_hash)."""
    token_id = secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    return token_id, f"{PREFIX}{token_id}_{secret}", hash_secret(secret)


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def parse_token(token: str) -> tuple[str, str] | None:
    """Return (token_id, secret) or None if malformed."""
    m = _TOKEN_RE.fullmatch(token)
    return (m.group(1), m.group(2)) if m else None
