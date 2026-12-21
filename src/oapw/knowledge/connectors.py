"""Knowledge connectors — where a project's knowledge comes from.

Each connector type declares its form fields (the web app builds its form from them), a connection
test, and a sync into the project's knowledge base. Secrets (tokens, client secrets) are stored in
the OS keyring per project and connector, never in project.toml, and are scrubbed from every message.

    jira        tickets by JQL                         source "jira"
    confluence  pages by CQL                           source "confluence"
    github      repositories (code)                    source "code"
    gitlab      repositories (code)                    source "code"
    bitbucket   repositories (code)                    source "code"
    sharepoint  documents in a site folder (Graph API) source "sharepoint"
    upload      documents uploaded in the web app       source "document"
    webpage     public pages (help centre, docs site)  source "webpage"
"""

from __future__ import annotations

import asyncio
import os
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from oapw.project import ConnectorConfig, Project, connector_secret

Log = Callable[[str], None]


class ConnectorError(RuntimeError):
    pass


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str = "text"            # text | password | list | bool
    placeholder: str = ""
    help: str = ""
    required: bool = False
    secret: bool = False
    default: Any = ""


@dataclass(frozen=True)
class ConnectorType:
    type: str
    label: str
    description: str
    source: str
    fields: tuple[Field, ...] = field(default_factory=tuple)

    def view(self) -> dict[str, Any]:
        return {**asdict(self), "fields": [asdict(f) for f in self.fields]}


_ATLASSIAN = (
    Field("site_url", "Site URL", placeholder="https://company.atlassian.net", required=True),
    Field("email", "Account email", placeholder="you@company.com", required=True),
    Field("token", "API token", "password", help="id.atlassian.com → Security → API tokens", secret=True, required=True),
)
_REPOS_HELP = "One per line: a clone URL or owner/repo, then optionally a branch (e.g. 'acme/web develop')."

TYPES: dict[str, ConnectorType] = {t.type: t for t in (
    ConnectorType("jira", "Jira", "Tickets, stories, acceptance criteria and bugs, by JQL.", "jira", _ATLASSIAN + (
        Field("queries", "JQL queries", "list", "project = ABC", "Each query is imported in full.", required=True),)),
    ConnectorType("confluence", "Confluence", "Specs, how-tos and decisions, by CQL.", "confluence", _ATLASSIAN + (
        Field("queries", "CQL queries", "list", "space = ABC AND type = page", required=True),)),
    ConnectorType("github", "GitHub", "Source code: routes, validation, messages, components.", "code", (
        Field("base_url", "GitHub URL", placeholder="https://github.com", default="https://github.com"),
        Field("token", "Personal access token", "password", help="Fine-grained token with Contents: read", secret=True),
        Field("repos", "Repositories", "list", "acme/web-app main", _REPOS_HELP, required=True))),
    ConnectorType("gitlab", "GitLab", "Source code from GitLab (cloud or self-hosted).", "code", (
        Field("base_url", "GitLab URL", placeholder="https://gitlab.com", default="https://gitlab.com"),
        Field("token", "Access token", "password", help="Token with read_repository", secret=True),
        Field("repos", "Repositories", "list", "group/project main", _REPOS_HELP, required=True))),
    ConnectorType("bitbucket", "Bitbucket", "Source code from Bitbucket Cloud or Data Center.", "code", (
        Field("username", "Username", placeholder="your Bitbucket username"),
        Field("token", "API token", "password", help="Bitbucket → Personal settings → API tokens (Repositories: read)", secret=True),
        Field("repos", "Repositories", "list", "https://bitbucket.org/workspace/repo.git develop", _REPOS_HELP, required=True))),
    ConnectorType("sharepoint", "SharePoint", "Documents in a SharePoint site folder (Microsoft Graph).", "sharepoint", (
        Field("site_url", "Site URL", placeholder="https://contoso.sharepoint.com/sites/QA", required=True),
        Field("folder", "Folder", placeholder="Shared Documents/Specs", help="Path inside the site's document library; empty = whole library"),
        Field("tenant_id", "Tenant ID", required=True),
        Field("client_id", "App (client) ID", help="Entra app with Sites.Read.All (application permission)", required=True),
        Field("client_secret", "Client secret", "password", secret=True, required=True),
        Field("max_files", "Max files", placeholder="300", default="300"))),
    ConnectorType("upload", "Uploaded documents", "PDF, Word, PowerPoint, Excel, Markdown, HTML, CSV, feature files you upload here.", "document", ()),
    ConnectorType("webpage", "Web pages", "Public pages such as a help centre or product docs.", "webpage", (
        Field("urls", "Page URLs", "list", "https://help.example.com/getting-started", required=True),)),
)}


