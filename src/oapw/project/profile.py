"""Project profiles: load, save, create, activate."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

PRODUCTION_NAMES = frozenset({"prod", "production", "prd", "live"})
# Tickets and code describe what is built now; wiki pages and documents are often not kept up to date.
DEFAULT_SOURCE_WEIGHTS = {"jira": 1.0, "code": 1.0, "confluence": 0.85, "sharepoint": 0.85, "document": 0.9, "webpage": 0.85}
SOURCE_WEIGHT_RANGE = (0.5, 1.2)
MODES = ("full", "allowlist", "read_mostly", "denied")
_KEYRING_SERVICE = "oapw:persona"


class ProjectError(ValueError):
    pass


@dataclass
class LogSource:
    """Where an environment's server logs can be read (read-only). The key is kept in the OS keyring."""
    type: str = ""                         # appinsights | seq | elastic | loki ("" = none)
    url: str = ""                          # Seq/Elastic/Loki base URL (App Insights: leave empty)
    app_id: str = ""                       # App Insights application id
    index: str = ""                        # Elastic/OpenSearch index pattern, e.g. "app-logs-*"
    query: str = ""                        # extra filter: KQL (App Insights), Seq filter, Lucene (Elastic), LogQL selector (Loki)


@dataclass
class Environment:
    name: str
    mode: str = "full"                     # full | allowlist | read_mostly | denied
    services: dict[str, str] = field(default_factory=dict)
    allow_write_paths: list[str] = field(default_factory=list)
    notes: str = ""
    login_url: str = ""                    # where sign-in starts in this env (default: web URL + login path)
    # Deploy watcher: when the version changes, test the new build without anyone asking.
    deploy_watch: bool = False
    version_url: str = ""                  # e.g. https://api.qa.example.com/version ("" = fingerprint the web app's assets)
    version_pattern: str = ""              # regex with one group, or a JSON key path like "build.version"
    deploy_types: list[str] = field(default_factory=lambda: ["smoke", "regression"])
    openapi_url: str = ""                  # OpenAPI/Swagger spec of this environment's API (contract checks)
    allow_load: bool = False               # light load checks are opt-in per environment
    logs: LogSource = field(default_factory=LogSource)

    @property
    def is_production(self) -> bool:
        if self.mode == "denied":
            return True
        name = self.name.lower()
        if name in PRODUCTION_NAMES:
            return True
        # Issue #18: an env *named* with a production token (prod-eu,
        # live_2) is production even if its mode was left permissive.
        tokens = [t for t in re.split(r"[-_\s]+", name) if t]
        return any(t in PRODUCTION_NAMES for t in tokens)


@dataclass
class Persona:
    """A test account: one user of one role in one environment. Its password lives in the OS keyring."""
    name: str                              # e.g. "qa-admin"
    env: str                               # environment it belongs to
    username: str = ""
    role: str = ""                         # one of the project's roles ("admin", "worker" …)
    login_service: str = ""                # service whose page has the login form (default: web)
    enabled: bool = True
    notes: str = ""                        # e.g. "owns company ACME TEST", "has 2 workers"
    tenant: str = ""                       # company/account the user belongs to: cross-tenant data must never be visible


@dataclass
class Role:
    """A kind of user, and what the UI should let them reach. Agents test each role separately.

    ``can_access`` / ``cannot_access`` entries are paths ("/reports") or visible menu labels ("Reports").
    """
    name: str
    description: str = ""
    can_access: list[str] = field(default_factory=list)
    cannot_access: list[str] = field(default_factory=list)
    landing_path: str = ""                 # where this role arrives after signing in (optional check)


@dataclass
class LoginConfig:
    """How to sign in to the application. Everything is optional: common login forms work without it."""
    login_path: str = ""                   # path on the web app where the form is ("" = the app redirects)
    username_selector: str = ""            # CSS, only if the form is unusual
    password_selector: str = ""
    submit_selector: str = ""
    success_text: str = ""                 # text that is visible once signed in (e.g. "Sign out")
    success_url_contains: str = ""         # part of the URL once signed in (e.g. "/dashboard")
    denied_texts: list[str] = field(default_factory=lambda: [
        "access denied", "not authorized", "not authorised", "forbidden", "permission", "you don't have access"])


@dataclass
class RepoSource:
    url: str
    branch: str = "main"


