"""Policy layer — a guard enforced in code below the model.

Every request a testing agent makes (browser or API) goes through ``Policy.check``. The rules:

1. Production hosts are always blocked, in every environment (owner's decision, 15 Dec 2026).
2. While the STOP file exists, every write is blocked.
3. Write methods (POST/PUT/PATCH/DELETE) depend on the environment mode and the agent:
     full          dev, qa   writes allowed to the environment's own hosts, for agents that may write
     allowlist     rc        writes only to allow-listed paths (login and agent-specific)
     read_mostly   stg       only login writes
   Agents without the ``writes`` capability may only send login writes, whatever the environment.
4. Writes to hosts outside the environment are blocked (no leaking test data into other systems),
   unless the host is listed in OAPW_TEAM_EXTRA_WRITE_HOSTS.
5. Sign-in through an identity provider outside the environment (AWS Cognito, Auth0, Microsoft
   Entra / B2C, Okta, or a host the project lists as a sign-in host) counts as a login write, but
   only its sign-in calls: Cognito by its operation name, the others by login-like paths. Sign-up,
   password changes and profile updates there stay blocked.

Blocked and allowed writes go to the ledger. A prompt cannot loosen any of this.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from oapw.team import ledger
from oapw.team.envs import EnvProfile, is_prod_host
from oapw.team.store import stop_file

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Route

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

LOGIN_PATHS = re.compile(
    r"/(api/)?(auth|account|accounts|login|logout|signin|sign-in|token|connect/token|oauth2?|session|sessions)(/|$|\?)",
    re.I,
)

# Hosted identity providers an app may sign in through.
IDP_HOSTS = re.compile(
    r"(^cognito-idp\.[a-z0-9-]+\.amazonaws\.com$|^cognito-identity\.[a-z0-9-]+\.amazonaws\.com$"
    r"|\.amazoncognito\.com$|(^|\.)auth0\.com$|^login\.microsoftonline\.com$|\.b2clogin\.com$"
    r"|\.okta(preview)?\.com$|\.oktapreview\.com$)",
    re.I,
)
COGNITO_API = re.compile(r"^cognito-(idp|identity)\.[a-z0-9-]+\.amazonaws\.com$", re.I)
# Cognito's API is one URL; the operation is in the X-Amz-Target header. Only these sign a user in or out.
COGNITO_SIGN_IN_OPS = frozenset({
    "InitiateAuth", "RespondToAuthChallenge", "GetUser", "GetTokensFromRefreshToken", "RevokeToken",
    "GlobalSignOut", "ConfirmDevice", "UpdateDeviceStatus", "GetId", "GetCredentialsForIdentity",
    "GetOpenIdToken",
})
IDP_LOGIN_PATHS = re.compile(r"/(authn|authorize|u/login|login\.srf)(/|$|\?)", re.I)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""


@dataclass
class Policy:
    env: EnvProfile
    agent: str
    task_id: str = ""
    may_write: bool = False
    allow_write_paths: tuple[str, ...] = ()
    blocked: list[str] = field(default_factory=list)   # recorded for the evidence bundle

    @property
    def mode(self) -> str:
        return self.env.mode

    def _extra_write_hosts(self) -> set[str]:
        raw = os.environ.get("OAPW_TEAM_EXTRA_WRITE_HOSTS", "")
        return {h.strip().lower() for h in raw.split(",") if h.strip()} | {
            h.lower() for h in self.env.extra_write_hosts
        }

    def _is_login(self, path: str) -> bool:
        return bool(LOGIN_PATHS.search(path)) or any(re.search(p, path) for p in self.env.login_paths)

    def _is_idp(self, host: str) -> bool:
        return bool(IDP_HOSTS.search(host)) or host in {h.strip().lower() for h in self.env.login_hosts}

    def _idp_sign_in(self, host: str, path: str, headers: dict[str, str] | None) -> Decision:
        """A write to an identity provider: allowed only when it signs a user in or out."""
        if COGNITO_API.match(host):
            target = {k.lower(): v for k, v in (headers or {}).items()}.get("x-amz-target", "")
            op = target.rsplit(".", 1)[-1]
            if op in COGNITO_SIGN_IN_OPS:
                return Decision(True)
            return Decision(False, f"{host}: only sign-in calls are allowed, not {op or 'this call'}")
        if self._is_login(path) or IDP_LOGIN_PATHS.search(path):
            return Decision(True)
        return Decision(False, f"{host} is a sign-in provider: only its sign-in paths are allowed, not {path}")

    def check(self, method: str, url: str, headers: dict[str, str] | None = None) -> Decision:
        method = method.upper()
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()

        if is_prod_host(host):
            return Decision(False, f"production host {host} is never tested")

        if parsed.scheme not in ("http", "https") or method not in WRITE_METHODS:
            return Decision(True)

        if stop_file().exists():
            return Decision(False, "STOP is set: every write is refused")

        is_login = self._is_login(parsed.path or "/")
        in_env = host in self.env.hosts
        if not in_env and self._is_idp(host):
            return self._idp_sign_in(host, parsed.path or "/", headers)
        if not in_env and host not in self._extra_write_hosts():
            return Decision(False, f"write to {host}, which is outside the {self.env.name} environment")

        if is_login:
            return Decision(True)
        if not self.may_write:
            return Decision(False, f"agent '{self.agent}' may not send writes")
        if self.mode == "full":
            return Decision(True)
        allowed_paths = (*self.allow_write_paths, *self.env.allow_write_paths)
        if self.mode == "allowlist" and any(re.search(p, parsed.path or "/") for p in allowed_paths):
            return Decision(True)
        return Decision(False, f"{self.env.name} is '{self.mode}': {method} {parsed.path} is not allowed")

    def enforce(self, method: str, url: str, headers: dict[str, str] | None = None) -> Decision:
        """Check, then ledger: every write (allowed or not) and every blocked request."""
        decision = self.check(method, url, headers)
        if not decision.allowed:
            self.blocked.append(f"{method.upper()} {url} — {decision.reason}")
            ledger.log(self.agent, "BLOCKED", f"{method.upper()} {url} ({decision.reason})", self.task_id)
        elif method.upper() in WRITE_METHODS:
            ledger.log(self.agent, "write", f"{method.upper()} {url}", self.task_id)
        return decision

    def assert_allowed(self, method: str, url: str) -> None:
        decision = self.enforce(method, url)
        if not decision.allowed:
            raise PolicyViolation(decision.reason)

    async def install(self, context: BrowserContext) -> None:
        """Route every request of a browser context through the policy."""

        async def _handler(route: Route) -> None:
            request = route.request
            if self.enforce(request.method, request.url, request.headers).allowed:
                await route.continue_()
            else:
                await route.abort("blockedbyclient")

        await context.route("**/*", _handler)


class PolicyViolation(PermissionError):
    pass
