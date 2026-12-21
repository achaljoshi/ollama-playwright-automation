"""Policy layer — a guard enforced in code below the model.

Every request a testing agent makes (browser or API) goes through ``Policy.check``. The rules:

1. Production hosts are always blocked, in every environment (owner's decision, 15 Dec 2026).
2. Reads are default-deny: only the environment's own hosts, identity-provider hosts, a small
   built-in list of static-asset CDNs, and hosts the project lists in ``read_hosts`` may be read.
   Loopback, private, link-local and metadata destinations are blocked (an environment service
   the owner configured on such a host is the one exception, and never for link-local/metadata).
3. While the STOP file exists, every write is blocked.
4. Write methods (POST/PUT/PATCH/DELETE) depend on the environment mode and the agent:
     full          dev, qa   writes allowed to the environment's own hosts, for agents that may write
     allowlist     rc        writes only to allow-listed paths (login and agent-specific)
     read_mostly   stg       only login writes
   Agents without the ``writes`` capability may only send login writes, whatever the environment.
5. "Login write" is narrow: exact sign-in path shapes only. Account deletion, password changes,
   registration and client-credentials token minting are never sign-in, whatever the path.
   Owner-supplied login-path regexes that would match such paths are ignored as too broad.
6. Sign-in through an identity provider outside the environment counts as a login write only for
   its sign-in calls. Tenant providers (Auth0, Okta, B2C, Cognito hosted UI) must be pinned by
   exact host in the project's ``login_hosts``; shared endpoints (Microsoft, the Cognito APIs)
   are recognised by host and, for Cognito, by operation name.
7. Redirects are re-checked at every hop (``fetch`` below and the Playwright request helper):
   a redirect may not escape the allowlist, and credentials never ride to a different host.

Blocked and allowed writes go to the ledger. A prompt cannot loosen any of this.
"""

from __future__ import annotations

import ipaddress
import os
import posixpath
import re
import socket
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

import httpx

from oapw.team import ledger
from oapw.team.envs import EnvProfile, canonical_host, is_prod_host
from oapw.team.store import stop_file

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Route

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# Static-asset hosts a real page legitimately loads from. Suffix-matched; projects extend
# this with read_hosts. Anything else outside the environment is refused.
CDN_HOSTS = (
    "fonts.googleapis.com", "fonts.gstatic.com", "cdn.jsdelivr.net", "unpkg.com",
    "cdnjs.cloudflare.com", "ajax.googleapis.com", "code.jquery.com", "cdn.datatables.net",
    "use.fontawesome.com", "ka-f.fontawesome.com", "cdn.tailwindcss.com", "cdn.bootcdn.net",
    "stackpath.bootstrapcdn.com", "maxcdn.bootstrapcdn.com", "cdn.jsdelivr.net",
)
METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata.google", "instance-data"})

# Hosted identity providers an app may sign in through.
IDP_HOSTS = re.compile(
    r"(^cognito-idp\.[a-z0-9-]+\.amazonaws\.com$|^cognito-identity\.[a-z0-9-]+\.amazonaws\.com$"
    r"|\.amazoncognito\.com$|(^|\.)auth0\.com$|^login\.microsoftonline\.com$|\.b2clogin\.com$"
    r"|\.okta(preview)?\.com$|\.oktapreview\.com$)",
    re.I,
)
# Tenant-subdomain providers: the tenant is part of the host, so the exact host must be pinned.
TENANT_IDP_HOSTS = re.compile(
    r"(\.amazoncognito\.com$|(^|\.)auth0\.com$|\.b2clogin\.com$|\.okta(preview)?\.com$|\.oktapreview\.com$)",
    re.I,
)
COGNITO_API = re.compile(r"^cognito-(idp|identity)\.[a-z0-9-]+\.amazonaws\.com$", re.I)
# Cognito's API is one URL; the operation is in the X-Amz-Target header. Only these sign a user
# in or out — identity-pool operations that mint credentials are deliberately absent.
COGNITO_SIGN_IN_OPS = frozenset({
    "InitiateAuth", "RespondToAuthChallenge", "GetUser", "GetTokensFromRefreshToken", "RevokeToken",
    "GlobalSignOut", "ConfirmDevice", "UpdateDeviceStatus",
})
IDP_LOGIN_PATHS = re.compile(r"/(authn|authorize|u/login|login\.srf)(/|$|\?)", re.I)

