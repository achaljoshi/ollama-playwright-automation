"""Data Access — can one user read another user's records by asking the API directly?

The Access agent checks pages; this one checks *records*, the classic broken-access-control bug
(also called IDOR): the screen hides another user's data, but the API hands it over to anyone who
asks with the right ID.

  1. Sign in as each test user and open their landing page, key pages and menu. Record the API GET
     calls their own screens make (JSON answers only), especially those carrying an ID
     (``/api/jobs/1234``, ``?customerId=…``).
  2. Sign in as every *other* user and replay those exact GET calls with that user's session.
  3. Judge each replay:
       refused (401/403/404, or a different answer)        → passed
       same data, and the two users are in different
       tenants (Users & roles → Tenant)                       → failed: data crosses tenants
       same data, the replaying user's own screens never
       call that endpoint at all                              → failed: role reads data it has no screen for
       same data, same tenant, an endpoint the role also uses → unverified: may be shared by design;
                                                                 the owner decides on the card

Only GET is ever replayed, and each call goes through the environment policy first.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from oapw.project import Persona, current
from oapw.team import approvals
from oapw.team.agents import register
from oapw.team.agents.access import _NAV_JS
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import LoginError, fresh_session, page_urls, secret_for, sign_in

MAX_PAGES = 8
MAX_CALLS = 20
_ID_SEG = re.compile(r"^(\d{2,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{24})$", re.I)
_ID_PARAM = re.compile(r"(^|[?&])([a-z_]*id|uuid)=([^&]+)", re.I)


def pattern(url: str) -> str:
    """The endpoint without its IDs: /api/jobs/1234?x=1 → /api/jobs/{id}."""
    p = urlparse(url)
    segs = ["{id}" if _ID_SEG.match(s) else s for s in p.path.split("/")]
    return f"{p.hostname}{'/'.join(segs)}"


def has_id(url: str) -> bool:
    p = urlparse(url)
    return any(_ID_SEG.match(s) for s in p.path.split("/")) or bool(_ID_PARAM.search(p.query))


def fingerprint(body: str) -> str:
    return hashlib.blake2b(body.encode(errors="replace"), digest_size=8).hexdigest()


def owner_rulings(env: str) -> tuple[set[str], set[str]]:
    """Endpoints the owner already ruled on for this env: (shared by design, private)."""
    shared: set[str] = set()
    private: set[str] = set()
    for c in approvals.list_cards(kind="question"):
        if c.agent != "data_access" or c.status == "open" or c.payload.get("env") != env:
            continue
        (shared if c.answer == 1 else private).update(c.payload.get("patterns", []))
    return shared, private - shared


def judge(own: dict, other_status: int, other_body: str, same_tenant: bool | None,
          other_uses_endpoint: bool, ruling: str = "") -> tuple[str, str]:
    """(verdict, why) for one replay. ``ruling`` is the owner's earlier answer: shared | private | ''."""
    if other_status in (401, 403, 404) or other_status >= 300:
        return "passed", f"refused (HTTP {other_status})"
    if fingerprint(other_body) != own["fp"]:
        return "passed", "a different answer (the user's own data, or a filtered view)"
    if ruling == "private":
        return "failed", "returns another user's record; you ruled this endpoint private"
    if ruling == "shared" and same_tenant is not False:
        return "passed", "the same data, shared by design (your earlier ruling)"
    if same_tenant is False:
        return "failed", "the same record is returned to a user of another tenant"
    if not other_uses_endpoint:
        return "failed", "returns the same data to a role whose own screens never use this endpoint"
    return "unverified", "returns the same data; this endpoint is shared by both roles — may be by design"


