"""Bug Re-tester — when a bug is fixed, checks it really is, and that nothing next to it broke.

Two phases in one task (after the environment health check):

  plan    finds how to reproduce the bug: for a bug the team filed, the exact test case and evidence
          that found it; for any other bug, the model turns the ticket's steps into a test case. It
          queues the re-run, plus up to three regression cases close to the bug, and a report step.
  report  once those have finished: "Fixed on qa", "Still failing" or "Could not confirm", with the
          evidence, as a Jira comment draft the owner approves.

The story watcher starts it by itself when a bug the team filed reaches a status such as
"Ready for QA" (Stories → settings), or from the Stories page for any bug key.
"""

from __future__ import annotations

import re
from typing import Any

from oapw.team import approvals, board, suite
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, FollowUp, QaAgent
from oapw.team.agents.models import TestCase
from oapw.team.llm import as_data
from oapw.team.store import connect

NEIGHBOURS = 3


def filed(key: str) -> dict[str, Any] | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM filed_bugs WHERE key=?", (key,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def neighbours(text: str, limit: int = NEIGHBOURS) -> list[suite.SuiteCase]:
    """Regression cases whose words overlap the bug most (cheap, no model)."""
    words = {w for w in re.findall(r"[a-z]{4,}", text.lower())}
    scored = []
    for c in suite.list_cases(include_quarantined=False):
        cw = {w for w in re.findall(r"[a-z]{4,}", " ".join([c.title, *c.case.get("criteria", [])]).lower())}
        overlap = len(words & cw)
        if overlap >= 2:
            scored.append((overlap, c))
    scored.sort(key=lambda x: -x[0])
    return [c for _, c in scored[:limit]]


@register
class BugRetester(QaAgent):
    name = "bug_retester"
    description = "Re-tests a fixed bug with the case that found it, plus nearby regression cases; drafts the Jira comment"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        if ctx.item.spec.get("phase") == "report":
            return self._report(ctx)
        return await self._plan(ctx)

    async def _plan(self, ctx: AgentContext) -> AgentResult:
        from oapw.team.agents.orchestrator import fetch_ticket
        key = ctx.item.spec.get("bug", "")
        row = filed(key)
        case: dict[str, Any] | None = None
        agent = "functional"
        if row and row.get("item_id"):
            original = board.get_item(row["item_id"])
            if original and original.spec.get("case"):
                case, agent = dict(original.spec["case"]), original.agent_type
                ctx.evidence.note(f"re-running the case that found {key}: {original.id} {original.title}")
        ticket = await fetch_ticket(key, refresh=True)
        if case is None:
            if not ticket:
                ctx.evidence.record(f"{key} can be reproduced", "unverified", method="deterministic",
                                    explanation="the bug could not be read from Jira and the team did not file it")
                return AgentResult(verdict="unverified", summary="bug not found")
            try:
                tc = await ctx.llm.structured(
                    "Turn this bug report into ONE UI test case that reproduces it. Steps: the bug's steps to "
                    "reproduce. Criteria: what should happen instead (the expected result), one per line. Do not "
                    "invent steps the report does not give.\n" + as_data("bug", ticket, 5000)
                    + '\nReturn JSON only: {"title": "...", "type": "functional", "role": "", "preconditions": "", '
                      '"steps": ["..."], "criteria": ["..."]}', TestCase)
            except Exception as exc:
                ctx.evidence.record(f"{key} can be reproduced", "unverified", method="deterministic",
                                    explanation=f"could not turn the report into steps: {exc}")
                return AgentResult(verdict="unverified", summary="no reproduction steps")
            case, agent = tc.model_dump(), tc.type
        case["title"] = f"Re-test {key}: {case.get('title', '')}"[:200]
        ref = ctx.evidence.json("retest_plan", {"bug": key, "case": case})
        near = neighbours(f"{case.get('title', '')} {ticket[:800]}")
        follow = [FollowUp(agent, case["title"], {"case": case, "retest_of": key})]
        follow += [FollowUp(c.type, f"{c.id} {c.title} (near {key})", {"case": c.case, "suite_id": c.id}) for c in near]
        follow.append(FollowUp("bug_retester", f"Re-test report: {key}",
                               {"bug": key, "phase": "report", "always": True, "rerun": "@0",
                                "near": [f"@{i}" for i in range(1, len(follow))]},
                               depends_on=[f"@{i}" for i in range(len(follow))]))
        ctx.evidence.record(f"{key} re-test planned", "passed", [ref],
                            f"re-run + {len(near)} nearby regression case(s)", method="deterministic",
                            expected="planned", actual="planned")
        return AgentResult(verdict="passed", summary=f"{key}: re-run planned with {len(near)} nearby case(s)",
                           follow_ups=follow)

    def _report(self, ctx: AgentContext) -> AgentResult:
        key = ctx.item.spec["bug"]
        rerun = board.get_item(ctx.item.spec.get("rerun", ""))
        near = [i for i in (board.get_item(x) for x in ctx.item.spec.get("near", [])) if i]
        outcome = {"passed": "Fixed", "failed": "Still failing"}.get(rerun.verdict if rerun else "", "Could not confirm")
        lines = [f"Re-tested by the QA Agent Team on {ctx.env.name}: {outcome}.", ""]
        if rerun:
            lines.append(f"Reproduction ({rerun.id}): {rerun.verdict or rerun.stage} — {rerun.result.get('summary', rerun.reason)[:300]}")
        if near:
            lines += ["", "Nearby regression cases:"]
            lines += [f"- {i.title}: {i.verdict or i.stage}" for i in near]
        broken = [i for i in near if i.verdict == "failed"]
        if broken:
            lines += ["", f"{len(broken)} nearby case(s) now fail: check whether the fix caused it."]
        lines += ["", f"Evidence: run {ctx.task.id} in the QA Agent Team."]
        text = "\n".join(lines)
        ref = ctx.evidence.text("retest_report", text)
        verdict = "passed" if outcome == "Fixed" and not broken else "failed" if outcome == "Still failing" or broken else "unverified"
        ctx.evidence.record(f"{key} is fixed on {ctx.env.name}", verdict, [ref], outcome, method="deterministic",
                            expected="Fixed",
                            actual=outcome if not broken else f"{outcome}; {len(broken)} nearby case(s) failing")
        qid = approvals.ask("jira_comment", self.name, f"Re-test {key}: {outcome}", text,
                            ["Post this as a comment in Jira", "Don't post"], rec=1, task_id=ctx.task.id,
                            item_id=ctx.item.id, dedupe_key=f"retest:{key}:{ctx.task.id}",
                            payload={"key": key, "comment": text, "purpose": "bug re-test"})
        return AgentResult(verdict=verdict, summary=f"{key}: {outcome} (comment draft {qid})", data={"card": qid})