def describe() -> list[dict[str, Any]]:
    return [t.view() for t in TYPES.values()]


# ── Helpers ───────────────────────────────────────────────────────────────────

def redact(text: str) -> str:
    """Remove credentials from URLs and obvious token values."""
    text = re.sub(r"(https?://)[^/\s:@]+:[^@\s/]+@", r"\1***@", text)
    return re.sub(r"(?i)(token|secret|password)=([^&\s]+)", r"\1=***", text)


def _secrets(project: Project, conn: ConnectorConfig) -> dict[str, str]:
    t = TYPES[conn.type]
    return {f.key: connector_secret(project.slug, conn, f.key) for f in t.fields if f.secret}


def _setting(conn: ConnectorConfig, key: str) -> Any:
    t = TYPES[conn.type]
    default = next((f.default for f in t.fields if f.key == key), "")
    value = conn.settings.get(key, default)
    return value if value not in (None, "") else default


def _list(conn: ConnectorConfig, key: str) -> list[str]:
    value = conn.settings.get(key) or []
    if isinstance(value, str):
        value = value.splitlines()
    return [v.strip() for v in value if str(v).strip()]


def missing(project: Project, conn: ConnectorConfig) -> list[str]:
    t = TYPES.get(conn.type)
    if t is None:
        return [f"unknown connector type '{conn.type}'"]
    secrets = _secrets(project, conn)
    out = []
    for f in t.fields:
        if not f.required:
            continue
        value = secrets.get(f.key) if f.secret else (_list(conn, f.key) if f.kind == "list" else _setting(conn, f.key))
        if not value:
            out.append(f.label)
    return out


def atlassian_client(project: Project, conn: ConnectorConfig):
    from oapw.enterprise.atlassian_client import AtlassianClient
    return AtlassianClient(base_url=_setting(conn, "site_url"), email=_setting(conn, "email"),
                           api_token=_secrets(project, conn).get("token", ""))


def jira_client(project: Project):
    """An Atlassian client for the project's first enabled Jira connector (None if there is none)."""
    conns = project.connectors_of("jira", enabled_only=True)
    return atlassian_client(project, conns[0]) if conns else None


def parse_repo(line: str, provider: str, base_url: str) -> tuple[str, str]:
    """'owner/repo [branch]' or 'URL [branch]' → (clone URL, branch)."""
    parts = line.split()
    target, branch = parts[0], (parts[1] if len(parts) > 1 else "main")
    if target.startswith(("http://", "https://", "git@", "ssh://")):
        return target, branch
    host = {"github": "https://github.com", "gitlab": "https://gitlab.com", "bitbucket": "https://bitbucket.org"}[provider]
    base = (base_url or host).rstrip("/")
    return f"{base}/{target.removesuffix('.git')}.git", branch


def auth_url(provider: str, url: str, token: str, username: str = "") -> str:
    if not token or not url.startswith("https://"):
        return url
    # Issue #18: never embed a credential into a URL whose destination the
    # policy guard would refuse (production, metadata, private/loopback) —
    # a mistyped or bundle-imported repo URL must not receive the token.
    from oapw.team.policy import check_destination
    if not check_destination(url).allowed:
        return url
    if provider == "bitbucket":
        from oapw.enterprise.connectors.bitbucket import build_auth_url
        return build_auth_url(url, username, token)
    user = "x-access-token" if provider == "github" else "oauth2"
    p = urllib.parse.urlparse(url)
    port = f":{p.port}" if p.port else ""
    return urllib.parse.urlunparse(p._replace(netloc=f"{user}:{urllib.parse.quote(token, safe='')}@{p.hostname}{port}"))