@dataclass
class ConnectorConfig:
    """One knowledge source: a Jira site, a Confluence space, a repo host, SharePoint, uploads …"""
    id: str
    type: str                               # jira | confluence | github | gitlab | bitbucket | sharepoint | upload
    name: str = ""
    enabled: bool = True
    settings: dict[str, Any] = field(default_factory=dict)   # non-secret settings only
    last_sync: str = ""
    last_status: str = ""


@dataclass
class KnowledgeSources:
    connectors: list[ConnectorConfig] = field(default_factory=list)
    # Legacy fields (projects made before connectors); converted by connectors_of().
    atlassian_url: str = ""
    atlassian_email: str = ""
    jira_jql: list[str] = field(default_factory=list)
    confluence_cql: list[str] = field(default_factory=list)
    repos: list[RepoSource] = field(default_factory=list)
    bitbucket_username: str = ""


@dataclass
class StoriesConfig:
    """The Stories page: whose work to show, and whether to test stories automatically."""
    jql: str = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"
    watch_statuses: list[str] = field(default_factory=lambda: ["Ready for QA", "In QA"])
    auto_test: bool = False                 # create a test run when a story reaches a watched status
    auto_env: str = "qa"
    auto_types: list[str] = field(default_factory=list)
    review_statuses: list[str] = field(default_factory=list)   # e.g. ["Ready for Development"]: Story Reviewer runs
    retest_bugs: bool = False                                    # re-test bugs the team filed when they are fixed
    retest_statuses: list[str] = field(default_factory=lambda: ["Ready for QA", "Resolved"])


@dataclass
class BugConfig:
    """Where approved bug drafts are filed."""
    project_key: str = ""
    issue_type: str = "Bug"
    labels: list[str] = field(default_factory=lambda: ["qa-agent-team"])
    attach_screenshots: bool = True
    staging_key: str = ""                  # private Jira project bugs go to first for verification ("" = none)
    private_terms: list[str] = field(default_factory=list)   # never in Jira-ready reports (e.g. the tester's name)


@dataclass
class DataRequest:
    """One API call of a test-data recipe. ``{{run}}`` and saved variables are filled in when it runs."""
    method: str = "POST"
    path: str = "/"
    service: str = ""                      # "" = the main API
    body: str = ""                         # JSON text, may contain {{run}} / {{name}}
    save: dict[str, str] = field(default_factory=dict)   # variable -> JSON key path in the response


@dataclass
class DataRecipe:
    """Test data a run creates first and removes afterwards (Test data page)."""
    name: str
    description: str = ""
    envs: list[str] = field(default_factory=list)          # [] = every test environment
    auto: bool = False                                      # used by every run in its environments
    setup: list[DataRequest] = field(default_factory=list)
    teardown: list[DataRequest] = field(default_factory=list)


@dataclass
class KnownValue:
    """A record that already exists in the test environments, e.g. a project id the tests may use.

    Kept per environment because ids differ between qa, rc and stg. Not for secrets: passwords and
    tokens belong to test users (OS keyring).
    """
    name: str                              # snake_case, as cases refer to it: {{project_id}}
    description: str = ""                  # what it must be: "a customer with one open order"
    values: dict[str, str] = field(default_factory=dict)   # environment -> value


@dataclass
class AutomationRepo:
    """Where the Automation Engineer commits Playwright TypeScript tests. The token is kept in the OS keyring."""
    provider: str = "github"               # github | gitlab | bitbucket | azure | git (push only, no pull request)
    repo_url: str = ""                     # https clone URL
    api_url: str = ""                      # only for self-hosted GitHub/GitLab (e.g. https://gitlab.example.com)
    username: str = ""                     # Bitbucket/Azure DevOps/plain git user for HTTPS auth
    base_branch: str = "main"
    folder: str = "tests/e2e"              # where tests go inside the repository
    branch_prefix: str = "qa-agent/"
    author_name: str = ""                  # commit author ("" = this machine's git identity)
    author_email: str = ""


@dataclass
class Mailbox:
    """A test mailbox the Email checker reads (read-only). Secrets in the OS keyring."""
    type: str = ""                         # mailpit | mailhog | mailosaur | imap ("" = none)
    url: str = ""                          # Mailpit/MailHog base URL, or the IMAP host
    server_id: str = ""                    # Mailosaur server id
    username: str = ""                     # IMAP user
    port: int = 993


