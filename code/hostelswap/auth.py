"""Password hashing and session-cookie auth.

No external auth provider: passwords are salted PBKDF2 hashes (stdlib
only), and a session is an opaque random token stored server-side in
`sessions`, handed to the browser as an httpOnly cookie.
"""

import hashlib
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import Cookie, Depends, HTTPException, Request

from . import db

COOKIE_NAME = "hostelswap_session"
SESSION_LIFETIME = timedelta(days=7)
_ITERATIONS = 600_000
_LEGACY_ITERATIONS = 200_000
MIN_PASSWORD_LENGTH = 8
# Every account starts with this; it is for testing and students are told so.
DEFAULT_PASSWORD = "swap1234"

# Every authenticated request used to re-read the session row, so one
# page load paid that round trip six or seven times over. The token is
# opaque and the row it resolves to changes only on logout, which clears
# this cache, so a short memory of it is safe. It is per process, so a
# restart or a second worker simply reads the row again.
SESSION_CACHE_TTL = 30.0
_session_cache: dict[str, tuple[float, "CurrentUser"]] = {}


def forget_session(token: str | None) -> None:
    """Drop a cached session, so a logout takes effect immediately."""
    if token:
        _session_cache.pop(token, None)


def hash_password(password: str) -> str:
    """`pbkdf2$<iterations>$<salt>$<digest>`: the cost travels with the hash,
    so raising it later does not lock out anyone hashed under the old one."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _ITERATIONS)
    return f"pbkdf2${_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if stored.startswith("pbkdf2$"):
        try:
            _, iterations, salt, expected = stored.split("$")
            rounds = int(iterations)
        except ValueError:
            return False
    else:  # legacy `salt$digest`, hashed at the old cost
        salt, _, expected = stored.partition("$")
        rounds = _LEGACY_ITERATIONS
    if not salt or not expected:
        return False
    try:
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), rounds)
    except ValueError:
        return False
    return secrets.compare_digest(digest.hex(), expected)


def needs_rehash(stored: str) -> bool:
    return not stored.startswith(f"pbkdf2${_ITERATIONS}$")


def new_temporary_password() -> str:
    """Readable one-time password: no look-alike characters (0/O, 1/l/I)."""
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(12))


def check_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > 128:
        raise ValueError("password must be at most 128 characters")


def clear_session_cache() -> None:
    _session_cache.clear()


class LoginLimiter:
    """Stops password guessing: after `max_failures` wrong attempts for one
    account-from-one-address inside `window` seconds, further attempts are
    refused until the oldest failure ages out. In memory and per process,
    which bounds a single worker; put a proxy limit in front for more."""

    def __init__(self, max_failures: int = 5, window: float = 15 * 60):
        self.max_failures = max_failures
        self.window = window
        self._failures: dict[str, list[float]] = {}

    def _recent(self, key: str) -> list[float]:
        cutoff = time.monotonic() - self.window
        recent = [t for t in self._failures.get(key, []) if t > cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def retry_after(self, key: str) -> int:
        """Seconds to wait, or 0 when an attempt is allowed."""
        recent = self._recent(key)
        if len(recent) < self.max_failures:
            return 0
        return max(1, int(recent[0] + self.window - time.monotonic()) + 1)

    def record_failure(self, key: str) -> None:
        self._recent(key)
        self._failures.setdefault(key, []).append(time.monotonic())

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)


login_limiter = LoginLimiter()
# Counts every reset request, not only failures: the answer is the same
# whether or not the address is registered, so only volume can be limited.
reset_limiter = LoginLimiter(max_failures=3, window=15 * 60)

RESET_LIFETIME = timedelta(minutes=30)


def new_reset_token() -> tuple[str, str]:
    """(token for the link, hash to store)."""
    token = secrets.token_urlsafe(32)
    return token, hash_reset_token(token)


def hash_reset_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class CurrentUser:
    id: str
    roll_no: str
    name: str
    role: str
    must_change_password: bool = False
    profile_completed: bool = False


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def session_expiry() -> datetime:
    return datetime.now(timezone.utc) + SESSION_LIFETIME


def current_user(
    request: Request,
    session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> CurrentUser:
    connection = db.dsn()
    if not connection or not session:
        raise HTTPException(status_code=401, detail="not logged in")

    cached = _session_cache.get(session)
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]

    row = db.fetch_session_user(connection, session)
    if row is None:
        _session_cache.pop(session, None)
        raise HTTPException(status_code=401, detail="session expired or invalid")
    user = CurrentUser(**row)
    # Only remember an account with nothing left to do. One still owing a
    # profile or a password change is about to change state on whichever
    # worker handles that request, and the other worker's cached copy would
    # keep refusing it until the entry aged out.
    if (user.profile_completed or user.role != "student") and not user.must_change_password:
        _session_cache[session] = (time.monotonic() + SESSION_CACHE_TTL, user)
    return user


def require_role(role: str):
    def dependency(user: CurrentUser = Depends(current_user)) -> CurrentUser:
        if user.role != role:
            raise HTTPException(status_code=403, detail=f"{role} access required")
        if user.must_change_password:
            raise HTTPException(status_code=403, detail="password change required")
        if user.role == "student" and not user.profile_completed:
            raise HTTPException(status_code=403, detail="profile incomplete")
        return user

    return dependency
