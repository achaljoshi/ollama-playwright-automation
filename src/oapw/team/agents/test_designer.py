"""Test Designer — turns the story and the knowledge base into test cases, one work item each.

Two steps, both on the strong model:

1. **Conditions.** Sources are gathered and tagged (``design_sources``): the story, tickets it names
   and related ones, earlier bugs, code (with the lines that hold validation, errors and permission
   checks), wiki pages and approved lessons. The model lists every testable condition with the tags
   of the sources that state it.
2. **Cases.** The model writes cases covering those conditions, each with the data it needs.

With a cloud model (large context, tools) the designer is given far more of the knowledge base, and
in step 1 it searches the knowledge base itself (``kb_search``, ``kb_fetch``) and runs a read-only
data check on the test database (``db_query``) for what the gathered
sources miss; everything it finds is tagged and can be cited. A local model gets the best ~10,000
characters and no tools.

Which sources a case is based on is worked out here from the tags (the model's own titles are not
trusted), and its test data is filled in here (``case_data``): generated inputs, the run's setup
values, the project's known test data, or *missing*. Unclear behaviour becomes a question card instead
of an invented requirement.
"""

from __future__ import annotations

from typing import Any

import oapw.prompts as prompts
from oapw.llm.base import Tool
from oapw.project import current
from oapw.team import agents as registry
from oapw.team import case_data, design_sources
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, FollowUp, QaAgent
from oapw.team.agents.models import CaseSource, ConditionList, TestCondition, TestDesign
from oapw.team.agents.testdata import setup_vars
from oapw.team.llm import as_data

MAX_CASES = {"local": 10, "cloud": 30}     # defaults; the System page can set a number (settings "max_cases", 1–50)
MAX_CONDITIONS = {"local": 20, "cloud": 40}
SEARCH_TURNS = 12


def _scale(llm: Any) -> str:
    return "cloud" if getattr(llm, "capable", False) else "local"


def max_cases(llm: Any = None) -> int:
    from oapw.core.model_router import _settings
    try:
        n = int(_settings().get("max_cases") or 0)
    except (TypeError, ValueError):
        n = 0
    return max(1, min(50, n or MAX_CASES[_scale(llm)]))


def _db_check() -> bool:
    """Whether the project has set up its test databases (the db_query tool is offered)."""
    from oapw.team import dbquery
    return bool(dbquery.enabled_envs() and dbquery.databases())


def design_tools(book: design_sources.Book) -> list[Tool]:
    """The knowledge-base tools a cloud model may use while listing conditions."""
    async def search(args: dict[str, Any]) -> str:
        return await book.search(str(args.get("query", "")), str(args.get("source", "any")),
                                 bool(args.get("bugs_only", False)))

    async def fetch(args: dict[str, Any]) -> str:
        return await book.fetch(str(args.get("ref", "")))

    async def query_db(args: dict[str, Any]) -> str:
        import asyncio
        import json as _json

        from oapw.team import dbquery
        try:
            result = await asyncio.to_thread(
                dbquery.run_query, str(args.get("env", "") or (db_envs[0] if db_envs else "")),
                str(args.get("database", "")), str(args.get("sql", "")))
        except Exception as exc:  # a failed check is information, not a crash
            return f"db_query failed: {exc}"
        return _json.dumps(result, default=str)

    from oapw.team import dbquery as _dbq
    db_envs, db_names = _dbq.enabled_envs(), _dbq.databases()

    tools = [
        Tool("kb_search",
             "Search the project's knowledge base (Jira tickets, source code with its validation/error/permission "
             "rules, Confluence pages, approved lessons, documents). Results come back tagged (JIRA-n, CODE-n, "
             "CONF-n, ...) and can be cited. Search for what the sources you have do not yet show: field names, "
             "validation limits, error messages, roles and permissions, endpoints, states, earlier bugs.",
             {"type": "object", "additionalProperties": False, "required": ["query", "source", "bugs_only"],
              "properties": {
                  "query": {"type": "string", "description": "What to look for, in words or code identifiers"},
                  "source": {"type": "string", "enum": ["any", "jira", "code", "confluence", "learned", "document"]},
                  "bugs_only": {"type": "boolean", "description": "Only Jira bugs (earlier defects in this area)"}}},
             search),
        Tool("kb_fetch",
             "Read one item of the knowledge base in full: a Jira ticket by key (ABC-123) or a source file by path "
             "(repo/path/file.ts, optionally :line). Use it for tickets and files the sources mention.",
             {"type": "object", "additionalProperties": False, "required": ["ref"],
              "properties": {"ref": {"type": "string", "description": "A ticket key or a file path"}}},
             fetch),
    ]
    if db_envs and db_names:   # only when the project has set up its test databases
        tools.append(Tool(
            "db_query",
            "Run ONE read-only SQL query (SELECT / WITH / EXPLAIN / SHOW) against the test environment's "
            f"database (env {' or '.join(db_envs)}; database {db_names[0]} by default), signed in as a "
            "read-only user. This is the designer's data check: before drafting cases, look for records "
            "already in the states the story needs (fixtures by status, a precondition that must exist, "
            "counts for boundary cases) instead of assuming everything must be created. It cannot write — "
            "data is created through the app UI/API, never by SQL. Results come back as JSON (columns, "
            "rows, capped at 500).",
            {"type": "object", "additionalProperties": False, "required": ["sql"],
             "properties": {
                 "sql": {"type": "string", "description": "One read-only SQL statement"},
                 "env": {"type": "string", "enum": db_envs, "description": f"Environment (default {db_envs[0]})"},
                 "database": {"type": "string", "enum": db_names,
                              "description": f"Database (default {db_names[0]})"}}},
            query_db))
    return tools


