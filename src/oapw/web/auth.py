"""Single-user login for the QA Agent Team web app.

The web app was built for one machine: a Host allowlist plus a per-run CSRF
token. That is not authentication — whoever can load the page can read the
token out of it and drive the app. When the app is hosted behind a tunnel
(e.g. a Cloudflare quick tunnel on Muse), a real login must stand in front
of every page and API call. This module is that login:

- The password is stored as a PBKDF2-HMAC-SHA256 hash through the secret
  backend (service ``oapw:web``, key ``password_hash``), never in files or
  project data.
- Sessions are opaque server-side tokens in an HttpOnly cookie; they live
  in memory only, so restarting the app signs everyone out.
- First run (no password yet) is setup mode: a one-time setup code is
  generated, its hash stored in the backend, and the plaintext written to
  ``$OAPW_HOME/muse/setup-code.txt`` (0600) for the operator who runs the
  host — the person who can read that file is the person who owns the app.
- Login attempts are rate-limited per client; repeated setup-code failures
  rotate the code.

Enablement (``resolve_auth_enabled``): ``OAPW_WEB_AUTH=1`` forces auth on,
``=0`` forces it off. Unset, auth is on when the app is hosted (extra hosts
configured) or a password already exists; pure localhost use is unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import time
from pathlib import Path

from fastapi import Request

from oapw.project import secrets as secret_store
from oapw.project.profile import home

log = logging.getLogger("oapw.web.auth")

SERVICE = "oapw:web"
PASSWORD_KEY = "password_hash"
SETUP_CODE_KEY = "setup_code_hash"
PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LEN = 10
SESSION_COOKIE = "oapw_session"
SESSION_TTL_SECONDS = 12 * 60 * 60
MAX_LOGIN_FAILURES = 5
LOCKOUT_SECONDS = 5 * 60
MAX_SETUP_FAILURES = 5

_PUBLIC_PATHS = ("/login", "/setup")


# ── Password hashing ────────────────────────────────────────────────────────

def hash_password(password: str, iterations: int | None = None) -> str:
    """``pbkdf2$<iter>$<salt_b64>$<hash_b64>`` with a fresh 16-byte salt."""
    if iterations is None:
        iterations = PBKDF2_ITERATIONS
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2${}${}${}".format(
        iterations,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check against a ``hash_password`` value; False if malformed."""
    try:
        scheme, iter_s, salt_b64, hash_b64 = stored.split("$", 3)
        if scheme != "pbkdf2":
            return False
        iterations = int(iter_s)
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
    except (ValueError, TypeError):
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(digest, expected)


# ── Stored credentials (secret backend) ─────────────────────────────────────

def get_password_hash() -> str:
    return secret_store.get_secret(SERVICE, PASSWORD_KEY)


def set_password(password: str) -> None:
    secret_store.set_secret(SERVICE, PASSWORD_KEY, hash_password(password))


def clear_password() -> None:
    secret_store.delete_secret(SERVICE, PASSWORD_KEY)


def has_password() -> bool:
    return bool(get_password_hash())


def setup_code_path() -> Path:
    return home() / "muse" / "setup-code.txt"


def ensure_setup_code() -> Path:
    """Generate a fresh one-time setup code: hash to the backend, plaintext to
    ``$OAPW_HOME/muse/setup-code.txt`` (0600). Returns the file path. The code
    itself is never logged or returned to any HTTP caller."""
    code = secrets.token_urlsafe(18)
    secret_store.set_secret(SERVICE, SETUP_CODE_KEY, hash_password(code))
    path = setup_code_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (code + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    log.info("Web login setup is pending; one-time setup code written to %s", path)
    return path


def verify_setup_code(code: str) -> bool:
    stored = secret_store.get_secret(SERVICE, SETUP_CODE_KEY)
    return bool(stored) and verify_password(code, stored)


def clear_setup_code() -> None:
    secret_store.delete_secret(SERVICE, SETUP_CODE_KEY)
    setup_code_path().unlink(missing_ok=True)


# ── Enablement ──────────────────────────────────────────────────────────────

def resolve_auth_enabled(extra_hosts: tuple[str, ...] = (), auth: bool | None = None) -> bool:
    """Decide whether the login gate is on.

    ``OAPW_WEB_AUTH`` wins when set (``1`` on, ``0`` off); then an explicit
    ``auth`` argument; otherwise hosted use (extra hosts) or an existing
    password turns it on, and plain localhost use leaves it off.
    """
    env = os.environ.get("OAPW_WEB_AUTH", "").strip()
    if env == "1":
        return True
    if env == "0":
        return False
    if auth is not None:
        return auth
    return bool(extra_hosts) or has_password()


# ── Sessions + rate limiting ────────────────────────────────────────────────

class SessionStore:
    """In-memory opaque sessions with absolute expiry."""

    def __init__(self, ttl: int = SESSION_TTL_SECONDS) -> None:
        self._ttl = ttl
        self._sessions: dict[str, float] = {}

    def create(self) -> str:
        token = secrets.token_urlsafe(32)
        self._sessions[token] = time.time() + self._ttl
        return token

    def valid(self, token: str) -> bool:
        if not token:
            return False
        expiry = self._sessions.get(token)
        if expiry is None:
            return False
        if expiry <= time.time():
            self._sessions.pop(token, None)
            return False
        return True

    def invalidate(self, token: str) -> None:
        self._sessions.pop(token, None)


class LoginRateLimiter:
    """Per-client failure counter with a timed lockout (in-memory)."""

    def __init__(self, max_failures: int = MAX_LOGIN_FAILURES,
                 lockout: int = LOCKOUT_SECONDS) -> None:
        self._max = max_failures
        self._lockout = lockout
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}

    def locked(self, key: str) -> bool:
        until = self._locked_until.get(key, 0.0)
        if until > time.time():
            return True
        if until:
            self._locked_until.pop(key, None)
            self._failures.pop(key, None)
        return False

    def record_failure(self, key: str) -> None:
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        if count >= self._max:
            self._locked_until[key] = time.time() + self._lockout

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)
        self._locked_until.pop(key, None)


class WebAuth:
    """Runtime auth state for one app instance."""

    def __init__(self) -> None:
        self.sessions = SessionStore()
        self.limiter = LoginRateLimiter()
        self.setup_failures = 0

    @property
    def setup_mode(self) -> bool:
        return not has_password()

    def start(self) -> None:
        """On startup in setup mode, make sure a setup code exists."""
        if self.setup_mode:
            ensure_setup_code()

    def authenticated(self, request: Request) -> bool:
        return self.sessions.valid(request.cookies.get(SESSION_COOKIE, ""))


def client_key(request: Request) -> str:
    """Rate-limit identity: first x-forwarded-for hop behind a tunnel, else peer."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",", 1)[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def cookie_secure(request: Request) -> bool:
    if os.environ.get("OAPW_WEB_COOKIE_SECURE", "").strip() == "1":
        return True
    return request.headers.get("x-forwarded-proto", "").lower() == "https"


def is_public_path(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith("/static/")


def is_api_path(path: str) -> bool:
    return path.startswith(("/api/", "/evidence/"))
