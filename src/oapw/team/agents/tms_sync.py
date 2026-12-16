"""Test management sync — offers to publish a run's cases and results to Xray or Zephyr Scale.

Queued after the Curator for runs with designed test cases, when a test management tool is set up
(Integrations page). It prepares the list; publishing happens only when the owner approves the card.
"""

from __future__ import annotations

from oapw.project import current
from oapw.team import approvals, tms
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent


@register
class TmsSync(QaAgent):
    name = "tms_sync"
    description = "Prepares a run's cases and results for Xray or Zephyr Scale; publishes after approval"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        tm = project.test_management if project else None
        rows = tms.results(ctx.task.id)
        if not tm or not tm.type or not rows:
            ctx.evidence.record("results to publish", "unverified", method="deterministic",
                                explanation="no test management tool set up, or no designed cases in this run")
            return AgentResult(verdict="unverified", summary="nothing to publish")
        new = [r for r in rows if not tms.mapped(r["title"])]
        body = (f"Publish {len(rows)} result(s) of {ctx.task.id} to {tm.type.capitalize()} (project {tm.project_key}).\n"
                f"{len(new)} new test case(s) will be created; {len(rows) - len(new)} already exist.\n\n"
                + "\n".join(f"- {r['verdict']}: {r['title']}" for r in rows[:30]))
        ref = ctx.evidence.text("tms_preview", body)
        qid = approvals.ask("tms_publish", self.name, f"Publish {ctx.task.id} to {tm.type.capitalize()}?", body,
                            ["Publish", "Don't publish"], rec=1, task_id=ctx.task.id, item_id=ctx.item.id,
                            dedupe_key=f"tms:{ctx.task.id}", payload={"task": ctx.task.id})
        ctx.evidence.record("results ready to publish", "passed", [ref], f"card {qid}", method="deterministic")
        return AgentResult(verdict="passed", summary=f"{len(rows)} result(s) ready for {tm.type} ({qid})")
