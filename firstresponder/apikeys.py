"""API keys: "fr_" + 43 random characters. Only a SHA-256 hash is stored; the
key itself is shown once, when it is created. Keys are read-only unless
created with write access."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime

PREFIX = "fr_"
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")


class ApiKeyError(ValueError):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_key(repo, name: str, *, can_write: bool, now: datetime, can_read_private: bool = False) -> str:
    if not _NAME.match(name or ""):
        raise ApiKeyError("Key names are 1-24 lowercase letters, numbers or hyphens, e.g. siem-export")
    if any(k.name == name for k in repo.api_keys()):
        raise ApiKeyError(f"A key called {name} already exists")
    for _ in range(5):
        token = PREFIX + secrets.token_urlsafe(32)
        prefix = token[len(PREFIX):len(PREFIX) + 8]
        if repo.api_key_by_prefix(prefix) is None:
            repo.add_api_key(name=name, prefix=prefix, key_hash=_hash(token), can_write=can_write, at=now,
                             can_read_private=can_read_private)
            return token
    raise ApiKeyError("Could not generate a unique key; try again")


def verify_key(repo, token: str | None, *, now: datetime):
    """The ApiKey row for a valid, unrevoked token, else None."""
    if not token or not token.startswith(PREFIX) or len(token) < len(PREFIX) + 8:
        return None
    key = repo.api_key_by_prefix(token[len(PREFIX):len(PREFIX) + 8])
    if key is None or key.revoked_at is not None:
        return None
    if not hmac.compare_digest(key.key_hash, _hash(token)):
        return None
    repo.touch_api_key(key.id, now)
    return key
