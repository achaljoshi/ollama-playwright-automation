"""Atlassian Cloud REST client — Jira + Confluence via httpx.

Credentials:
  OAPW_ATLASSIAN_URL   — your Atlassian Cloud base URL (e.g. https://company.atlassian.net)
  OAPW_ATLASSIAN_EMAIL — your Atlassian account email
  API token stored in OS keyring under key ("oapw:atlassian", email)
  To save: oapw auth atlassian --email you@company.com

Responses cached in L2 (1-day TTL) to stay under rate limits.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

logger = logging.getLogger(__name__)


@dataclass
class JiraTicket:
    id: str
    key: str
    summary: str
    description: str
    status: str
    issue_type: str
    priority: str
    components: list[str]
    labels: list[str]
    acceptance_criteria: str
    url: str
    linked_confluence: list[str] = field(default_factory=list)
    description_md: str = ""          # the description as Markdown (headings, lists, tables kept)
    updated: str = ""


@dataclass
class ConfluencePage:
    id: str
    title: str
    space_key: str
    body: str
    url: str
    version: int
    last_modified: str
    author: str
    labels: list[str] = field(default_factory=list)
    linked_jira: list[str] = field(default_factory=list)
    body_md: str = ""                 # the page as Markdown (headings, lists, tables kept)


_JIRA_FIELDS = "summary,description,status,issuetype,priority,components,labels,updated,comment,issuelinks,subtasks,parent"
_CONF_EXPAND = "body.storage,version,metadata.labels,history"
_ATLASSIAN_TTL = 24 * 3600  # 1 day


class AtlassianClient:
    """Async REST client for Atlassian Cloud (Jira + Confluence)."""

    def __init__(
        self,
        base_url: str | None = None,
        email: str | None = None,
        api_token: str | None = None,
        cache=None,
    ) -> None:
        from oapw.core.config import get_config
        cfg = get_config()
        self._base_url = (base_url or getattr(cfg, "atlassian_url", "") or "").rstrip("/")
        # Issue #18: Basic-auth credentials must only ever go over HTTPS
        # (plain HTTP allowed solely for a local stub on loopback).
        if self._base_url:
            from urllib.parse import urlparse
            _p = urlparse(self._base_url)
            if _p.scheme != "https" and _p.hostname not in ("localhost", "127.0.0.1", "::1"):
                raise ValueError(
                    f"Atlassian site URL must be https (got {self._base_url!r}): "
                    "refusing to send Basic-auth credentials over plain HTTP")
        self._email = email or getattr(cfg, "atlassian_email", "") or ""
        self._api_token = api_token or self._load_token()
        self._cache = cache
        self._http: httpx.AsyncClient | None = None

    def _load_token(self) -> str:
        try:
            import keyring
            return keyring.get_password("oapw:atlassian", self._email or "default") or ""
        except Exception:
            return ""

    @classmethod
    def save_token(cls, email: str, token: str) -> None:
        """Persist an API token to the OS keyring."""
        import keyring
        keyring.set_password("oapw:atlassian", email, token)

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            auth_b64 = base64.b64encode(
                f"{self._email}:{self._api_token}".encode()
            ).decode()
            self._http = httpx.AsyncClient(
                base_url=self._base_url,
                headers={
                    "Authorization": f"Basic {auth_b64}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                timeout=30.0,
            )
        return self._http

    def _get_cache(self):
        if self._cache is None:
            from oapw.cache.manager import get_cache
            self._cache = get_cache()
        return self._cache

    def _cache_key(self, path: str, params: dict | None = None) -> str:
        # Issue #24: the instance belongs in the key — two Atlassian sites
        # (or a re-pointed config) must never serve each other's content.
        raw = f"atlassian:{self._base_url}:{path}:{params or {}}"
        return hashlib.blake2b(raw.encode(), digest_size=16).hexdigest()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        """One HTTP call with bounded retry (issue #24): 429/5xx and
        transport errors retry with backoff honouring Retry-After; other
        statuses raise at once."""
        import asyncio as _asyncio
        http = self._get_http()
        last: Exception | None = None
        for attempt in range(3):
            try:
                resp = await http.request(method, path, **kwargs)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    delay = float(resp.headers.get("Retry-After") or 0) or 0.5 * (2 ** attempt)
                    await _asyncio.sleep(min(delay, 5.0))
                    continue
                resp.raise_for_status()
                return resp.json()
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last = exc
                if attempt < 2:
                    await _asyncio.sleep(0.5 * (2 ** attempt))
                    continue
                raise
        raise RuntimeError(f"Atlassian request failed after retries: {last}")

    def _assert_configured(self) -> None:
        if not self._base_url or not self._api_token:
            raise RuntimeError(
                "Atlassian credentials not configured. "
                "Set OAPW_ATLASSIAN_URL and OAPW_ATLASSIAN_EMAIL, then run: "
                "oapw auth atlassian --email you@company.com"
            )

    async def _get(self, path: str, params: dict | None = None) -> Any:
        key = self._cache_key(path, params)
        cached = self._get_cache().get("confluence", key)
        if cached is not None:
            return cached

        self._assert_configured()
        data = await self._request("GET", path, params=params)
        self._get_cache().set("confluence", key, data, ttl=_ATLASSIAN_TTL)
        return data

    async def _post(self, path: str, body: dict) -> Any:
        """POST request (not cached — used for search endpoints)."""
        self._assert_configured()
        return await self._request("POST", path, json=body)

    async def close(self) -> None:
        if self._http:
            await self._http.aclose()
            self._http = None

    # ── Jira ─────────────────────────────────────────────────────────────────

    async def get_jira_issue(self, issue_key: str) -> JiraTicket:
        data = await self._get(
            f"/rest/api/3/issue/{issue_key}",
            params={"fields": _JIRA_FIELDS},
        )
        # Issue #24: one shared parser — single-ticket ingest must produce
        # exactly what bulk sync produces (description_md, updated, ...).
        return self._parse_jira_issue(data)

    async def search_jira(self, jql: str, max_results: int = 50) -> list[JiraTicket]:
        """Search Jira using JQL.

        Paginates automatically using cursor-based nextPageToken (Jira Cloud
        2024+). Pass max_results=0 (or a negative value) to fetch every ticket
        that matches the query.

        Falls back to POST /rest/api/3/search, then GET /rest/api/3/search if
        the preferred endpoint returns an error.
        """
        tickets: list[JiraTicket] = []
        async for page in self._iter_jira_pages(jql, page_size=100):
            for issue in page:
                tickets.append(self._parse_jira_issue(issue))
            if max_results > 0 and len(tickets) >= max_results:
                return tickets[:max_results]
        return tickets

    async def list_jira_keys(self, jql: str) -> set[str]:
        """Every issue key matching ``jql`` (lightweight fields), for deletion reconciliation."""
        keys: set[str] = set()
        async for page in self._iter_jira_pages(jql, page_size=100, fields="summary"):
            for issue in page:
                if issue.get("key"):
                    keys.add(str(issue["key"]))
        return keys

    async def _iter_jira_pages(self, jql: str, page_size: int = 100, fields: str | None = None):
        """Async generator that yields one page (list of raw issue dicts) at a time.

        Uses cursor-based pagination via nextPageToken (Jira Cloud 2024+).
        Falls back to offset-based pagination if the new endpoint is unavailable.
        """
        fields_list = (fields or _JIRA_FIELDS).split(",")

        # Detect which search endpoint works on first call
        _use_new_api: bool | None = None

        next_page_token: str | None = None
        start_at: int = 0

        while True:
            # ── Try new cursor-based endpoint ─────────────────────────────────
            if _use_new_api is not False:
                body: dict = {"jql": jql, "maxResults": page_size, "fields": fields_list}
                if next_page_token:
                    body["nextPageToken"] = next_page_token
                try:
                    data = await self._post("/rest/api/3/search/jql", body)
                    _use_new_api = True
                    issues = data.get("issues", [])
                    yield issues
                    if data.get("isLast", True) or not issues:
                        return
                    next_page_token = data.get("nextPageToken")
                    if not next_page_token:
                        return
                    continue
                except Exception as exc:
                    # Issue #24: fall back to the legacy endpoint only when
                    # the new one is genuinely gone (404/410) — a 401/429/500
                    # must surface, not silently downgrade the sync.
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if _use_new_api is None and status in (404, 410):
                        logger.debug("New Jira search API unavailable (%s), falling back", exc)
                        _use_new_api = False
                    else:
                        raise

            # ── Legacy offset-based fallback ──────────────────────────────────
            body_legacy: dict = {
                "jql": jql,
                "maxResults": page_size,
                "startAt": start_at,
                "fields": fields_list,
            }
            last_error: Exception | None = None
            data = None
            for endpoint, use_post in [
                ("/rest/api/3/search", True),
                ("/rest/api/3/search", False),
            ]:
                try:
                    if use_post:
                        data = await self._post(endpoint, body_legacy)
                    else:
                        data = await self._get(
                            endpoint,
                            params={
                                "jql": jql,
                                "maxResults": page_size,
                                "startAt": start_at,
                                "fields": ",".join(fields_list),
                            },
                        )
                    break
                except Exception as exc:
                    last_error = exc
                    logger.debug("Jira search via %s failed: %s", endpoint, exc)

            if data is None:
                raise RuntimeError(f"JQL search failed: {last_error}")

            issues = data.get("issues", [])
            yield issues
            if not issues:
                return
            start_at += len(issues)
            total = data.get("total", 0)
            if total and start_at >= total:
                return

    def _parse_jira_issue(self, issue: dict) -> JiraTicket:
        fields = issue.get("fields", {})
        raw_desc = fields.get("description") or {}
        desc = _adf_to_text(raw_desc)
        from oapw.knowledge.text_prep import adf_to_markdown
        return JiraTicket(
            id=issue["id"],
            key=issue["key"],
            summary=fields.get("summary", ""),
            description=desc,
            status=(fields.get("status") or {}).get("name", ""),
            issue_type=(fields.get("issuetype") or {}).get("name", ""),
            priority=(fields.get("priority") or {}).get("name", ""),
            components=[c["name"] for c in (fields.get("components") or [])],
            labels=fields.get("labels") or [],
            acceptance_criteria=_extract_ac(desc),
            url=f"{self._base_url}/browse/{issue['key']}",
            description_md=adf_to_markdown(raw_desc),
            updated=str(fields.get("updated") or "")[:10],
        )

    # ── Confluence ────────────────────────────────────────────────────────────

    async def get_confluence_page(self, page_id: str) -> ConfluencePage:
        data = await self._get(
            f"/wiki/rest/api/content/{page_id}",
            params={"expand": _CONF_EXPAND},
        )
        storage = data.get("body", {}).get("storage", {}).get("value") or ""
        body = _html_to_text(storage)
        history = data.get("history", {}).get("lastUpdated", {})
        return ConfluencePage(
            id=data["id"],
            title=data.get("title", ""),
            space_key=(data.get("space") or {}).get("key", ""),
            body=body,
            body_md=_md(storage),
            url=f"{self._base_url}/wiki{data.get('_links', {}).get('webui', '')}",
            version=(data.get("version") or {}).get("number", 0),
            last_modified=history.get("when", ""),
            author=(history.get("by") or {}).get("displayName", ""),
            labels=[
                lbl["name"]
                for lbl in (
                    data.get("metadata", {})
                    .get("labels", {})
                    .get("results") or []
                )
            ],
        )

    async def search_confluence(
        self, cql: str, max_results: int = 20, page_size: int = 25
    ) -> list[ConfluencePage]:
        """Pages matching ``cql``, following Confluence's paging (it returns a few dozen per request).

        ``max_results`` <= 0 means no cap.
        """
        items: list[dict] = []
        seen: set[str] = set()
        cursor = ""
        while True:
            want = page_size if max_results <= 0 else min(page_size, max_results - len(items))
            if want <= 0:
                break
            params = {"cql": cql, "limit": want, "expand": _CONF_EXPAND}
            if cursor:
                params["cursor"] = cursor   # Confluence Cloud pages with a cursor; it ignores `start`
            data = await self._get("/wiki/rest/api/content/search", params=params)
            batch = [i for i in data.get("results", []) if i.get("id") not in seen]
            seen.update(i.get("id") for i in batch)
            items += batch
            nxt = (data.get("_links") or {}).get("next") or ""
            cursor = parse_qs(urlparse(nxt).query).get("cursor", [""])[0]
            if not batch or not cursor:
                break
        pages: list[ConfluencePage] = []
        for item in items:
            storage = item.get("body", {}).get("storage", {}).get("value") or ""
            body = _html_to_text(storage)
            history = item.get("history", {}).get("lastUpdated", {})
            pages.append(ConfluencePage(
                id=item["id"],
                title=item.get("title", ""),
                space_key=(item.get("space") or {}).get("key", ""),
                body=body,
                body_md=_md(storage),
                url=f"{self._base_url}/wiki{item.get('_links', {}).get('webui', '')}",
                version=(item.get("version") or {}).get("number", 0),
                last_modified=history.get("when", ""),
                author=(history.get("by") or {}).get("displayName", ""),
                labels=[
                    lbl["name"]
                    for lbl in (
                        item.get("metadata", {})
                        .get("labels", {})
                        .get("results") or []
                    )
                ],
            ))
        return pages

    async def find_linked_confluence(self, issue_key: str) -> list[str]:
        """Return Confluence page IDs linked to a Jira issue via remote links."""
        try:
            data = await self._get(f"/rest/api/3/issue/{issue_key}/remotelink")
            page_ids: list[str] = []
            for link in data:
                url = link.get("object", {}).get("url", "")
                m = re.search(r"/pages/(\d+)", url)
                if m:
                    page_ids.append(m.group(1))
            return page_ids
        except Exception:
            return []


# ── Text extraction helpers ───────────────────────────────────────────────────

def _md(storage: str) -> str:
    from oapw.knowledge.text_prep import html_to_markdown
    return html_to_markdown(storage)


def _html_to_text(html: str) -> str:
    """Strip HTML tags to plain text."""
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
    html = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", html).strip()


def _adf_to_text(adf: dict | list | str) -> str:
    """Convert Atlassian Document Format JSON to plain text."""
    parts: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            parts.append(node)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, dict):
            if node.get("type") == "text":
                text = node.get("text", "")
                href = next(((m.get("attrs") or {}).get("href") for m in node.get("marks") or []
                             if m.get("type") == "link"), "")
                parts.append(f"{text} ({href})" if href and href != text else text)
            elif "content" in node:
                _walk(node["content"])
                if node.get("type") in ("paragraph", "heading", "listItem", "bulletList"):
                    parts.append("\n")

    _walk(adf)
    return " ".join(p for p in parts if p.strip())


def _extract_ac(text: str) -> str:
    """Extract the acceptance-criteria section from an issue description.

    Issue #24: only a headed section counts — the old pattern matched the
    word "given" anywhere in prose and harvested 1,500 chars of narrative
    as if they were criteria.
    """
    m = re.search(
        r"(acceptance criteria|ac:)(.{0,1500})",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        return m.group(0).strip()[:1500]
    # A structured Given/When/Then statement is criteria even without a
    # heading — but it takes the full when…then shape, not a stray "given".
    gwt = re.search(r"\bwhen\b.{0,1200}?\bthen\b.{0,300}", text, re.IGNORECASE | re.DOTALL)
    return gwt.group(0).strip()[:1500] if gwt else ""


_client: AtlassianClient | None = None


def get_atlassian_client() -> AtlassianClient:
    global _client
    if _client is None:
        _client = AtlassianClient()
    return _client


def reset_atlassian_client() -> None:
    global _client
    _client = None