@dataclass
class TestManagement:
    """Publish designed cases and results to a test management tool (only after approval)."""
    __test__ = False
    type: str = ""                         # xray | zephyr ("" = none)
    project_key: str = ""
    client_id: str = ""                    # Xray Cloud API client id (the secret goes to the keyring)


@dataclass
class NotifyConfig:
    """The daily digest. Secrets (webhook URLs, SMTP password) are kept in the OS keyring."""
    daily_at: str = ""                     # HH:MM; "" = no daily digest
    weekdays_only: bool = True
    teams: bool = False                    # Microsoft Teams incoming webhook (URL in keyring)
    slack: bool = False                    # Slack incoming webhook (URL in keyring)
    email_to: list[str] = field(default_factory=list)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_from: str = ""
    auto_send: bool = False                # False: each digest waits for your approval as a card


@dataclass
class Project:
    slug: str
    name: str
    description: str = ""
    data_dir: str = ""                     # absolute; empty = <project folder>/data
    web_service: str = "web"               # key of the main web app in each environment's services
    api_service: str = "api"               # key of the main API
    production_hosts: list[str] = field(default_factory=list)   # host suffixes that are production
    login_paths: list[str] = field(default_factory=list)        # extra regexes for login endpoints
    extra_write_hosts: list[str] = field(default_factory=list)
    login_hosts: list[str] = field(default_factory=list)       # pinned sign-in hosts: exact IdP tenants (e.g. acme.us.auth0.com, Keycloak)
    read_hosts: list[str] = field(default_factory=list)        # extra hosts agents may read from (asset/CDN suffixes)
    key_pages: list[str] = field(default_factory=list)        # paths the page-level agents visit
    service_aliases: dict[str, str] = field(default_factory=dict)   # short name -> service key ("admin": "admin_web")
    # How much the agents trust each knowledge source when ranking and when sources disagree.
    source_weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_SOURCE_WEIGHTS))
    environments: dict[str, Environment] = field(default_factory=dict)
    roles: list[Role] = field(default_factory=list)
    personas: list[Persona] = field(default_factory=list)
    login: LoginConfig = field(default_factory=LoginConfig)
    knowledge: KnowledgeSources = field(default_factory=KnowledgeSources)
    stories: StoriesConfig = field(default_factory=StoriesConfig)
    bugs: BugConfig = field(default_factory=BugConfig)
    test_data: list[DataRecipe] = field(default_factory=list)
    known_data: list[KnownValue] = field(default_factory=list)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    automation: AutomationRepo = field(default_factory=AutomationRepo)
    mailbox: Mailbox = field(default_factory=Mailbox)
    test_management: TestManagement = field(default_factory=TestManagement)
    locales: list[str] = field(default_factory=list)          # e.g. ["fr-FR", "es-ES"] for localization checks

    # ── Derived ───────────────────────────────────────────────────────────────

    @property
    def folder(self) -> Path:
        return home() / "projects" / self.slug

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser() if self.data_dir else self.folder / "data"

    @property
    def test_environments(self) -> list[Environment]:
        return [e for e in self.environments.values() if not e.is_production]

    def personas_for(self, env: str) -> list[Persona]:
        return [p for p in self.personas if p.env == env and p.enabled]

    def role(self, name: str) -> Role | None:
        n = name.strip().lower()
        return next((r for r in self.roles if r.name.lower() == n), None)

    def persona_for(self, env: str, role: str) -> Persona | None:
        r = role.strip().lower()
        return next((p for p in self.personas_for(env) if p.role.lower() == r), None)

    @property
    def role_names(self) -> list[str]:
        """Declared roles, plus any role a persona uses that was not declared."""
        names = [r.name for r in self.roles]
        for p in self.personas:
            if p.role and p.role.lower() not in {n.lower() for n in names}:
                names.append(p.role)
        return names

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("slug")
        return _drop_empty(d)

    @classmethod
    def from_dict(cls, slug: str, d: dict[str, Any]) -> Project:
        envs = {
            name: Environment(name=name, **{k: v for k, v in e.items()
                                            if k not in ("name", "logs") and k in Environment.__dataclass_fields__},
                              logs=_sub(LogSource, e.get("logs")))
            for name, e in (d.get("environments") or {}).items()
        }
        k = d.get("knowledge") or {}
        knowledge = KnowledgeSources(
            **{key: val for key, val in k.items() if key not in ("repos", "connectors")},
            repos=[RepoSource(**r) for r in k.get("repos", [])],
            connectors=[ConnectorConfig(**c) for c in k.get("connectors", [])],
        )
        nested = ("environments", "personas", "knowledge", "stories", "bugs", "roles", "login", "test_data", "notify",
                  "automation", "mailbox", "test_management", "known_data")
        simple = {key: val for key, val in d.items() if key not in nested}
        login = LoginConfig(**{k: v for k, v in (d.get("login") or {}).items() if k in LoginConfig.__dataclass_fields__})
        return cls(slug=slug, environments=envs, knowledge=knowledge,
                   personas=[Persona(**{k: v for k, v in p.items() if k in Persona.__dataclass_fields__})
                             for p in d.get("personas", [])],
                   roles=[Role(**{k: v for k, v in r.items() if k in Role.__dataclass_fields__})
                          for r in d.get("roles", [])],
                   login=login,
                   stories=_sub(StoriesConfig, d.get("stories")), bugs=_sub(BugConfig, d.get("bugs")),
                   automation=_sub(AutomationRepo, d.get("automation")), mailbox=_sub(Mailbox, d.get("mailbox")),
                   test_management=_sub(TestManagement, d.get("test_management")),
                   test_data=[_recipe(r) for r in d.get("test_data", [])],
                   known_data=[known_value(v) for v in d.get("known_data", [])],
                   notify=NotifyConfig(**{k: v for k, v in (d.get("notify") or {}).items()
                                          if k in NotifyConfig.__dataclass_fields__}),
                   **simple)

    def recipe(self, name: str) -> DataRecipe | None:
        return next((r for r in self.test_data if r.name == name), None)

    def recipes_for(self, env: str) -> list[DataRecipe]:
        return [r for r in self.test_data if not r.envs or env in r.envs]

    def known(self, name: str) -> KnownValue | None:
        name = _value_name(name)
        return next((k for k in self.known_data if k.name == name), None)

    def known_for(self, env: str) -> dict[str, tuple[str, str]]:
        """name -> (value, description) of the known test data that has a value in ``env``."""
        return {k.name: (k.values[env], k.description) for k in self.known_data if k.values.get(env, "").strip()}

    def remember(self, env: str, name: str, value: str, description: str = "") -> None:
        """Save one known value for an environment (adds the entry if new)."""
        entry = self.known(name)
        if entry is None:
            entry = KnownValue(name=_value_name(name), description=description)
            self.known_data.append(entry)
        elif description and not entry.description:
            entry.description = description
        entry.values[env] = value

    def connectors_of(self, type_: str | None = None, enabled_only: bool = False) -> list[ConnectorConfig]:
        """The project's connectors; legacy Jira/Confluence/repo fields appear as connectors."""
        conns = list(self.knowledge.connectors) or _legacy_connectors(self.knowledge)
        if type_:
            conns = [c for c in conns if c.type == type_]
        if enabled_only:
            conns = [c for c in conns if c.enabled]
        return conns

    def connector(self, conn_id: str) -> ConnectorConfig | None:
        return next((c for c in self.connectors_of() if c.id == conn_id), None)

    def validate(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", self.slug):
            raise ProjectError("Project id: lower-case letters, digits and dashes only.")
        if not self.name.strip():
            raise ProjectError("Project name is required.")
        for env in self.environments.values():
            if env.mode not in MODES:
                raise ProjectError(f"Environment {env.name}: mode must be one of {MODES}.")
            for key, url in env.services.items():
                if not re.match(r"^https?://", url):
                    raise ProjectError(f"Environment {env.name}: service '{key}' needs an http(s) URL.")
        for p in self.personas:
            if p.env not in self.environments:
                raise ProjectError(f"Persona {p.name}: unknown environment '{p.env}'.")
        names = [p.name for p in self.personas]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ProjectError(f"Persona names must be unique: {', '.join(dupes)}.")
        role_names = [r.name.strip().lower() for r in self.roles]
        if any(not n for n in role_names) or len(role_names) != len(set(role_names)):
            raise ProjectError("Every role needs a unique name.")
        for env in self.environments.values():
            if env.login_url and not re.match(r"^https?://", env.login_url):
                raise ProjectError(f"Environment {env.name}: the login URL must start with http(s)://")
            for label, url in (("version URL", env.version_url), ("OpenAPI URL", env.openapi_url)):
                if url and not re.match(r"^https?://", url):
                    raise ProjectError(f"Environment {env.name}: the {label} must start with http(s)://")
        names = [r.name.strip() for r in self.test_data]
        if any(not n for n in names) or len(names) != len(set(names)):
            raise ProjectError("Every test-data recipe needs a unique name.")
        known = [k.name for k in self.known_data]
        if any(not n for n in known) or len(known) != len(set(known)):
            raise ProjectError("Every known test-data value needs a unique name.")
        for r in self.test_data:
            for req in (*r.setup, *r.teardown):
                if req.method.upper() not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                    raise ProjectError(f"Recipe {r.name}: unknown method {req.method}.")
        if self.automation.provider not in ("github", "gitlab", "bitbucket", "azure", "git"):
            raise ProjectError("Automation repository: provider must be github, gitlab, bitbucket, azure or git.")
        if self.automation.repo_url and not re.match(r"^https://", self.automation.repo_url):
            raise ProjectError("Automation repository: use the https clone URL.")
        if self.mailbox.type not in ("", "mailpit", "mailhog", "mailosaur", "imap"):
            raise ProjectError("Test mailbox: type must be mailpit, mailhog, mailosaur or imap.")
        if self.test_management.type not in ("", "xray", "zephyr"):
            raise ProjectError("Test management: type must be xray or zephyr.")
        for env in self.environments.values():
            if env.logs.type not in ("", "appinsights", "seq", "elastic", "loki"):
                raise ProjectError(f"Environment {env.name}: log source must be appinsights, seq, elastic or loki.")
        lo, hi = SOURCE_WEIGHT_RANGE
        for src, w in self.source_weights.items():
            if not isinstance(w, int | float) or not lo <= float(w) <= hi:
                raise ProjectError(f"Trust for {src} must be between {lo} and {hi}.")
        if self.notify.daily_at and not re.fullmatch(r"\d{1,2}:\d{2}", self.notify.daily_at):
            raise ProjectError("Digest time must look like 08:30.")


def _sub(cls: Any, d: dict[str, Any] | None) -> Any:
    """A nested settings object from its dict, ignoring keys this version does not know."""
    return cls(**{k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__})


def _value_name(name: str) -> str:
    """Known test data names as cases use them: snake_case ("Project ID" -> project_id)."""
    return re.sub(r"[^a-z0-9]+", "_", str(name or "").strip().lower()).strip("_")


def known_value(d: dict[str, Any]) -> KnownValue:
    name = _value_name(d.get("name", ""))
    return KnownValue(name=name, description=str(d.get("description", "")),
                      values={str(k): str(v) for k, v in (d.get("values") or {}).items() if str(v).strip()})


def _recipe(d: dict[str, Any]) -> DataRecipe:
    def reqs(items: list[dict[str, Any]]) -> list[DataRequest]:
        return [DataRequest(**{k: v for k, v in r.items() if k in DataRequest.__dataclass_fields__}) for r in items or []]
    return DataRecipe(**{k: v for k, v in d.items() if k in ("name", "description", "envs", "auto")},
                      setup=reqs(d.get("setup", [])), teardown=reqs(d.get("teardown", [])))


def _legacy_connectors(k: KnowledgeSources) -> list[ConnectorConfig]:
    out: list[ConnectorConfig] = []
    if k.jira_jql or k.atlassian_url:
        out.append(ConnectorConfig("jira", "jira", "Jira", settings={
            "site_url": k.atlassian_url, "email": k.atlassian_email, "queries": list(k.jira_jql)}))
    if k.confluence_cql:
        out.append(ConnectorConfig("confluence", "confluence", "Confluence", settings={
            "site_url": k.atlassian_url, "email": k.atlassian_email, "queries": list(k.confluence_cql)}))
    if k.repos:
        out.append(ConnectorConfig("bitbucket", "bitbucket", "Bitbucket", settings={
            "username": k.bitbucket_username, "repos": [f"{r.url} {r.branch}" for r in k.repos]}))
    return out


def _drop_empty(value: Any) -> Any:
    """TOML has no null; drop empty strings/lists/dicts and None so the file stays readable."""
    if isinstance(value, dict):
        return {k: _drop_empty(v) for k, v in value.items() if v is not None and v not in ("", [], {})}
    if isinstance(value, list):
        return [_drop_empty(v) for v in value]
    return value


# ── Storage ───────────────────────────────────────────────────────────────────

def home() -> Path:
    path = Path(os.environ.get("OAPW_HOME", "~/.oapw")).expanduser()
    (path / "projects").mkdir(parents=True, exist_ok=True)
    return path


def _file(slug: str) -> Path:
    return home() / "projects" / slug / "project.toml"


def get(slug: str) -> Project:
    path = _file(slug)
    if not path.exists():
        raise ProjectError(f"No project '{slug}'.")
    with path.open("rb") as f:
        return Project.from_dict(slug, tomllib.load(f))


def list_projects() -> list[Project]:
    out = []
    for path in sorted((home() / "projects").glob("*/project.toml")):
        try:
            out.append(get(path.parent.name))
        except Exception:
            continue
    return out


def save(project: Project) -> Project:
    project.validate()
    path = _file(project.slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(tomli_w.dumps(project.to_dict()).encode())
    tmp.replace(path)
    project.data_path.mkdir(parents=True, exist_ok=True)
    return project


def create(slug: str, name: str, description: str = "") -> Project:
    if _file(slug).exists():
        raise ProjectError(f"Project '{slug}' already exists.")
    return save(Project(slug=slug, name=name, description=description))


# ── Active project ────────────────────────────────────────────────────────────

def active_slug() -> str:
    path = home() / "active"
    return path.read_text().strip() if path.exists() else ""


def set_active(slug: str) -> None:
    get(slug)  # must exist
    (home() / "active").write_text(slug)


def current() -> Project | None:
    """The project activated in this process (``OAPW_PROJECT_FILE``), or None."""
    path = os.environ.get("OAPW_PROJECT_FILE", "")
    if not path or not Path(path).exists():
        return None
    with open(path, "rb") as f:
        return Project.from_dict(Path(path).parent.name, tomllib.load(f))


def activate(slug: str) -> Project:
    """Point this process at the project's data folder, environments and Atlassian settings."""
    project = get(slug)
    project.data_path.mkdir(parents=True, exist_ok=True)
    os.environ["OAPW_PROJECT_FILE"] = str(_file(slug))
    os.environ["OAPW_DATA_DIR"] = str(project.data_path)
    os.environ["OAPW_PROJECT_NAME"] = slug
    if project.knowledge.atlassian_url:
        os.environ["OAPW_ATLASSIAN_URL"] = project.knowledge.atlassian_url
    if project.knowledge.atlassian_email:
        os.environ["OAPW_ATLASSIAN_EMAIL"] = project.knowledge.atlassian_email
    _reset_singletons()
    return project


def _reset_singletons() -> None:
    from oapw.cache.manager import reset_cache
    from oapw.core.config import reset_config
    from oapw.knowledge.rag import reset_rag_retriever
    from oapw.team import llm

    reset_config()
    reset_cache()
    reset_rag_retriever()
    llm.reset()
    try:
        from oapw.knowledge.vector_store import reset_knowledge_store
        reset_knowledge_store()
    except Exception:
        pass


# ── Persona secrets (secret backend, never in project.toml) ────────────────────
# Storage goes through oapw.project.secrets: OS keyring by default, or the
# env/file backends on hosts without a desktop keyring (see secrets.py).

def _secret_key(slug: str, persona: Persona) -> str:
    return f"{slug}:{persona.env}:{persona.name}"


def set_persona_secret(slug: str, persona: Persona, password: str) -> None:
    from oapw.project import secrets
    secrets.set_secret(_KEYRING_SERVICE, _secret_key(slug, persona), password)


def persona_secret(slug: str, persona: Persona) -> str:
    from oapw.project import secrets
    return secrets.get_secret(_KEYRING_SERVICE, _secret_key(slug, persona))


def has_persona_secret(slug: str, persona: Persona) -> bool:
    return bool(persona_secret(slug, persona))


def delete_persona_secret(slug: str, persona: Persona) -> None:
    from oapw.project import secrets
    secrets.delete_secret(_KEYRING_SERVICE, _secret_key(slug, persona))


# ── Connector secrets (tokens, client secrets) ─────────────────────────────────

_CONNECTOR_SERVICE = "oapw:connector"


def _connector_key(slug: str, conn_id: str, key: str) -> str:
    return f"{slug}:{conn_id}:{key}"


def set_connector_secret(slug: str, conn_id: str, key: str, value: str) -> None:
    from oapw.project import secrets
    secrets.set_secret(_CONNECTOR_SERVICE, _connector_key(slug, conn_id, key), value)


def connector_secret(slug: str, conn: ConnectorConfig, key: str) -> str:
    """A connector's secret. Legacy connectors fall back to the old secret entries."""
    from oapw.project import secrets
    value = secrets.get_secret(_CONNECTOR_SERVICE, _connector_key(slug, conn.id, key))
    if value:
        return value
    if conn.type in ("jira", "confluence") and key == "token" and conn.settings.get("email"):
        return secrets.get_secret("oapw:atlassian", conn.settings["email"])
    if conn.type == "bitbucket" and key == "token" and conn.settings.get("username"):
        return secrets.get_secret("oapw:bitbucket", conn.settings["username"])
    return ""


NOTIFY_SECRETS = ("teams_webhook", "slack_webhook", "smtp_password")
SECRET_SCOPES = ("automation", "mailbox", "tms")         # plus "logs-<env>" for an environment's log source


def scoped_secret(slug: str, scope: str, key: str = "token") -> str:
    """A secret of an integration (automation repo, mailbox, test management, logs)."""
    from oapw.project import secrets
    return secrets.get_secret(_CONNECTOR_SERVICE, _connector_key(slug, scope, key))


def set_scoped_secret(slug: str, scope: str, value: str, key: str = "token") -> None:
    if scope not in SECRET_SCOPES and not re.fullmatch(r"logs-[a-z0-9_-]+", scope):
        raise ProjectError(f"unknown secret scope {scope}")
    set_connector_secret(slug, scope, key, value)


def notify_secret(slug: str, key: str) -> str:
    """A digest secret (Teams/Slack webhook URL, SMTP password)."""
    from oapw.project import secrets
    return secrets.get_secret(_CONNECTOR_SERVICE, _connector_key(slug, "notify", key))


def set_notify_secret(slug: str, key: str, value: str) -> None:
    if key not in NOTIFY_SECRETS:
        raise ProjectError(f"unknown secret {key}")
    set_connector_secret(slug, "notify", key, value)


# ── Bootstrap from an existing .env (OAPW_URL_{ENV}_{SERVICE}, BITBUCKET_REPO_N) ──

def import_from_dotenv(slug: str, name: str, env_file: Path, data_dir: str = "",
                       production_hosts: list[str] | None = None,
                       jira_jql: list[str] | None = None) -> Project:
    """Build a project from the variables an existing .env (OAPW_URL_*) already defines."""
    values: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip('"').strip("'")

    envs: dict[str, Environment] = {}
    for key, url in values.items():
        m = re.fullmatch(r"OAPW_URL_([A-Z0-9]+)_([A-Z0-9_]+)", key)
        if not m or not url:
            continue
        env_name = m.group(1).lower()
        env = envs.setdefault(env_name, Environment(name=env_name))
        env.services[m.group(2).lower()] = url
    for env in envs.values():
        if env.name in PRODUCTION_NAMES:
            env.mode = "denied"
        elif env.name == "rc":
            env.mode = "allowlist"
        elif env.name in ("stg", "staging"):
            env.mode = "read_mostly"

    repos = []
    i = 1
    while values.get(f"BITBUCKET_REPO_{i}"):
        repos.append(RepoSource(values[f"BITBUCKET_REPO_{i}"], values.get("BITBUCKET_BRANCH", "main")))
        i += 1

    keys = list(dict.fromkeys(k for e in envs.values() for k in e.services))     # in .env order
    web = "web" if "web" in keys else next((k for k in keys if k.endswith("web")), "web")
    api = "api" if "api" in keys else next((k for k in keys if k.endswith("api")), "api")
    project = Project(
        slug=slug, name=name, data_dir=data_dir, web_service=web, api_service=api,
        production_hosts=production_hosts or [], environments=envs,
        knowledge=KnowledgeSources(
            atlassian_url=values.get("OAPW_ATLASSIAN_URL", ""),
            atlassian_email=values.get("OAPW_ATLASSIAN_EMAIL", ""),
            jira_jql=jira_jql or [], repos=repos,
            bitbucket_username=values.get("BITBUCKET_USERNAME", ""),
        ),
    )
    return save(project)