@register
class DataAccess(QaAgent):
    name = "data_access"
    description = "Cross-role record access: replays each user's API reads as every other user (IDOR check)"
    needs_browser = True

    async def _as(self, ctx: AgentContext, project, persona: Persona) -> bool:
        password = secret_for(project, persona)
        if not password:
            ctx.evidence.note(f"{persona.name}: no password stored")
            return False
        await fresh_session(ctx)
        try:
            await sign_in(ctx.page, ctx.env, persona, password, project.login)
            return True
        except LoginError as exc:
            ctx.evidence.note(f"{persona.name}: sign-in failed: {exc}")
            return False

    async def _collect(self, ctx: AgentContext, project, persona: Persona) -> dict[str, dict[str, Any]]:
        """The JSON GET calls this user's own screens make: url → {fp, status, pattern}."""
        calls: dict[str, dict[str, Any]] = {}
        hosts = ctx.env.hosts
        pending = []

        def on_response(resp) -> None:
            try:
                req = resp.request
                if req.method != "GET" or req.resource_type not in ("xhr", "fetch"):
                    return
                if urlparse(resp.url).hostname not in hosts or resp.status != 200:
                    return
                if "json" not in (resp.headers.get("content-type") or ""):
                    return
                pending.append((resp.url, asyncio.ensure_future(resp.text())))   # read now: bodies go on navigation
            except Exception:
                pass

        ctx.page.on("response", on_response)  # type: ignore[union-attr]
        try:
            urls = [u for _, u in page_urls(ctx)]
            try:
                nav = await ctx.page.evaluate(_NAV_JS)  # type: ignore[union-attr]
            except Exception:
                nav = []
            base_host = urlparse(ctx.env.web_url).hostname
            for n in nav:
                href = n.get("href") or ""
                if href and not href.startswith(("#", "javascript:", "mailto:")):
                    full = urljoin(ctx.page.url, href)  # type: ignore[union-attr]
                    if urlparse(full).hostname == base_host and full not in urls:
                        urls.append(full)
            for url in urls[:MAX_PAGES]:
                try:
                    await ctx.page.goto(url, wait_until="domcontentloaded", timeout=20000)  # type: ignore[union-attr]
                    await ctx.page.wait_for_load_state("networkidle", timeout=8000)  # type: ignore[union-attr]
                except Exception:
                    pass
            for url, reading in pending:
                try:
                    body = await reading
                except Exception:
                    continue
                if url in calls or len(body) < 3 or body.strip() in ("[]", "{}", "null"):
                    continue
                calls[url] = {"fp": fingerprint(body), "pattern": pattern(url), "size": len(body)}
        finally:
            ctx.page.remove_listener("response", on_response)  # type: ignore[union-attr]
        return calls

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        personas = [p for p in (project.personas_for(ctx.env.name) if project else [])]
        if len(personas) < 2:
            ctx.evidence.record("two or more test users", "unverified", method="deterministic",
                                explanation="needs at least two test users in this environment (Users & roles)")
            return AgentResult(verdict="unverified", summary="needs two or more test users")

        seen: dict[str, dict[str, dict[str, Any]]] = {}
        for p in personas:
            if await self._as(ctx, project, p):
                seen[p.name] = await self._collect(ctx, project, p)
                ctx.evidence.json(f"calls_{p.name}", {u: {k: v for k, v in c.items() if k != "fp"} for u, c in seen[p.name].items()})
        if len(seen) < 2:
            ctx.evidence.record("two or more users could sign in", "unverified", method="deterministic",
                                explanation="fewer than two test users could sign in (see notes)")
            return AgentResult(verdict="unverified", summary="not enough users signed in")

        by_name = {p.name: p for p in personas}
        shared, private = owner_rulings(ctx.env.name)
        unclear: list[str] = []
        unclear_patterns: set[str] = set()
        for other in seen:
            q = by_name[other]
            if not await self._as(ctx, project, q):
                continue
            headers = {"accept": "application/json"}
            own_patterns = {c["pattern"] for c in seen[other].values()}
            candidates = [(owner, url, c) for owner, calls in seen.items() if owner != other
                          for url, c in calls.items() if has_id(url) and url not in seen[other]]
            candidates.sort(key=lambda x: (x[2]["pattern"] in own_patterns, x[1]))   # never-used endpoints first
            for owner, url, own in candidates[:MAX_CALLS]:
                if not ctx.policy.enforce("GET", url).allowed:
                    continue
                try:
                    resp = await ctx.browser_context.request.get(url, headers=headers, timeout=20000)  # type: ignore[union-attr]
                    status, body = resp.status, await resp.text()
                except Exception as exc:
                    ctx.evidence.note(f"{other} → {url}: {type(exc).__name__}")
                    continue
                p_owner = by_name[owner]
                tenants = (p_owner.tenant.strip().lower(), q.tenant.strip().lower())
                same_tenant = None if not all(tenants) else tenants[0] == tenants[1]
                ruling = "private" if own["pattern"] in private else "shared" if own["pattern"] in shared else ""
                verdict, why = judge(own, status, body, same_tenant, own["pattern"] in own_patterns, ruling)
                ref = ctx.evidence.http("GET", url, status, None, body[:3000])
                crit = f"[{q.role or other}] cannot read {owner}'s record {urlparse(url).path}"
                ctx.evidence.record(crit, verdict, [ref], f"{why} (user {other}" +
                                    (f", tenant {q.tenant}" if q.tenant else "") + ")", method="deterministic")
                if verdict == "unverified":
                    unclear.append(f"- {q.role or other} can read {urlparse(url).path} that {owner}'s screens load")
                    unclear_patterns.add(own["pattern"])

        if unclear:
            approvals.ask("question", self.name, f"Shared by design? {len(unclear)} record(s) on {ctx.env.name}",
                          "Signed in as one user, the API returned exactly the same data that another user's "
                          "screens load:\n\n" + "\n".join(unclear[:12]) +
                          "\n\nIf these users should not see each other's records, say so: the next run then "
                          "treats them as failures. Tip: set each test user's tenant on Users & roles.",
                          ["These are shared by design", "These should be private: treat as bugs"], rec=1,
                          task_id=ctx.task.id, item_id=ctx.item.id, dedupe_key=f"idor:{ctx.env.name}:{ctx.task.id}",
                          payload={"env": ctx.env.name, "records": unclear[:12], "patterns": sorted(unclear_patterns)})
        checked = len(ctx.evidence.criteria)
        if not checked:
            ctx.evidence.record("records checked", "unverified", method="deterministic",
                                explanation="the users' screens made no API reads with record IDs to replay")
        return AgentResult(verdict=ctx.evidence.overall,
                           summary=f"{checked} cross-user read(s) checked across {len(seen)} users",
                           data={"users": list(seen)})