_LOGIN_SEGMENTS = frozenset({
    "login", "signin", "sign-in", "logout", "signout", "sign-out", "authn", "authorize", "sso",
    "login.srf",
})
_TOKEN_PARENTS = frozenset({"api", "auth", "oauth", "oauth2", "connect", "openid-connect"})
_DENY_SEGMENTS = frozenset({
    "delete", "destroy", "register", "signup", "sign-up", "change-password", "reset-password",
    "forgot-password", "password-change", "password-reset", "mint",
})
_CLIENT_CREDENTIALS = re.compile(r"grant_type[\"']?\s*[:=]\s*[\"']?client_credentials", re.I)
# An owner login-path regex that matches any of these is too broad to trust as a sign-in rule.
_LOGIN_PROBES = ("/account/delete", "/admin/users", "/anything-at-all")


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""


@lru_cache(maxsize=512)
def _resolve(host: str) -> tuple[str, ...]:
    try:
        return tuple(sorted({str(info[4][0]) for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}))
    except OSError:
        return ()


# Explicit private ranges (not ip.is_global: proxied/fake-IP DNS answers in 198.18.0.0/15 are
# a normal public-internet artefact and must not make every public host look private).
_PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "100.64.0.0/10",
    "0.0.0.0/8", "240.0.0.0/4", "::1/128", "fc00::/7",
))


def _ip_reason(ip_text: str, *, configured: bool) -> str:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return ""
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified or str(ip) == "169.254.169.254":
        return "link-local/metadata destinations are never tested"
    if not configured and any(ip in net for net in _PRIVATE_NETS):
        return "private or loopback destinations are outside the test environment"
    return ""


def unsafe_host_reason(host: str, *, configured: bool = False) -> str:
    """Why a host is unsafe to contact at all ("" = fine). ``configured`` = an owner-set env service."""
    host = canonical_host(host)
    if not host:
        return "the URL has no host"
    if host in METADATA_HOSTS:
        return "cloud metadata destinations are never tested"
    if host.endswith(".local") and not configured:
        return "local-network (.local) destinations are outside the test environment"
    reason = _ip_reason(host, configured=configured)
    if reason:
        return reason
    if not configured:
        for resolved in _resolve(host):
            reason = _ip_reason(resolved, configured=False)
            if reason:
                return f"{host} resolves to {resolved}: {reason}"
    return ""


