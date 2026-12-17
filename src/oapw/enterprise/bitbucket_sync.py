"""Bitbucket Cloud code sync for the knowledge base.

Mirrors selected Bitbucket Cloud repositories into ``$OAPW_HOME/repos/<workspace>/<repo>``
using the REST API (no git clone, so it works on hosts without git credentials
or SSH keys — e.g. Muse's workspace), then hands each mirror to the existing
:mod:`oapw.enterprise.code_ingest` pipeline for parsing and indexing.

Incremental: the last-synced commit hash per repository is kept in
``$OAPW_HOME/muse/bitbucket-state.json``; a repository whose branch head has
not moved is skipped without fetching any files.

Authentication (resolved through the secret backend, never stored in config):
connector secret ``bitbucket_token`` (falling back to the legacy ``token``
key) and optional ``bitbucket_email``. With an email, requests use HTTP Basic
(email + API token / app password); without one, ``Authorization: Bearer``.

Connector settings (``project.toml`` → a ``bitbucket`` connector):
``workspace`` (required), ``repos`` (list of repo slugs; empty = all repos in
the workspace), ``branch`` (default ``main``). Legacy projects whose repos
were stored as clone URLs are understood too.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from oapw.enterprise.code_ingest import _INDEXABLE_EXTENSIONS, _SKIP_DIRS, CodeIngestor, RepoConfig
from oapw.project.profile import ConnectorConfig, Project, connector_secret, home

logger = logging.getLogger(__name__)

API_BASE = "https://api.bitbucket.org/2.0"
_MAX_MIRROR_BYTES = 2_000_000       # skip files larger than 2 MB when mirroring
_MAX_TREE_ENTRIES = 20_000          # safety bound on one repository walk


class BitbucketSyncError(RuntimeError):
    pass


@dataclass
class BitbucketConfig:
    workspace: str
    repos: list[tuple[str, str]] = field(default_factory=list)  # (repo slug, branch); [] = every repo
    branch: str = "main"                                        # fallback branch


@dataclass
class RepoSyncResult:
    repo: str
    sha: str = ""
    skipped_unchanged: bool = False
    files_written: int = 0
    files_indexed: int = 0
    chunks_added: int = 0
    errors: int = 0
    error: str = ""


def config_from_connector(conn: ConnectorConfig) -> BitbucketConfig:
    """Bitbucket settings from a connector (new settings, or legacy clone URLs).

    Repo entries may carry their own branch (``<clone URL> develop`` or
    ``<slug> develop``); that branch wins over the connector-wide fallback.
    """
    settings = conn.settings or {}
    workspace = str(settings.get("workspace") or "")
    default_branch = str(settings.get("branch") or "main")
    repos: list[tuple[str, str]] = []
    raw_repos = settings.get("repos") or []
    if isinstance(raw_repos, str):
        raw_repos = [raw_repos]
    for entry in raw_repos:
        entry = str(entry).strip()
        if not entry:
            continue
        parts = entry.split()
        branch = parts[1] if len(parts) > 1 else default_branch
        m = re.search(r"bitbucket\.org[/:]([^/]+)/([^/\s]+?)(?:\.git)?(?:\s|$)", entry)
        if m:
            workspace = workspace or m.group(1)
            repos.append((m.group(2), branch))
        else:
            repos.append((parts[0], branch))          # a bare repo slug
    if not workspace:
        raise BitbucketSyncError("Bitbucket connector needs a workspace (settings.workspace)")
    return BitbucketConfig(workspace=workspace, repos=repos, branch=default_branch)


def resolve_email(project: Project, conn: ConnectorConfig) -> str:
    """The Atlassian account email for REST Basic auth.

    Bitbucket's REST API accepts Basic auth only with the Atlassian account
    email — the Bitbucket *username* (a common console setting) is rejected
    with 401. Resolve, in order: the ``bitbucket_email`` secret, the
    connector's ``email`` setting, a Jira/Confluence connector's ``email``
    setting on the same project, the project's legacy Atlassian email. The
    ``username`` setting counts only when it is actually an email address.
    """
    candidates = [
        connector_secret(project.slug, conn, "bitbucket_email"),
        str((conn.settings or {}).get("email") or ""),
    ]
    for other in project.connectors_of():
        if other.type in ("jira", "confluence"):
            candidates.append(str((other.settings or {}).get("email") or ""))
    candidates.append(str(getattr(project.knowledge, "atlassian_email", "") or ""))
    candidates.append(str((conn.settings or {}).get("username") or ""))
    for candidate in candidates:
        candidate = candidate.strip()
        if "@" in candidate:
            return candidate
    return ""


class BitbucketClient:
    """Minimal Bitbucket Cloud REST client (repositories, branch heads, source trees).

    Auth forms, in order: HTTP Basic with the Atlassian account email (the
    form scoped API tokens document for REST), then ``Authorization: Bearer``
    (access tokens, and API tokens since 2026-08). A 401 on the first form
    retries once with the other and keeps whichever form worked.
    """

    def __init__(self, token: str, email: str = "", transport: httpx.AsyncBaseTransport | None = None,
                 base_url: str = API_BASE) -> None:
        if not token:
            raise BitbucketSyncError("no Bitbucket token in the secret backend "
                                     "(connector secret 'bitbucket_token')")
        self._token = token
        self._email = email.strip()
        self._auth_form = "basic" if self._email else "bearer"
        self._client = httpx.AsyncClient(base_url=base_url, headers={"Accept": "application/json"},
                                         transport=transport, timeout=60.0)

    async def close(self) -> None:
        await self._client.aclose()

    def _auth(self, form: str) -> httpx.Auth | None:
        return httpx.BasicAuth(self._email, self._token) if form == "basic" else None

    def _headers(self, form: str) -> dict[str, str]:
        return {} if form == "basic" else {"Authorization": f"Bearer {self._token}"}

    async def _request(self, url: str) -> httpx.Response:
        resp = await self._client.get(url, auth=self._auth(self._auth_form),
                                      headers=self._headers(self._auth_form))
        if resp.status_code == 401:
            alternate = "bearer" if self._auth_form == "basic" else "basic"
            if alternate == "basic" and not self._email:
                return resp
            retry = await self._client.get(url, auth=self._auth(alternate),
                                           headers=self._headers(alternate))
            if retry.status_code != 401:
                self._auth_form = alternate
                return retry
        return resp

    async def _get_json(self, url: str) -> dict[str, Any]:
        resp = await self._request(url)
        if resp.status_code != 200:
            detail = ""
            try:
                detail = str((resp.json().get("error") or {}).get("message") or "")[:200]
            except Exception:
                detail = resp.text[:200]
            hint = (" (check the token has Bitbucket scopes such as "
                    "read:repository:bitbucket)" if resp.status_code == 401 else "")
            raise BitbucketSyncError(
                f"Bitbucket GET {url.split('?')[0]} failed: HTTP {resp.status_code}"
                + (f" — {detail}" if detail else "") + hint)
        return resp.json()

    async def _paged(self, url: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        next_url: str | None = url
        while next_url:
            page = await self._get_json(next_url)
            out.extend(page.get("values") or [])
            next_url = page.get("next")
        return out

    async def list_repositories(self, workspace: str) -> list[str]:
        values = await self._paged(f"/repositories/{workspace}?pagelen=100")
        return [str(v["slug"]) for v in values if v.get("slug")]

    async def branch_head(self, workspace: str, repo: str, branch: str) -> str:
        data = await self._get_json(f"/repositories/{workspace}/{repo}/refs/branches/{branch}")
        return str((data.get("target") or {}).get("hash") or "")

    async def list_tree(self, workspace: str, repo: str, sha: str) -> list[dict[str, Any]]:
        """Every file entry under the commit, walking directories recursively."""
        files: list[dict[str, Any]] = []
        pending = [""]
        while pending:
            directory = pending.pop()
            suffix = f"{directory}/" if directory else ""
            entries = await self._paged(
                f"/repositories/{workspace}/{repo}/src/{sha}/{suffix}?pagelen=100")
            for entry in entries:
                if len(files) + len(pending) > _MAX_TREE_ENTRIES:
                    raise BitbucketSyncError(f"{workspace}/{repo}: tree exceeds {_MAX_TREE_ENTRIES} entries")
                path = str(entry.get("path") or "")
                if entry.get("type") == "commit_directory":
                    if Path(path).name not in _SKIP_DIRS:
                        pending.append(path)
                elif entry.get("type") == "commit_file":
                    files.append(entry)
        return files

    async def fetch_file(self, workspace: str, repo: str, sha: str, path: str) -> bytes:
        resp = await self._request(f"/repositories/{workspace}/{repo}/src/{sha}/{path}")
        if resp.status_code != 200:
            raise BitbucketSyncError(f"Bitbucket fetch {repo}/{path} failed: HTTP {resp.status_code}")
        return resp.content


def _state_path() -> Path:
    return home() / "muse" / "bitbucket-state.json"


def _load_state() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _save_state(state: dict[str, dict[str, Any]]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _mirrorable(path: str, size: int) -> bool:
    """Mirror what code ingestion can index: known text extensions, no vendored dirs, ≤2 MB."""
    parts = Path(path).parts
    if any(p in _SKIP_DIRS for p in parts):
        return False
    if size > _MAX_MIRROR_BYTES:
        return False
    return Path(path).suffix.lower() in _INDEXABLE_EXTENSIONS


async def mirror_repo(client: BitbucketClient, workspace: str, repo: str, sha: str,
                      mirror: Path) -> int:
    """Write the repository's indexable files at ``sha`` into ``mirror``; returns files written."""
    entries = await client.list_tree(workspace, repo, sha)
    wanted = {str(e["path"]): int(e.get("size") or 0) for e in entries
              if e.get("path") and _mirrorable(str(e["path"]), int(e.get("size") or 0))}
    mirror.mkdir(parents=True, exist_ok=True)
    written = 0
    for path in sorted(wanted):
        content = await client.fetch_file(workspace, repo, sha, path)
        target = mirror / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_bytes() != content:
            target.write_bytes(content)
            written += 1
    for existing in sorted(mirror.rglob("*"), reverse=True):     # drop files deleted upstream
        if existing.is_file() and str(existing.relative_to(mirror)) not in wanted:
            existing.unlink()
    return written


