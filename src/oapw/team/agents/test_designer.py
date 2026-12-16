"""Test Designer — turns the story and the knowledge base into test cases, one work item each.

Two steps, both on the strong model:

1. **Conditions.** Sources are gathered and tagged (``design_sources``): the story, tickets it names
   and related ones, earlier bugs, code (with the lines that hold validation, errors and permission
   checks), wiki pages and approved lessons. The model lists every testable condition with the tags
   of the sources that state it.
2. **Cases.** The model writes cases covering those conditions, each with the data it needs.

Which sources a case is based on is worked out here from the tags (the model's own titles are not
trusted), and its test data is filled in here (``case_data``): generated inputs, the run's setup
values, the project's known test data, or *missing*. Unclear behaviour becomes a question card instead
of an invented requirement.
"""

from __future__ import annotations

from typing import Any

import oapw.prompts as prompts
from oapw.project import current
from oapw.team import agents as registry
from oapw.team import case_data, design_sources
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, FollowUp, QaAgent
from oapw.team.agents.models import CaseSource, ConditionList, TestCondition, TestDesign
from oapw.team.agents.testdata import setup_vars
from oapw.team.llm import as_data

MAX_CASES = 10          # default; the System page can change it (settings.json "max_cases", 1–20)
MAX_CONDITIONS = 20


def max_cases() -> int:
    from oapw.core.model_router import _settings
    try:
        return max(1, min(20, int(_settings().get("max_cases", MAX_CASES))))
    except (TypeError, ValueError):
        return MAX_CASES


def _clean_conditions(raw: list[TestCondition], sources: list[design_sources.Source],
                      story: design_sources.Source) -> list[dict[str, Any]]:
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
        if len(out) >= MAX_CONDITIONS:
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
        limit = max_cases()
        project = current()

        # 1. Sources, tagged.
        sources = await design_sources.gather(ctx, focus, ticket, title, types)
        story = design_sources.story_source(title, ticket)
        index = [story.index()] + [s.index() for s in sources]
        ctx.evidence.json("sources", index)

        # 2. Conditions.
        conditions: list[dict[str, Any]] = []
        questions: list[str] = []
        try:
            found = await ctx.llm.structured(prompts.render(
                "team_conditions.j2", title=title,
                ticket=as_data("ticket", ticket, 4000) if ticket else "",
                sources=as_data("sources", design_sources.render(sources), design_sources.BUDGET + 3000),
                max_conditions=MAX_CONDITIONS), ConditionList, temperature=0.1)
            conditions = _clean_conditions(found.conditions, sources, story)
            questions += found.open_questions
        except Exception as exc:
            ctx.evidence.note(f"listing test conditions failed, designing from the sources directly: {exc}")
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
            "team_design.j2", title=title, focus=focus,
            ticket=as_data("ticket", ticket, 1500 if conditions else 4000) if ticket else "",
            conditions=as_data("conditions", cond_text, 5000) if conditions else "",
            kb_context="" if conditions else as_data("sources", design_sources.render(sources),
                                                     design_sources.BUDGET + 3000),
            web_url=ctx.env.web_url, api_url=ctx.env.api_url, roles=roles, types=types, max_cases=limit,
            role_access=as_data("roles", "\n".join(role_lines), 2000) if role_lines else "",
            data_rules=case_data.RULES, known="\n".join(known_lines),
            mailbox=bool(project and project.mailbox.type),
        )
        design = await ctx.llm.structured(prompt, TestDesign, temperature=0.1)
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
            "sources": index, "missing_data": [{"name": n, "about": a} for n, a in missing]})