def _clean_conditions(raw: list[TestCondition], sources: list[design_sources.Source],
                      story: design_sources.Source, most: int = 20) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in raw:
        text = " ".join((c.text or "").split())
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        out.append({"id": f"C{len(out) + 1}", "model_id": c.id, "category": (c.category or "").lower()[:30],
                    "priority": c.priority, "text": text[:400],
                    "sources": design_sources.cite(c.sources, sources, story)})
        if len(out) >= most:
            break
    return out


@register
class TestDesigner(QaAgent):
    __test__ = False
    name = "test_designer"
    description = "Designs cases from the story and the whole KB (Jira, code, wiki), each with its sources and test data"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        spec = ctx.item.spec
        types = [t for t in spec.get("types", ["functional", "api"]) if registry.get(t) is not None]
        if not types:
            ref = ctx.evidence.text("design", "No testing agent is available for the requested types.")
            ctx.evidence.record("test cases designed", "failed", [ref], "no testing agents", method="deterministic")
            return AgentResult(verdict="failed", summary="no testing agents available")

        title = ctx.task.title
        focus = spec.get("focus") or title
        ticket = spec.get("ticket", "")
        scale = _scale(ctx.llm)
        capable = scale == "cloud"
        limit = max_cases(ctx.llm)
        most_conditions = MAX_CONDITIONS[scale]
        project = current()

        # 1. Sources, tagged.
        limits = design_sources.limits_for(ctx)
        sources = await design_sources.gather(ctx, focus, ticket, title, types, limits)
        story = design_sources.story_source(title, ticket)
        data_limit = limits.budget + 3000

        # 2. Conditions (a cloud model first searches the knowledge base for what is missing).
        conditions: list[dict[str, Any]] = []
        questions: list[str] = []
        searches: list[dict[str, Any]] = []
        prompt = prompts.render(
            "team_conditions.j2", title=title, capable=capable,
            ticket=as_data("ticket", ticket, 8000 if capable else 4000) if ticket else "",
            sources=as_data("sources", design_sources.render(sources), data_limit),
            max_conditions=most_conditions)
        try:
            if capable:
                book = design_sources.Book(ctx, sources, title, ticket, limits)
                result = await ctx.llm.tools(
                    prompt, design_tools(book), ConditionList, intent="design", max_turns=SEARCH_TURNS,
                    on_tool=lambda name, args, out: searches.append(
                        {"tool": name, "input": args, "found": out.count("\n[") + int(out.startswith("["))}))
                found = result.parsed
            else:
                found = await ctx.llm.structured(prompt, ConditionList, temperature=0.1)
            conditions = _clean_conditions(found.conditions, sources, story, most_conditions)
            questions += found.open_questions
        except Exception as exc:
            ctx.evidence.note(f"listing test conditions failed, designing from the sources directly: {exc}")
        if searches:
            ctx.evidence.json("designer_searches", searches)
        index = [story.index()] + [s.index() for s in sources]
        ctx.evidence.json("sources", index)
        by_model_id = {c["model_id"]: c for c in conditions if c["model_id"]}
        if conditions:
            ctx.evidence.json("conditions", conditions)

        # 3. Cases.
        env = ctx.env.name
        setup = setup_vars(ctx.task.id)
        known = project.known_for(env) if project else {}
        known_lines = [f"  - {k}: {desc or 'no description'}" for k, (_, desc) in sorted(known.items())]
        known_lines += [f"  - {k}: created by this run's setup" for k in sorted(setup) if k != "run"]
        roles = sorted({p.role or p.name for p in project.personas_for(env)}) if project else []
        role_lines = []
        for r in (project.roles if project else []):
            has_user = project is not None and project.persona_for(env, r.name) is not None
            line = f"- {r.name}" + (f": {r.description}" if r.description else "")
            if r.can_access:
                line += f" | can reach: {', '.join(r.can_access[:12])}"
            if r.cannot_access:
                line += f" | must not reach: {', '.join(r.cannot_access[:12])}"
            role_lines.append(line + ("" if has_user else " | (no test user in this env)"))
        cond_text = "\n".join(
            f"{c['id']} [{c['category']}, {c['priority']}] {c['text']} (sources: "
            f"{', '.join(s['tag'] for s in c['sources']) or 'none'})" for c in conditions)

        prompt = prompts.render(
            "team_design.j2", title=title, focus=focus, capable=capable, db_check=_db_check(),
            ticket=as_data("ticket", ticket, 8000 if capable else 1500 if conditions else 4000) if ticket else "",
            conditions=as_data("conditions", cond_text, 20000 if capable else 5000) if conditions else "",
            # A large model sees the sources next to the conditions; a small one only when there are none.
            kb_context="" if conditions and not capable else as_data(
                "sources", design_sources.render(sources), data_limit + 40000 if capable else data_limit),
            web_url=ctx.env.web_url, api_url=ctx.env.api_url, roles=roles, types=types, max_cases=limit,
            role_access=as_data("roles", "\n".join(role_lines), 2000) if role_lines else "",
            data_rules=case_data.RULES, known="\n".join(known_lines),
            mailbox=bool(project and project.mailbox.type),
        )
        design = await ctx.llm.structured(prompt, TestDesign, temperature=0.1, intent="design")
        cases = [c for c in design.cases if c.type in types and (c.criteria or c.api)][:limit]

        run_tag = f"qa-{ctx.task.id.lower()}"
        valid_conditions = {c["id"] for c in conditions}
        resolved = []
        for i, case in enumerate(cases, 1):
            case.id = f"TC{i}"
            if case.type == "api" and case.api is None:
                case.type = "functional"
            # The conditions the case covers (the model may use its own ids or ours).
            covered = []
            for cid in case.conditions:
                c = by_model_id.get(cid) or (next((x for x in conditions if x["id"] == cid), None)
                                             if cid in valid_conditions else None)
                if c and c["id"] not in covered:
                    covered.append(c["id"])
            case.conditions = covered
            # Its sources: what it cites plus what its conditions cite, only tags that exist.
            tags = [str(t.tag) for t in case.sources]
            for cid in covered:
                tags += [s["tag"] for s in next(x for x in conditions if x["id"] == cid)["sources"]]
            case.sources = [CaseSource(**s) for s in design_sources.cite(tags, sources, story)]
            case.kb_refs = [s.title for s in case.sources if s.kind != "story"][:6]
            resolved.append(case_data.resolve(case, env=env, setup=setup, known=known, run_tag=run_tag))
        cases = resolved

        covered_ids = {cid for c in cases for cid in c.conditions}
        uncovered = [c["id"] for c in conditions if c["id"] not in covered_ids]
        missing = sorted({(d.name, d.about) for c in cases for d in case_data.missing(c)})
        design.conditions = []
        ref = ctx.evidence.json("design", {**design.model_dump(), "cases": [c.model_dump() for c in cases]})
        counts = design_sources.summary(sources)
        used = ", ".join(f"{n} {design_sources.KIND_LABEL.get(k, k)}" for k, n in counts.items()) or "no KB sources"
        if not cases:
            ctx.evidence.record("test cases designed", "failed", [ref], "the model returned no usable cases",
                                method="deterministic")
            return AgentResult(verdict="failed", summary="no usable test cases",
                               data={"conditions": conditions, "sources": index})
        ctx.evidence.record(
            "test cases designed", "passed", [ref],
            f"{len(cases)} cases" + (f" covering {len(covered_ids)} of {len(conditions)} conditions" if conditions else "")
            + f"; sources: story + {used}", method="deterministic")
        if missing:
            ctx.evidence.note("test data needed: " + "; ".join(f"{n} ({a})" if a else n for n, a in missing))

        questions += design.open_questions
        if questions:
            ctx.ask(f"Open questions while designing: {title[:70]}",
                    "Cases were designed without these answers:\n" + "\n".join(f"• {q}" for q in questions[:5]),
                    ["Noted: keep the cases as designed", "I will clarify the ticket and re-run"],
                    dedupe_key=f"design-questions:{ctx.task.id}")

        gate = [spec["gate"]] if spec.get("gate") else []
        follow = [FollowUp(c.type, f"{c.id} {c.title}"[:200], {"case": c.model_dump()}, depends_on=gate) for c in cases]
        if spec.get("cross_browser") and registry.get("cross_browser"):
            follow += [FollowUp("cross_browser", f"{c.id} {c.title} (Firefox, WebKit)"[:200], {"case": c.model_dump()},
                                depends_on=gate) for c in cases if c.type == "functional"]
        summary = f"{len(cases)} cases" + (f" from {len(conditions)} conditions" if conditions else "") + (
            f"; needs test data: {', '.join(n for n, _ in missing)}" if missing else "") + f": {design.summary[:100]}"
        return AgentResult(verdict="passed", summary=summary, follow_ups=follow, data={
            "cases": [c.model_dump() for c in cases], "conditions": conditions, "uncovered": uncovered,
            "sources": index, "missing_data": [{"name": n, "about": a} for n, a in missing],
            "searches": searches})