def _repos(project: Project, conn: ConnectorConfig) -> list[tuple[str, str, str]]:
    """(clean URL, branch, authenticated URL) for each configured repository."""
    token = _secrets(project, conn).get("token", "")
    base = _setting(conn, "base_url")
    out = []
    for line in _list(conn, "repos"):
        url, branch = parse_repo(line, conn.type, base)
        out.append((url, branch, auth_url(conn.type, url, token, _setting(conn, "username"))))
    return out


async def _git_ls_remote(url: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", "ls-remote", "--heads", url, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=30)
    except TimeoutError as exc:
        proc.kill()
        raise ConnectorError("timed out after 30 s") from exc
    if proc.returncode != 0:
        raise ConnectorError(redact(err.decode(errors="replace").strip())[:300])
    return out.decode(errors="replace")


# ── SharePoint (Microsoft Graph) ──────────────────────────────────────────────

async def _graph_token(conn: ConnectorConfig, secret: str) -> str:
    import httpx
    tenant = _setting(conn, "tenant_id")
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", data={
            "client_id": _setting(conn, "client_id"), "client_secret": secret,
            "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"})
    if r.status_code != 200:
        raise ConnectorError(f"sign-in failed ({r.status_code}): {redact(r.text)[:200]}")
    return r.json()["access_token"]


async def _graph_site(client, conn: ConnectorConfig) -> dict:
    p = urllib.parse.urlparse(_setting(conn, "site_url"))
    r = await client.get(f"https://graph.microsoft.com/v1.0/sites/{p.hostname}:{p.path or '/'}")
    if r.status_code != 200:
        raise ConnectorError(f"site not found ({r.status_code}): {r.text[:200]}")
    return r.json()


async def _sharepoint_files(client, site_id: str, folder: str, limit: int) -> list[dict]:
    from oapw.knowledge.documents import SUPPORTED
    root = f"https://graph.microsoft.com/v1.0/sites/{site_id}/drive/root"
    start = f"{root}:/{urllib.parse.quote(folder.strip('/'))}:/children" if folder.strip("/") else f"{root}/children"
    queue: list[str] = [start]
    files: list[dict] = []
    while queue and len(files) < limit:
        url = queue.pop(0)
        while url and len(files) < limit:
            r = await client.get(url)
            if r.status_code != 200:
                raise ConnectorError(f"listing failed ({r.status_code}): {r.text[:200]}")
            data = r.json()
            for item in data.get("value", []):
                if "folder" in item:
                    queue.append(f"https://graph.microsoft.com/v1.0/sites/{site_id}/drive/items/{item['id']}/children")
                elif any(item.get("name", "").lower().endswith(ext) for ext in SUPPORTED):
                    files.append(item)
            url = data.get("@odata.nextLink")
    return files[:limit]


# ── Test and sync ─────────────────────────────────────────────────────────────

def _assert_network_confirmed(project: Project) -> None:
    from oapw.project.bundle import BundleError, assert_category_confirmed
    try:
        assert_category_confirmed(project.slug, "network")
    except BundleError as exc:
        raise ConnectorError(str(exc)) from exc


