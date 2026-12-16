"""Test Designer — turns the ticket and the knowledge base into test cases, one work item each.

Grounded only in the KB and the ticket; unclear behaviour becomes a question card instead of an
invented requirement. Runs on the judge model.
"""

from __future__ import annotations

import oapw.prompts as prompts
from oapw.project import current
from oapw.team import agents as registry
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, FollowUp, QaAgent
from oapw.team.agents.models import TestDesign
from oapw.team.agents.testdata import describe, setup_vars
from oapw.team.llm import as_data

MAX_CASES = 6   # an 8 GB machine runs one case at a time; keep a task's run reasonable


@register
class TestDesigner(QaAgent):
    __test__ = False
    name = "test_designer"
    description = "Designs positive, negative and boundary cases from the ticket and the KB"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        spec = ctx.item.spec
        types = [t for t in spec.get("types", ["functional", "api"]) if registry.get(t) is not None]
        if not types:
            ref = ctx.evidence.text("design", "No testing agent is available for the requested types.")
            ctx.evidence.record("test cases designed", "failed", [ref], "no testing agents", method="deterministic")
            return AgentResult(verdict="failed", summary="no testing agents available")

        focus = spec.get("focus") or ctx.task.title
        kb_parts = [await ctx.kb(focus, top_k=4)]
        if "api" in types:
            kb_parts.append(await ctx.kb(f"API endpoint controller route {focus}", top_k=3, source="code"))
        project = current()
        roles = sorted({p.role or p.name for p in project.personas_for(ctx.env.name)}) if project else []
        role_lines = []
        for r in (project.roles if project else []):
            has_user = project is not None and project.persona_for(ctx.env.name, r.name) is not None
            line = f"- {r.name}" + (f": {r.description}" if r.description else "")
            if r.can_access:
                line += f" | can reach: {', '.join(r.can_access[:12])}"
            if r.cannot_access:
                line += f" | must not reach: {', '.join(r.cannot_access[:12])}"
            role_lines.append(line + ("" if has_user else " | (no test user in this env)"))

        prompt = prompts.render(
            "team_design.j2", title=ctx.task.title, focus=focus,
            ticket=as_data("ticket", spec.get("ticket", ""), 4000) if spec.get("ticket") else "",
            kb_context="\n".join(p for p in kb_parts if p), web_url=ctx.env.web_url,
            api_url=ctx.env.api_url, roles=roles, types=types, max_cases=MAX_CASES,
            role_access=as_data("roles", "\n".join(role_lines), 2000) if role_lines else "",
            test_data=describe(setup_vars(ctx.task.id)),
            mailbox=bool(project and project.mailbox.type),
        )
        design = await ctx.llm.structured(prompt, TestDesign, temperature=0.1)
        cases = [c for c in design.cases if c.type in types and (c.criteria or c.api)][:MAX_CASES]
        for i, case in enumerate(cases, 1):
            case.id = case.id or f"TC{i}"
            if case.type == "api" and case.api is None:
                case.type = "functional"

        ref = ctx.evidence.json("design", design.model_dump())
        if not cases:
            ctx.evidence.record("test cases designed", "failed", [ref], "the model returned no usable cases",
                                method="deterministic")
            return AgentResult(verdict="failed", summary="no usable test cases")
        ctx.evidence.record("test cases designed", "passed", [ref], f"{len(cases)} cases", method="deterministic")

        if design.open_questions:
            ctx.ask(f"Open questions while designing: {ctx.task.title[:70]}",
                    "Cases were designed without these answers:\n" + "\n".join(f"• {q}" for q in design.open_questions[:5]),
                    ["Noted: keep the cases as designed", "I will clarify the ticket and re-run"],
                    dedupe_key=f"design-questions:{ctx.task.id}")

        gate = [spec["gate"]] if spec.get("gate") else []
        follow = [FollowUp(c.type, f"{c.id} {c.title}", {"case": c.model_dump()}, depends_on=gate) for c in cases]
        if spec.get("cross_browser") and registry.get("cross_browser"):
            follow += [FollowUp("cross_browser", f"{c.id} {c.title} (Firefox, WebKit)", {"case": c.model_dump()},
                                depends_on=gate) for c in cases if c.type == "functional"]
        return AgentResult(verdict="passed", summary=f"{len(cases)} cases: {design.summary[:120]}",
                           follow_ups=follow, data={"cases": [c.model_dump() for c in cases]})
