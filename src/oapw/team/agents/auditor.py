"""Auditor — a weekly look at how the team itself is doing (a periodic self-audit).

It reads the metrics (no product data), writes a short report, and puts its suggestions to the owner
as one card. It never changes configuration, prompts or tests on its own.
"""

from __future__ import annotations

import json

from pydantic import BaseModel, Field

from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.insights import metrics, readiness
from oapw.team.llm import as_data


class _Audit(BaseModel):
    summary: str = ""
    findings: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


@register
class Auditor(QaAgent):
    name = "auditor"
    description = "Weekly review of the team's own metrics; suggestions go to the owner as a card"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        m = metrics(days=7)
        r = readiness(days=7)
        facts = json.dumps({"metrics": m, "readiness": r}, default=str)[:6000]
        ref = ctx.evidence.json("metrics", {"metrics": m, "readiness": r})
        try:
            audit = await ctx.llm.structured(
                "You audit an automated QA team. From the metrics below, find what slowed it down or made its "
                "results less trustworthy (blocked items, retries, reviewer overturns, flaky suite cases, slow "
                "owner answers, unclear verdicts). Suggest concrete changes to budgets, test data, personas, key "
                "pages or knowledge sources. At most 5 findings and 5 suggestions.\n"
                + as_data("metrics", facts, 6000)
                + '\nReturn JSON only: {"summary": "...", "findings": ["..."], "suggestions": ["..."]}', _Audit)
        except Exception as exc:
            audit = _Audit(summary=f"model unavailable ({exc}); see the metrics file")
        report = ctx.evidence.text("audit", audit.summary + "\n\nFindings:\n" + "\n".join(f"- {f}" for f in audit.findings)
                                   + "\n\nSuggestions:\n" + "\n".join(f"- {s}" for s in audit.suggestions))
        ctx.evidence.record("weekly audit written", "passed", [ref, report], audit.summary[:300], method="deterministic")
        if audit.suggestions:
            ctx.ask("Weekly QA team audit", audit.summary + "\n\nSuggestions:\n" + "\n".join(f"• {s}" for s in audit.suggestions),
                    ["Noted", "Let's discuss"], dedupe_key=f"audit:{ctx.task.id}")
        return AgentResult(verdict="passed", summary=audit.summary[:200] or "audit written")