async def test(project: Project, conn: ConnectorConfig) -> str:
    """A one-line success message, or ConnectorError with the reason."""
    _assert_network_confirmed(project)
    gaps = missing(project, conn)
    if gaps:
        raise ConnectorError("missing: " + ", ".join(gaps))
    secrets = _secrets(project, conn)

    if conn.type in ("jira", "confluence"):
        client = atlassian_client(project, conn)
        try:
            http = client._get_http()
            r = await http.get("/rest/api/3/myself")
            if r.status_code != 200:
                raise ConnectorError(f"Atlassian answered {r.status_code}: check the site, email and token")
            who = r.json().get("displayName", "?")
            if conn.type == "confluence":
                r2 = await http.get("/wiki/rest/api/space", params={"limit": 1})
                if r2.status_code != 200:
                    raise ConnectorError(f"signed in as {who}, but Confluence answered {r2.status_code}")
            return f"Connected as {who}"
        finally:
            await client.close()

    if conn.type in ("github", "gitlab", "bitbucket"):
        repos = _repos(project, conn)
        for url, branch, authed in repos:
            heads = await _git_ls_remote(authed)
            if f"refs/heads/{branch}" not in heads:
                raise ConnectorError(f"{url}: branch '{branch}' not found")
        return f"{len(repos)} repositor{'y' if len(repos) == 1 else 'ies'} reachable"

    if conn.type == "sharepoint":
        import httpx
        token = await _graph_token(conn, secrets.get("client_secret", ""))
        async with httpx.AsyncClient(timeout=30, headers={"Authorization": f"Bearer {token}"}) as c:
            site = await _graph_site(c, conn)
        return f"Connected to site '{site.get('displayName', site.get('name', '?'))}'"

    if conn.type == "upload":
        folder = uploads_dir()
        return f"{sum(1 for _ in folder.iterdir())} uploaded file(s)"

    if conn.type == "webpage":
        import httpx

        from oapw.team.policy import PolicyViolation, fetch
        async with httpx.AsyncClient(timeout=20) as c:
            for url in _list(conn, "urls"):
                try:
                    r = await fetch(c, "GET", url)
                except PolicyViolation as exc:
                    raise ConnectorError(f"{url}: {exc}") from exc
                if r.status_code >= 400:
                    raise ConnectorError(f"{url} answered {r.status_code}")
        return f"{len(_list(conn, 'urls'))} page(s) reachable"

    raise ConnectorError(f"unknown connector type '{conn.type}'")


def uploads_dir() -> Path:
    from oapw.core.config import get_config
    path = get_config().data_dir / "uploads"
    path.mkdir(parents=True, exist_ok=True)
    return path