def check_destination(url: str, *, first_host: str = "") -> Decision:
    """The guard for owner-configured fetches without an environment policy (connectors, deploys).

    Production and metadata destinations are always refused; a redirect that leaves the first
    host for a private or loopback destination is refused too.
    """
    parsed = urlparse(url)
    host = canonical_host(parsed.hostname)
    if parsed.scheme not in ("http", "https"):
        return Decision(False, f"scheme {parsed.scheme or '(none)'} is not fetched")
    if is_prod_host(host):
        return Decision(False, f"production host {host} is never fetched")
    if host in METADATA_HOSTS:
        return Decision(False, "cloud metadata destinations are never fetched")
    reason = _ip_reason(host, configured=False)
    if reason and "link-local" in reason:
        return Decision(False, reason)
    if first_host and host != first_host:
        reason = unsafe_host_reason(host)
        if reason:
            return Decision(False, f"redirect to {host} refused: {reason}")
    return Decision(True)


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

    def _read_hosts(self) -> tuple[str, ...]:
        raw = os.environ.get("OAPW_TEAM_EXTRA_READ_HOSTS", "")
        extra = tuple(h.strip().lower() for h in raw.split(",") if h.strip())
        return (*CDN_HOSTS, *(h.lower() for h in self.env.read_hosts), *extra)

    def _pinned_login_hosts(self) -> set[str]:
        return {h.strip().lower() for h in self.env.login_hosts if h.strip()}

    def _is_idp(self, host: str) -> bool:
        return bool(IDP_HOSTS.search(host)) or host in self._pinned_login_hosts()

    def _owner_login_match(self, path: str) -> bool:
        for pattern in self.env.login_paths:
            try:
                compiled = re.compile(pattern)
            except re.error:
                continue
            if any(compiled.search(probe) for probe in _LOGIN_PROBES):
                continue            # too broad to be a sign-in rule: ignored, never trusted
            if compiled.search(path):
                return True
        return False

    def _is_login(self, path: str, method: str = "POST", body: str | bytes | None = None) -> bool:
        segments = [s.lower() for s in (path or "/").split("/") if s]
        if any(s in _DENY_SEGMENTS for s in segments):
            return False
        if "password" in segments and any(s in ("change", "reset", "forgot", "update") for s in segments):
            return False
        text = body.decode("utf-8", "ignore") if isinstance(body, bytes) else (body or "")
        if segments and segments[-1] == "token":
            if _CLIENT_CREDENTIALS.search(text):
                return False        # minting a client-credentials token is not signing a user in
            if len(segments) == 1 or any(s in _TOKEN_PARENTS for s in segments[-3:-1]):
                return True
        if any(s in _LOGIN_SEGMENTS for s in segments):
            return True
        if method.upper() == "POST" and segments and segments[-1] in ("session", "sessions"):
            return True
        if "saml" in segments and any(s in ("acs", "sso", "login") for s in segments):
            return True
        return self._owner_login_match(path or "/")

    def _idp_sign_in(self, host: str, path: str, headers: dict[str, str] | None,
                     body: str | bytes | None = None) -> Decision:
        """A write to an identity provider: allowed only when it signs a user in or out."""
        if COGNITO_API.match(host):
            target = {k.lower(): v for k, v in (headers or {}).items()}.get("x-amz-target", "")
            op = target.rsplit(".", 1)[-1]
            if op in COGNITO_SIGN_IN_OPS:
                return Decision(True)
            return Decision(False, f"{host}: only sign-in calls are allowed, not {op or 'this call'}")
        if TENANT_IDP_HOSTS.search(host) and host not in self._pinned_login_hosts():
            return Decision(False, f"{host} is a sign-in provider tenant that is not pinned: "
                                   "add its exact host to the project's login hosts to use it")
        if self._is_login(path, "POST", body) or IDP_LOGIN_PATHS.search(path):
            return Decision(True)
        return Decision(False, f"{host} is a sign-in provider: only its sign-in paths are allowed, not {path}")

    def _configured_origin(self, parsed) -> bool:
        """True when scheme+host+port exactly match an environment service the owner configured."""
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme in ("https", "wss") else 80)
        for url in self.env.services.values():
            svc = urlparse(url)
            svc_port = svc.port or (443 if svc.scheme in ("https", "wss") else 80)
            if (svc.hostname or "").lower() == host and svc_port == port:
                return True
        return False

    def _in_env(self, parsed) -> bool:
        """Environment membership: host-based for public hosts; for private/loopback hosts only
        the exact configured service origin counts (another port is another local service)."""
        host = (parsed.hostname or "").lower()
        if host not in self.env.hosts:
            return False
        try:
            ip = ipaddress.ip_address(host)
            private = ip.is_link_local or any(ip in net for net in _PRIVATE_NETS)
        except ValueError:
            private = host in ("localhost",) or host.endswith(".local")
        return self._configured_origin(parsed) if private else True

    def _read_allowed(self, host: str, parsed=None) -> Decision:
        if parsed is not None and self._in_env(parsed):
            return Decision(True)
        if parsed is None and host in self.env.hosts:
            return Decision(True)
        if self._is_idp(host):
            return Decision(True)
        if any(host == suffix or host.endswith("." + suffix) for suffix in self._read_hosts()):
            return Decision(True)
        return Decision(False, f"read from {host}, which is outside the {self.env.name} environment "
                               "and its read allowlist")

    def check(self, method: str, url: str, headers: dict[str, str] | None = None,
              body: str | bytes | None = None) -> Decision:
        method = method.upper()
        parsed = urlparse(url)
        # Issue #18: canonical host (trailing dot / IDNA) and a dot-segment
        # normalized path, so checks see the path the server will resolve.
        host = canonical_host(parsed.hostname)
        path = posixpath.normpath("/" + (parsed.path or "/").lstrip("/"))

        if parsed.scheme in ("data", "blob", "about"):
            return Decision(True)               # no network involved
        if parsed.scheme not in ("http", "https", "ws", "wss"):
            return Decision(False, f"scheme {parsed.scheme or '(none)'} is not allowed")
        if is_prod_host(host):
            return Decision(False, f"production host {host} is never tested")
        reason = unsafe_host_reason(host, configured=self._configured_origin(parsed))
        if reason:
            return Decision(False, f"{host}: {reason}")
        if method in READ_METHODS:
            return self._read_allowed(host, parsed)
        if method not in WRITE_METHODS:
            return Decision(False, f"method {method} is not allowed")

        if stop_file().exists():
            return Decision(False, "STOP is set: every write is refused")

        is_login = self._is_login(path, method, body)
        in_env = self._in_env(parsed)
        if not in_env and self._is_idp(host):
            return self._idp_sign_in(host, path, headers, body)
        if not in_env and host not in self._extra_write_hosts():
            return Decision(False, f"write to {host}, which is outside the {self.env.name} environment")

        if is_login:
            return Decision(True)
        if not self.may_write:
            return Decision(False, f"agent '{self.agent}' may not send writes")
        if self.mode == "full":
            return Decision(True)
        allowed_paths = (*self.allow_write_paths, *self.env.allow_write_paths)
        if self.mode == "allowlist" and any(re.search(p, path) for p in allowed_paths):
            return Decision(True)
        return Decision(False, f"{self.env.name} is '{self.mode}': {method} {path} is not allowed")

    def enforce(self, method: str, url: str, headers: dict[str, str] | None = None,
                body: str | bytes | None = None) -> Decision:
        """Check, then ledger: every write (allowed or not) and every blocked request."""
        decision = self.check(method, url, headers, body)
        if not decision.allowed:
            self.blocked.append(f"{method.upper()} {url} — {decision.reason}")
            ledger.log(self.agent, "BLOCKED", f"{method.upper()} {url} ({decision.reason})", self.task_id)
        elif method.upper() in WRITE_METHODS:
            ledger.log(self.agent, "write", f"{method.upper()} {url}", self.task_id)
        return decision

    def assert_allowed(self, method: str, url: str, body: str | bytes | None = None) -> None:
        decision = self.enforce(method, url, body=body)
        if not decision.allowed:
            raise PolicyViolation(decision.reason)

    async def install(self, context: BrowserContext) -> None:
        """Route every request of a browser context through the policy."""

        async def _handler(route: Route) -> None:
            request = route.request
            try:
                body = request.post_data
            except Exception:
                body = None
            if self.enforce(request.method, request.url, request.headers, body).allowed:
                await route.continue_()
            else:
                await route.abort("blockedbyclient")

        await context.route("**/*", _handler)

        async def _ws_handler(ws_route) -> None:  # type: ignore[no-untyped-def]
            # Issue #18: WebSocket traffic goes through the same check;
            # service workers are blocked at context creation (browser.py).
            url = ws_route.url
            if self.enforce("GET", url).allowed:
                await ws_route.connect_to_server()
            else:
                await ws_route.close(code=4403, reason="blocked by policy")

        try:
            await context.route_web_socket("**/*", _ws_handler)
        except Exception:
            pass  # older Playwright without route_web_socket: HTTP routing still applies


