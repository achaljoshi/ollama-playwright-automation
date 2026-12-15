"""Curator — the only agent that proposes knowledge-base changes. Runs once a task's testing is done.

Every proposal is a card; nothing reaches the KB without the owner (see oapw.knowledge.learned).
"""

from __future__ import annotations

from oapw.knowledge import learned
from oapw.team import approvals
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, FollowUp, QaAgent

TESTED = ("functional", "api", "exploratory", "accessibility", "performance", "visual", "security", "cross_browser", "access")


@register
class Curator(QaAgent):
    name = "curator"
    description = "Turns a finished run into KB proposals, drift decisions, bug drafts and suite additions"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        from oapw.team.report import task_summary

        summary = task_summary(ctx.task.id)
        env = ctx.task.env
        follow: list[FollowUp] = []
        raised: list[str] = []
        verified: list[str] = []
        promotable: list[str] = []

        for it in summary["items"]:
            if it["agent"] not in TESTED or it["stage"] != "done":
                continue
            case_title = (it.get("case") or {}).get("title") or it["title"]
            bugs = [c for c in it["criteria"] if c["verdict"] == "failed" and c["classification"] == "real_bug"]
            direct_bugs = []
            for c in bugs:
                if c["kb_refs"]:
                    snippets = await ctx.kb_snippets(c["criterion"], top_k=1)
                    doc = snippets[0] if snippets else None
                    qid = learned.propose(
                        "drift", f"{case_title}: {c['criterion']}"[:180],
                        f"Observed on {env}: {c['explanation'][:900]}",
                        task_id=ctx.task.id, item_id=it["id"], env=env,
                        evidence=[e["url"] for e in c["evidence"]],
                        affects_doc_id=doc.id if doc else "", affects_text=doc.text[:800] if doc else "",
                        jira_keys=[ctx.task.source_ref] if ctx.task.source == "jira" else [],
                        dedupe_key=f"kb:drift:{it['id']}:{c['criterion'][:80]}",
                        body_extra="Expected per: " + ", ".join(c["kb_refs"][:4]),
                        extra={"bug_spec": {"target": it["id"], "criteria": [c["criterion"]]}},
                    )
                    if qid:
                        raised.append(qid)
                else:
                    direct_bugs.append(c["criterion"])
            if direct_bugs:
                follow.append(FollowUp("bug_reporter", f"Bug draft: {case_title}"[:200],
                                       {"target": it["id"], "criteria": direct_bugs}))

            if it["verdict"] == "passed":
                fresh = [c["criterion"] for c in it["criteria"] if c["verdict"] == "passed" and not c["kb_refs"]
                         and c["method"] == "llm"]
                if fresh:
                    verified.append(f"- {case_title}: " + "; ".join(fresh[:4]))
                if it["agent"] in ("functional", "api") and it.get("case") and not it.get("suite_id"):
                    promotable.append(it["id"])

            for obs in (it.get("observations") or []):
                qid = learned.propose("new", obs["title"], obs["text"], task_id=ctx.task.id, item_id=it["id"],
                                      env=env, evidence=obs.get("evidence", []),
                                      dedupe_key=obs.get("key") or "")
                if qid:
                    raised.append(qid)

        if verified:
            qid = learned.propose(
                "new", f"Verified behaviour on {env}: {ctx.task.title}"[:180],
                "Checked on the running application and passed review:\n" + "\n".join(verified[:15]),
                task_id=ctx.task.id, env=env,
                jira_keys=[ctx.task.source_ref] if ctx.task.source == "jira" else [],
                dedupe_key=f"kb:verified:{ctx.task.id}")
            if qid:
                raised.append(qid)

        if promotable:
            qid = approvals.ask(
                "promote_script", "curator", f"Add {len(promotable)} passing case(s) to the regression suite?",
                f"From {ctx.task.id} ({ctx.task.title}). Suite cases are re-run by regression runs and schedules.",
                ["Add them all", "Skip"], task_id=ctx.task.id, payload={"items": promotable},
                dedupe_key=f"suite:{ctx.task.id}")
            raised.append(qid)

        raised += learned.check_stale()
        ref = ctx.evidence.json("curation", {"cards": raised, "bug_drafts": [f.spec for f in follow],
                                             "verified": verified, "promotable": promotable})
        ctx.evidence.record("run curated", "passed", [ref], f"{len(raised)} card(s), {len(follow)} bug draft(s)",
                            method="deterministic")
        return AgentResult(verdict="passed", summary=f"{len(raised)} card(s) for you, {len(follow)} bug draft(s)",
                           follow_ups=follow, data={"cards": raised})