def jira_since(conn: ConnectorConfig, full: bool = False) -> str:
    """The day to re-sync Jira from: one day before the last complete sync ("" = everything).

    ``last_sync`` is the last *complete* sync: ``service.sync_connectors``
    advances it only when a sync finishes without errors, so an incomplete
    run leaves the baseline untouched and the next run re-fetches the same
    small ``updated >=`` window instead of falling back to a full re-ingest
    of every ticket (which, on a large project, is the fetch most likely to
    disconnect partway and repeat the failure). Any ticket changed since
    the baseline carries a newer ``updated`` stamp, so the window covers
    everything a partial full fetch may have missed.
    """
    import datetime as dt
    if full or not conn.last_sync:
        return ""
    try:
        return (dt.datetime.fromisoformat(conn.last_sync) - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def incremental_jql(jql: str, since: str) -> str:
    """Limit a query to tickets updated since a day, keeping its ORDER BY at the end."""
    if not since:
        return jql
    m = re.search(r"\s+ORDER\s+BY\s+.*$", jql, re.I | re.S)
    base, order = (jql[:m.start()], m.group(0)) if m else (jql, "")
    return f'({base.strip()}) AND updated >= "{since}"{order}'


async def sync(project: Project, conn: ConnectorConfig, log: Log, full: bool = False) -> dict[str, Any]:
    """Import this connector's content into the active project's knowledge base."""
    _assert_network_confirmed(project)
    gaps = missing(project, conn)
    if gaps:
        raise ConnectorError("missing: " + ", ".join(gaps))
    secrets = _secrets(project, conn)
    summary: dict[str, Any] = {"added": 0, "errors": 0}

    if conn.type == "jira":
        from oapw.enterprise.jira_ingest import JiraIngestor
        from oapw.knowledge import tickets
        from oapw.knowledge.vector_store import get_knowledge_store
        client = atlassian_client(project, conn)
        since = jira_since(conn, full)
        log(f"Jira: only tickets updated since {since}" if since else "Jira: every ticket (full sync)")
        complete = True
        for base_jql in _list(conn, "queries"):
            jql = incremental_jql(base_jql, since)
            log(f"Jira: {jql}")
            last = [0]

            def progress(added: int, total: int, _last=last) -> None:
                if total - _last[0] >= 100:
                    log(f"  … {added}/{total} tickets")
                    _last[0] = total

            r = await JiraIngestor(client=client).ingest_query(
                jql, max_results=0, progress_cb=progress, connector_id=conn.id)
            log(f"  ✓ {r.added}/{r.total} tickets" + (f" ({r.errors} errors)" if r.errors else ""))
            summary["added"] += r.added
            summary["errors"] += r.errors
            complete = complete and r.complete
        summary["complete"] = bool(complete and not summary["errors"])
        if complete:
            # Deletions propagate: list every live key for the base queries (the
            # incremental fetch above cannot see tickets deleted at the source).
            try:
                live: set[str] = set()
                for base_jql in _list(conn, "queries"):
                    live |= await client.list_jira_keys(base_jql)
                sole = len(project.connectors_of("jira", enabled_only=True)) == 1
                removed = tickets.reconcile(get_knowledge_store(), "jira", live,
                                            connector_id=conn.id, include_unstamped=sole)
                if removed:
                    log(f"  ✓ removed {removed} entries for tickets deleted in Jira")
                summary["deleted"] = summary.get("deleted", 0) + removed
            except Exception as exc:
                log(f"  ⚠ deletion check skipped: {type(exc).__name__}: {exc}")

    elif conn.type == "confluence":
        from oapw.enterprise.confluence_ingest import ConfluenceIngestor
        from oapw.knowledge import tickets
        from oapw.knowledge.vector_store import get_knowledge_store
        complete = True
        live_pages: set[str] = set()
        for cql in _list(conn, "queries"):
            log(f"Confluence: {cql}")
            cr = await ConfluenceIngestor(client=atlassian_client(project, conn)).ingest_query(
                cql, max_results=0, connector_id=conn.id)
            log(f"  ✓ {cr.added}/{cr.total} pages" + (f" ({cr.errors} errors)" if cr.errors else ""))
            summary["added"] += cr.added
            summary["errors"] += cr.errors
            complete = complete and cr.complete
            live_pages |= cr.keys
        summary["complete"] = bool(complete and not summary["errors"])
        if complete:
            sole = len(project.connectors_of("confluence", enabled_only=True)) == 1
            removed = tickets.reconcile(get_knowledge_store(), "confluence", live_pages,
                                        connector_id=conn.id, include_unstamped=sole)
            if removed:
                log(f"  ✓ removed {removed} entries for pages deleted in Confluence")
            summary["deleted"] = summary.get("deleted", 0) + removed

    elif conn.type in ("github", "gitlab", "bitbucket"):
        from oapw.enterprise.code_ingest import CodeIngestor
        ingestor = CodeIngestor()
        repos = _repos(project, conn)
        for url, branch, authed in repos:
            ingestor.add_repo(url, branch=branch, token_url=authed if authed != url else "",
                              username=_setting(conn, "username") if conn.type == "bitbucket" else "")
        log(f"{TYPES[conn.type].label}: syncing {len(repos)} repositories (incremental after the first run)…")
        for rs in await ingestor.sync_all():
            mark = "✓" if not rs.errors else ("✗" if not rs.files_indexed else "⚠")
            log(f"  {mark} {rs.repo_name}: {rs.files_indexed} files, {rs.chunks_added} chunks"
                + (f", {rs.chunks_deleted} chunks removed" if rs.chunks_deleted else "")
                + (" (full sync)" if rs.full_sync else "")
                + (f" ({rs.errors} errors)" if rs.errors else "") + (f" — {rs.error}" if rs.error else ""))
            summary["added"] += rs.chunks_added
            summary["errors"] += rs.errors
            summary["deleted"] = summary.get("deleted", 0) + rs.chunks_deleted

    elif conn.type == "sharepoint":
        import httpx

        from oapw.knowledge.documents import DocumentError, ingest_document, reconcile_documents
        token = await _graph_token(conn, secrets["client_secret"])
        limit = int(_setting(conn, "max_files") or 300)
        from oapw.team.policy import PolicyViolation, fetch
        async with httpx.AsyncClient(timeout=60, headers={"Authorization": f"Bearer {token}"}) as c:
            site = await _graph_site(c, conn)
            files = await _sharepoint_files(c, site["id"], _setting(conn, "folder"), limit)
            log(f"SharePoint: {len(files)} supported file(s) in '{_setting(conn, 'folder') or 'the library'}'")
            listed: set[str] = set()
            for item in files:
                path = (item.get("parentReference", {}).get("path", "").split("root:")[-1] + "/" + item["name"]).lstrip("/")
                listed.add(path)
                try:
                    dl = await fetch(c, "GET", f"https://graph.microsoft.com/v1.0/sites/{site['id']}/drive/items/{item['id']}/content")
                except PolicyViolation as exc:
                    log(f"  ✗ {path}: download refused ({exc})")
                    summary["errors"] += 1
                    continue
                if dl.status_code != 200:
                    log(f"  ✗ {path}: download failed ({dl.status_code})")
                    summary["errors"] += 1
                    continue
                try:
                    n = await ingest_document("sharepoint", path, dl.content, {
                        "title": item["name"], "url": item.get("webUrl", ""),
                        "modified": item.get("lastModifiedDateTime", ""), "connector": conn.id})
                    log(f"  ✓ {path}: {n} chunks")
                    summary["added"] += n
                except DocumentError as exc:
                    log(f"  ✗ {exc}")
                    summary["errors"] += 1
            if not summary["errors"] and len(files) < limit:
                removed = reconcile_documents("sharepoint", listed, connector_id=conn.id)
                if removed:
                    log(f"  ✓ removed {removed} chunks for files deleted in SharePoint")
                summary["deleted"] = summary.get("deleted", 0) + removed

    elif conn.type == "upload":
        from oapw.knowledge.documents import DocumentError, ingest_document, reconcile_documents
        uploaded = sorted(p for p in uploads_dir().iterdir() if p.is_file())
        log(f"Uploads: re-indexing {len(uploaded)} file(s)")
        for path in uploaded:
            try:
                n = await ingest_document("document", path.name, path.read_bytes(), {"title": path.name, "connector": conn.id})
                log(f"  ✓ {path.name}: {n} chunks")
                summary["added"] += n
            except DocumentError as exc:
                log(f"  ✗ {exc}")
                summary["errors"] += 1
        if not summary["errors"]:
            removed = reconcile_documents("document", {p.name for p in uploaded}, connector_id=conn.id)
            if removed:
                log(f"  ✓ removed {removed} chunks for uploads no longer present")
            summary["deleted"] = summary.get("deleted", 0) + removed

    elif conn.type == "webpage":
        import httpx

        from oapw.knowledge.documents import (
            SUPPORTED,
            DocumentError,
            file_ext,
            ingest_document,
            reconcile_documents,
        )
        urls = _list(conn, "urls")
        from oapw.team.policy import PolicyViolation, fetch
        async with httpx.AsyncClient(timeout=30) as c:
            for url in urls:
                try:
                    page = await fetch(c, "GET", url)
                except PolicyViolation as exc:
                    log(f"  ✗ {url}: redirect refused ({exc})")
                    summary["errors"] += 1
                    continue
                except httpx.HTTPError as exc:
                    log(f"  ✗ {url}: {type(exc).__name__}")
                    summary["errors"] += 1
                    continue
                if page.status_code >= 400:
                    log(f"  ✗ {url}: {page.status_code}")
                    summary["errors"] += 1
                    continue
                ext = file_ext(urllib.parse.urlparse(url).path)
                ext = ext if ext in SUPPORTED else ".html"
                title_match = re.search(r"(?is)<title>(.*?)</title>", page.text) if ext == ".html" else None
                try:
                    n = await ingest_document("webpage", url, page.content, {
                        "title": (title_match.group(1).strip() if title_match else url)[:200],
                        "url": url, "connector": conn.id}, ext=ext)
                except DocumentError as exc:
                    log(f"  ✗ {exc}")
                    summary["errors"] += 1
                    continue
                log(f"  ✓ {url}: {n} chunks")
                summary["added"] += n
        if not summary["errors"]:
            # A URL dropped from the configuration loses its chunks; a URL that
            # merely failed to fetch (errors above) keeps its old copy.
            removed = reconcile_documents("webpage", set(urls), connector_id=conn.id)
            if removed:
                log(f"  ✓ removed {removed} chunks for pages no longer configured")
            summary["deleted"] = summary.get("deleted", 0) + removed
    else:
        raise ConnectorError(f"unknown connector type '{conn.type}'")

    summary["complete"] = bool(summary.get("complete", True) and not summary["errors"])
    log("Done.")
    return summary