class PolicyViolation(PermissionError):
    pass


def _body_text(content: Any, json_body: Any, data: Any) -> str:
    if isinstance(content, bytes):
        return content.decode("utf-8", "ignore")
    if isinstance(content, str):
        return content
    if json_body is not None:
        import json as _json
        return _json.dumps(json_body)
    if isinstance(data, dict):
        return "&".join(f"{k}={v}" for k, v in data.items())
    return str(data or "")


async def fetch(client: httpx.AsyncClient, method: str, url: str, *, policy: Policy | None = None,
                headers: dict[str, str] | None = None, content: Any = None, json: Any = None,
                data: Any = None, max_redirects: int = 5) -> httpx.Response:
    """HTTP with every redirect hop re-checked; credentials never ride to a different host.

    With a ``policy`` every hop must pass it. Without one, the generic destination guard applies
    (production/metadata always refused, private destinations refused after a cross-host hop).
    Raises PolicyViolation when a hop is refused.
    """
    headers = dict(headers or {})
    first_host = (urlparse(url).hostname or "").lower()
    current_method, current_url = method.upper(), url
    current_content, current_json, current_data = content, json, data
    strip_credentials = False
    for _hop in range(max_redirects + 1):
        body = _body_text(current_content, current_json, current_data)
        if policy is not None:
            decision = policy.enforce(current_method, current_url, headers, body)
        else:
            decision = check_destination(current_url, first_host=first_host)
        if not decision.allowed:
            raise PolicyViolation(decision.reason)
        request = client.build_request(current_method, current_url, headers=headers,
                                       content=current_content, json=current_json, data=current_data)
        if strip_credentials:
            # Client-level headers are merged by build_request; remove credentials explicitly so
            # they cannot ride a cross-host (or downgrade) redirect hop.
            for name in ("authorization", "cookie"):
                request.headers.pop(name, None)
        response = await client.send(request, follow_redirects=False)
        location = response.headers.get("location", "")
        if response.status_code not in REDIRECT_STATUSES or not location:
            return response
        next_url = urljoin(current_url, location)
        next_host = (urlparse(next_url).hostname or "").lower()
        downgrade = urlparse(current_url).scheme == "https" and urlparse(next_url).scheme == "http"
        if next_host != (urlparse(current_url).hostname or "").lower() or downgrade:
            strip_credentials = True
            headers = {k: v for k, v in headers.items() if k.lower() not in ("authorization", "cookie")}
        if response.status_code == 303 and current_method != "HEAD":
            current_method = "GET"
        elif response.status_code in (301, 302) and current_method == "POST":
            current_method = "GET"
        if current_method == "GET":
            current_content = current_json = current_data = None
            headers = {k: v for k, v in headers.items() if k.lower() not in ("content-type", "content-length")}
        current_url = next_url
    raise PolicyViolation(f"too many redirects from {url}")