async def sync_bitbucket(project: Project, client: BitbucketClient | None = None,
                         ingestor: CodeIngestor | None = None) -> list[RepoSyncResult]:
    """Sync every configured Bitbucket repository into the knowledge base."""
    conns = project.connectors_of("bitbucket", enabled_only=True)
    if not conns:
        raise BitbucketSyncError("no enabled Bitbucket connector on this project")
    results: list[RepoSyncResult] = []
    state = _load_state()
    own_client = client is None
    for conn in conns:
        cfg = config_from_connector(conn)
        if own_client:
            token = connector_secret(project.slug, conn, "bitbucket_token") \
                or connector_secret(project.slug, conn, "token")
            client = BitbucketClient(token, email=resolve_email(project, conn))
        assert client is not None
        try:
            repos = cfg.repos or [(slug, cfg.branch)
                                  for slug in await client.list_repositories(cfg.workspace)]
        except Exception as exc:
            results.append(RepoSyncResult(repo=f"{cfg.workspace}/*", errors=1, error=str(exc)[:300]))
            continue
        for repo, branch in repos:
            result = RepoSyncResult(repo=f"{cfg.workspace}/{repo}")
            results.append(result)
            try:
                head = await client.branch_head(cfg.workspace, repo, branch)
                if not head:
                    raise BitbucketSyncError(f"branch {branch} has no head commit")
                result.sha = head
                key = f"{cfg.workspace}/{repo}"
                if state.get(key, {}).get("sha") == head:
                    result.skipped_unchanged = True
                    continue
                mirror = home() / "repos" / cfg.workspace / repo
                result.files_written = await mirror_repo(client, cfg.workspace, repo, head, mirror)
                code = ingestor or CodeIngestor()
                synced = await code.sync_repo(RepoConfig(
                    url=f"https://bitbucket.org/{cfg.workspace}/{repo}",
                    branch=branch, name=repo, local_path=mirror, local_sha=head))
                result.files_indexed = synced.files_indexed
                result.chunks_added = synced.chunks_added
                result.errors += synced.errors
                if synced.error:
                    result.error = synced.error
                if not synced.errors:
                    # Only a clean sync may mark the commit done; a failed file must
                    # be retried by the next sync instead of skipped as "unchanged".
                    state[key] = {"sha": head, "branch": branch,
                                  "synced_at": datetime.now(UTC).isoformat(timespec="seconds"),
                                  "files": result.files_written}
                    _save_state(state)
            except Exception as exc:
                result.errors += 1
                result.error = str(exc)[:300]
                logger.warning("Bitbucket sync failed for %s: %s", result.repo, result.error)
    if own_client and client is not None:
        await client.close()
    return results
