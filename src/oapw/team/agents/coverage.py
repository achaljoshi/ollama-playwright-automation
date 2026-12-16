"""Coverage Analyst — what exists, what is tested, and which gaps matter most.

What exists (no model involved):
  * API endpoints: the environment's OpenAPI spec (as last read by the contract check) and routes found
    in the code knowledge base (Express/Nest-style routes and ASP.NET [Route]/[Http*] attributes);
  * pages: key pages, the pages the team has visited, and each role's allowed paths;
  * roles: the project's roles.

What is tested: regression-suite cases, and every API call and page the team's runs made in the last
30 days. Paths are compared as templates (``/jobs/123`` and ``/jobs/{id}`` are the same endpoint).

Untested items are ranked by recent code changes and bug history; the top gaps become a card that
can start a run to design tests for them.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from urllib.parse import urlparse

from oapw.project import current
from oapw.team import approvals, board, suite
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.store import team_dir

_ID = re.compile(r"^(\d+|[0-9a-f]{8}-[0-9a-f-]{27,}|[0-9a-f]{24}|\{[^}]+\}|:[A-Za-z_]+)$", re.I)
_TS_ROUTE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE)\s+(/\S*)", re.M)
_CS_PREFIX = re.compile(r'\[Route\("([^"]*)"\)\]')
_CS_VERB = re.compile(r'\[Http(Get|Post|Put|Patch|Delete)(?:\("([^"]*)"\))?\]')
WINDOW_DAYS = 30


def template(path: str) -> str:
    """/api/Jobs/123/notes?x=1 → /api/jobs/{id}/notes"""
    p = urlparse(path).path if "://" in path else path.split("?")[0]
    segs = ["{id}" if _ID.match(s) else s.lower() for s in p.strip("/").split("/") if s]
    return "/" + "/".join(segs)


def code_endpoints() -> set[str]:
    """'GET /api/jobs/{id}' from routes in the code knowledge base."""
    out: set[str] = set()
    try:
        from oapw.knowledge.vector_store import get_knowledge_store
        col = get_knowledge_store()._get_collection()
        got = col.get(where={"$and": [{"source": "code"}, {"chunk_type": {"$in": ["api_routes", "class"]}}]},
                      include=["documents", "metadatas"], limit=20000)
    except Exception:
        return out
    for text, meta in zip(got.get("documents") or [], got.get("metadatas") or [], strict=False):
        text = text or ""
        if (meta or {}).get("chunk_type") == "api_routes":
            out |= {f"{m.group(1)} {template(m.group(2))}" for m in _TS_ROUTE.finditer(text)}
            continue
        if "[Http" not in text:
            continue
        prefix_m = _CS_PREFIX.search(text)
        name = str((meta or {}).get("name", "")).removesuffix("Controller").lower()
        prefix = (prefix_m.group(1) if prefix_m else "").replace("[controller]", name)
        for m in _CS_VERB.finditer(text):
            sub = m.group(2) or ""
            path = sub if sub.startswith("/") else f"/{prefix.strip('/')}/{sub}".rstrip("/")
            out.add(f"{m.group(1).upper()} {template(path)}")
    return out


def spec_endpoints(env: str) -> set[str]:
    path = team_dir() / "openapi" / f"{env}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {f"{e.split(' ', 1)[0]} {template(e.split(' ', 1)[1])}" for e in data.get("endpoints", []) if " " in e}


def tested(env: str, since: str) -> tuple[set[str], set[str], set[str]]:
    """(endpoints, pages, roles) the team exercised on this environment since a date."""
    endpoints: set[str] = set()
    pages: set[str] = set()
    roles: set[str] = set()
    tasks = {t.id for t in board.list_tasks() if t.env == env}
    for it in board.list_items():
        if it.task_id not in tasks or (it.finished_at or "") < since:
            continue
        case = it.spec.get("case") or {}
        if case.get("role"):
            roles.add(case["role"].lower())
        api = case.get("api") or {}
        if api.get("path"):
            endpoints.add(f"{api.get('method', 'GET').upper()} {template(api['path'])}")
        d = Path(it.evidence_dir) if it.evidence_dir else None
        if not d or not d.is_dir():
            continue
        for f in (d / "http").glob("*.json") if (d / "http").is_dir() else []:
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
                endpoints.add(f"{rec['method']} {template(rec['url'])}")
            except (OSError, ValueError, KeyError):
                pass
        for f in (d / "pages").glob("*.txt") if (d / "pages").is_dir() else []:
            first = f.read_text(encoding="utf-8", errors="replace").split("\n", 1)[0]
            if first.startswith("URL: "):
                pages.add(template(first[5:].strip()))
    for c in suite.list_cases():
        api = c.case.get("api") or {}
        if api.get("path"):
            endpoints.add(f"{api.get('method', 'GET').upper()} {template(api['path'])}")
        if c.case.get("role"):
            roles.add(c.case["role"].lower())
    return endpoints, pages, roles


def rank(gaps: list[str], changed: list[str], bug_titles: list[str]) -> list[tuple[str, float, str]]:
    out = []
    for g in gaps:
        words = {w for w in re.findall(r"[a-z]{3,}", g.lower()) if w not in ("api", "get", "post", "put", "delete", "patch")}
        why, score = [], 1.0
        hits = sorted({w for w in words for f in changed if w in f.lower()})
        if hits:
            score += 2
            why.append("code changed recently (" + ", ".join(hits[:3]) + ")")
        bugs = sum(1 for t in bug_titles if any(w in t.lower() for w in words))
        if bugs:
            score += min(bugs, 3)
            why.append(f"{bugs} bug(s) mention it")
        out.append((g, score, "; ".join(why)))
    return sorted(out, key=lambda x: -x[1])


@register
class CoverageAnalyst(QaAgent):
    name = "coverage"
    description = "Maps what exists (endpoints, pages, roles) against what was tested; ranks the gaps"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        since = (dt.datetime.now() - dt.timedelta(days=WINDOW_DAYS)).isoformat()
        known_api = spec_endpoints(ctx.env.name) | code_endpoints()
        known_pages = {template(p) for p in (project.key_pages if project else []) if p.strip()}
        for r in (project.roles if project else []):
            known_pages |= {template(p) for p in r.can_access if p.startswith("/")}
        roles = {r.lower() for r in (project.role_names if project else [])}
        done_api, done_pages, done_roles = tested(ctx.env.name, since)
        known_pages |= done_pages

        api_gaps = sorted(known_api - done_api)
        page_gaps = sorted(known_pages - done_pages)
        role_gaps = sorted(roles - done_roles)
        changed = suite.changed_files(14)
        bug_titles = [c.title for c in approvals.list_cards(kind="bug_draft")]
        ranked = rank(api_gaps + [f"page {p}" for p in page_gaps], changed, bug_titles)
        report = {"env": ctx.env.name, "since": since[:10], "at": dt.datetime.now().isoformat(timespec="seconds"),
                  "api": {"known": len(known_api), "tested": len(known_api & done_api), "gaps": api_gaps},
                  "pages": {"known": len(known_pages), "tested": len(known_pages & done_pages), "gaps": page_gaps},
                  "roles": {"known": sorted(roles), "untested": role_gaps},
                  "top": [{"item": g, "score": s, "why": w} for g, s, w in ranked[:15]]}
        ref = ctx.evidence.json("coverage", report)
        (team_dir() / "coverage").mkdir(exist_ok=True)
        (team_dir() / "coverage" / f"{ctx.env.name}.json").write_text(json.dumps(report, indent=1), encoding="utf-8")

        def pct(part: int, whole: int) -> str:
            return f"{part}/{whole}" + (f" ({round(100 * part / whole)}%)" if whole else "")
        ctx.evidence.record("API endpoints exercised", "passed", [ref],
                            pct(len(known_api & done_api), len(known_api)) + (" — no endpoints known: add an OpenAPI URL or sync code"
                                                                             if not known_api else ""), method="deterministic")
        ctx.evidence.record("pages exercised", "passed", [ref], pct(len(known_pages & done_pages), len(known_pages)),
                            method="deterministic")
        ctx.evidence.record("roles exercised", "passed", [ref],
                            f"untested roles: {', '.join(role_gaps)}" if role_gaps else "every role has at least one test",
                            method="deterministic")
        qid = ""
        if ranked:
            top = ranked[:10]
            qid = approvals.ask("coverage_gaps", self.name, f"{len(api_gaps) + len(page_gaps)} untested area(s) on {ctx.env.name}",
                                "Most important first:\n" + "\n".join(f"- {g}" + (f"  ({w})" if w else "") for g, _, w in top)
                                + (f"\n\nRoles with no test: {', '.join(role_gaps)}" if role_gaps else ""),
                                ["Design tests for the top gaps", "Not now"], rec=1, task_id=ctx.task.id, item_id=ctx.item.id,
                                payload={"env": ctx.env.name, "gaps": [g for g, _, _ in top]},
                                dedupe_key=f"coverage:{ctx.env.name}:{ctx.task.id}")
        return AgentResult(verdict="passed", summary=f"API {pct(len(known_api & done_api), len(known_api))}, "
                           f"pages {pct(len(known_pages & done_pages), len(known_pages))}" + (f"; gaps card {qid}" if qid else ""),
                           data={"card": qid})
