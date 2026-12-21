"""Environment profiles for the QA team.

Source, in order:
  1. the active project's ``project.toml`` (any application — see ``oapw.project``);
  2. fallback for a plain checkout: ``OAPW_URL_{ENV}_{SERVICE}`` variables in ``.env``.

Production is never a target (owner's decision, 15 Dec 2026): an environment named prod/production/
prd/live, or marked ``mode = "denied"``, is refused, and its hosts are blocked by the policy layer
together with the project's ``production_hosts`` suffixes and ``OAPW_PRODUCTION_HOSTS``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

from oapw.project import Project, current
from oapw.project.profile import PRODUCTION_NAMES

ENV_ALIASES = {"release": "rc", "staging": "stg", "production": "prod", "prd": "prod"}
FALLBACK_MODES = {"dev": "full", "qa": "full", "rc": "allowlist", "stg": "read_mostly"}


def canonical_host(host: str | None) -> str:
    """Canonical hostname for comparisons (issue #18): lowercase, no
    trailing dot, IDNA/punycode-normalized — so ``prod.example.com.`` and
    ``xn--`` variants cannot slip past exact/suffix production checks."""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return ""
    try:
        return h.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        return h


class EnvError(ValueError):
    pass


@dataclass(frozen=True)
class EnvProfile:
    name: str
    services: dict[str, str] = field(default_factory=dict)   # service key -> base URL
    mode: str = "full"
    allow_write_paths: tuple[str, ...] = ()
    web_key: str = "web"
    api_key: str = "api"
    login_paths: tuple[str, ...] = ()
    extra_write_hosts: tuple[str, ...] = ()
    login_hosts: tuple[str, ...] = ()                          # pinned sign-in hosts (exact IdP tenants)
    read_hosts: tuple[str, ...] = ()                           # extra hosts reads may go to (suffixes)
    project: str = ""
    login_url: str = ""
    aliases: tuple[tuple[str, str], ...] = ()                 # the project's short names for services

    @property
    def web_url(self) -> str:
        return self.services.get(self.web_key) or next(
            (u for k, u in self.services.items() if k.endswith("web")), next(iter(self.services.values()), "")
        )

    @property
    def api_url(self) -> str:
        return self.services.get(self.api_key) or next(
            (u for k, u in self.services.items() if k.endswith("api")), ""
        )

    def url(self, service: str) -> str:
        """A service's base URL by key, by the project's short name for it, or by ``<name>_web``."""
        key = service.strip().lower()
        if not key:
            return ""
        if key in ("web", "app"):
            return self.web_url
        if key == "api" and self.api_url:
            return self.api_url
        alias = dict(self.aliases).get(key, "")
        for candidate in (key, key.replace("-", "_"), alias, f"{key}_web", f"{key.replace('-', '_')}_api"):
            if candidate and candidate in self.services:
                return self.services[candidate]
        return ""

    @property
    def hosts(self) -> frozenset[str]:
        return frozenset(h for h in (urlparse(u).hostname for u in self.services.values()) if h)


def canonical(name: str) -> str:
    n = name.strip().lower()
    return ENV_ALIASES.get(n, n)


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass


def _dotenv_services(env: str) -> dict[str, str]:
    prefix = f"OAPW_URL_{env.upper()}_"
    return {k[len(prefix):].lower(): v.strip() for k, v in os.environ.items()
            if k.startswith(prefix) and v.strip()}


def _refuse_production(name: str, valid: list[str]) -> EnvError:
    return EnvError(f"'{name}' is production. Production is not a test target for the QA team "
                    f"(owner's decision). Use one of: {', '.join(valid) or 'none configured'}.")


def _from_project(project: Project, name: str) -> EnvProfile:
    valid = [e.name for e in project.test_environments]
    env = project.environments.get(name) or project.environments.get(canonical(name))
    if (env and env.is_production) or canonical(name) in PRODUCTION_NAMES:
        raise _refuse_production(name, valid)
    if env is None:
        raise EnvError(f"Project '{project.slug}' has no environment '{name}'. Valid options: {', '.join(valid)}.")
    if not env.services:
        raise EnvError(f"Environment '{env.name}' has no service URLs yet. Add them in the project settings.")
    return EnvProfile(
        name=env.name, services=dict(env.services), mode=env.mode,
        allow_write_paths=tuple(env.allow_write_paths), web_key=project.web_service,
        api_key=project.api_service, login_paths=tuple(project.login_paths),
        extra_write_hosts=tuple(project.extra_write_hosts), login_hosts=tuple(project.login_hosts),
        read_hosts=tuple(project.read_hosts),
        project=project.slug, login_url=env.login_url,
        aliases=tuple((k.lower(), v) for k, v in project.service_aliases.items()),
    )


def load_env(name: str, _for_run: bool = True) -> EnvProfile:
    """Return the profile for a test environment. Production is refused.

    A bundle-imported project still in quarantine refuses to run until its network destinations
    and write permissions are confirmed (``_for_run=False`` is for validation-only callers).
    """
    project = current()
    if project is not None:
        if _for_run:
            from oapw.project.bundle import is_quarantined
            if is_quarantined(project.slug, "network") or is_quarantined(project.slug, "write_permissions"):
                raise EnvError(f"Project '{project.slug}' was imported from a bundle and is quarantined: "
                               "confirm its network destinations and write permissions before running tests.")
        return _from_project(project, name)

    _load_dotenv()
    env = canonical(name)
    valid = list(FALLBACK_MODES)
    if env in PRODUCTION_NAMES:
        raise _refuse_production(name, valid)
    services = _dotenv_services(env)
    if not services:
        raise EnvError(f"Unknown environment '{name}'. Valid options: {', '.join(valid)}.")
    return EnvProfile(name=env, services=services, mode=FALLBACK_MODES.get(env, "read_mostly"))


def test_env_names() -> list[str]:
    project = current()
    if project is not None:
        return [e.name for e in project.test_environments]
    _load_dotenv()
    return [e for e in FALLBACK_MODES if _dotenv_services(e)]


def _production_suffixes() -> set[str]:
    suffixes = {s.strip().lower() for s in os.environ.get("OAPW_PRODUCTION_HOSTS", "").split(",") if s.strip()}
    project = current()
    if project is not None:
        suffixes |= {s.lower() for s in project.production_hosts}
    return suffixes


def prod_hosts() -> frozenset[str]:
    """Exact hosts of every production environment (project ones, or OAPW_URL_PROD_* in .env)."""
    project = current()
    urls: list[str] = []
    if project is not None:
        for env in project.environments.values():
            if env.is_production:
                urls.extend(env.services.values())
    _load_dotenv()
    for name in PRODUCTION_NAMES:
        urls.extend(_dotenv_services(name).values())
    return frozenset(h for h in (canonical_host(urlparse(u).hostname) for u in urls) if h)


def is_prod_host(host: str | None) -> bool:
    if not host:
        return False
    host = canonical_host(host)
    if host in prod_hosts():
        return True
    return any(host == s or host.endswith("." + s)
               for s in (canonical_host(s) for s in _production_suffixes()))
