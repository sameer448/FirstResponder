"""Web UI accounts and sessions.

Passwords are hashed with scrypt. A session is a random token in an
HttpOnly cookie; only its SHA-256 hash is stored, with a per-session CSRF
token that every form must send back. Repeated failed sign-ins lock the
account name (from that address) for a while."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import datetime, timedelta

ROLES = ("viewer", "responder", "admin")
ROLE_HELP = {
    "viewer": "Read incidents, tasks and workflow runs",
    "responder": "Viewer, plus add notes and tasks",
    "admin": "Everything, including settings, workflows, API keys and users",
}
MIN_PASSWORD = 12
_USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
_N, _R, _P = 2 ** 14, 8, 1


class AuthError(ValueError):
    pass


def role_at_least(role: str, needed: str) -> bool:
    return ROLES.index(role) >= ROLES.index(needed) if role in ROLES else False


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b64 = base64.b64encode
    return f"scrypt${_N}${_R}${_P}${b64(salt).decode()}${b64(digest).decode()}"


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                                dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def check_new_password(password: str, username: str = "") -> None:
    if len(password or "") < MIN_PASSWORD:
        raise AuthError(f"Passwords need at least {MIN_PASSWORD} characters.")
    if len(username) >= 3 and username.lower() in password.lower():
        raise AuthError("The password must not contain the user name.")


def create_user(repo, username: str, password: str, role: str, *, now: datetime):
    username = (username or "").strip().lower()
    if not _USERNAME.match(username):
        raise AuthError("User names are 1-32 lowercase letters, numbers, dots, dashes or underscores.")
    if role not in ROLES:
        raise AuthError(f"Role must be one of {', '.join(ROLES)}.")
    if repo.user_by_name(username) is not None:
        raise AuthError(f"There is already a user called {username}.")
    check_new_password(password, username)
    return repo.add_user(username=username, password_hash=hash_password(password), role=role, at=now)


def set_password(repo, user, password: str) -> None:
    check_new_password(password, user.username)
    repo.update_user(user.id, password_hash=hash_password(password))
    repo.delete_sessions(user_id=user.id)  # sign out everywhere


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(repo, user, *, now: datetime, hours: int) -> str:
    token = secrets.token_urlsafe(32)
    repo.add_session(token_hash=_token_hash(token), user_id=user.id, csrf=secrets.token_urlsafe(24), at=now,
                     expires_at=now + timedelta(hours=hours))
    repo.update_user(user.id, last_login_at=now)
    repo.delete_sessions(expired_before=now)
    return token


def lookup_session(repo, token: str | None, *, now: datetime):
    """(user, session) for a live session, else (None, None)."""
    if not token or len(token) > 200:
        return None, None
    session = repo.session_by_hash(_token_hash(token))
    if session is None or session.expires_at <= now:
        return None, None
    user = repo.user(session.user_id)
    if user is None or user.disabled:
        return None, None
    return user, session


def end_session(repo, token: str | None) -> None:
    if token:
        repo.delete_sessions(token_hash=_token_hash(token))


class LoginThrottle:
    """At most `limit` failed sign-ins per (name, address) in `window` seconds."""

    def __init__(self, limit: int = 5, window: float = 900.0, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._failures: dict[tuple[str, str], list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key) -> list[float]:
        cutoff = self.clock() - self.window
        recent = [t for t in self._failures.get(key, []) if t > cutoff]
        self._failures[key] = recent
        return recent

    def blocked(self, username: str, address: str) -> bool:
        with self._lock:
            return len(self._recent((username, address))) >= self.limit

    def failed(self, username: str, address: str) -> None:
        with self._lock:
            self._recent((username, address)).append(self.clock())

    def succeeded(self, username: str, address: str) -> None:
        with self._lock:
            self._failures.pop((username, address), None)
