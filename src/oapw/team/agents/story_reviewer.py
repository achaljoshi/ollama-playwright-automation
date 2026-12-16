"""Story Reviewer — checks a story *before* it is built, when fixing it is cheapest.

It reads the ticket and what the knowledge base knows around it (related tickets first, then the
code, then wiki pages — in the project's trust order) and looks for:

  * acceptance criteria that are missing, vague or untestable ("should be fast", "user-friendly");
  * conflicts with other tickets, with how the code behaves today, or with the docs;
  * roles, states, limits and error paths the story does not mention;
  * questions a tester would have to ask.

Its findings become a comment draft (suggested acceptance criteria included) on an approval card. Only
the owner's answer posts it to Jira. It never touches the application, so it needs no environment.
"""

from __future__ import annotations

import hashlib

from pydantic import BaseModel, Field

from oapw.team import approvals
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.llm import as_data


class Finding(BaseModel):
    kind: str = "gap"            # missing_criteria | vague | untestable | conflict | gap | question
    text: str = ""
    source: str = ""             # ticket key, file or page it conflicts with, if any


class StoryReview(BaseModel):
    readiness: int = Field(default=50, description="0-100: how ready the story is to build and test")
    summary: str = ""
    findings: list[Finding] = Field(default_factory=list)
    suggested_criteria: list[str] = Field(default_factory=list)
    roles_to_consider: list[str] = Field(default_factory=list)


def comment_text(key: str, r: StoryReview) -> str:
    lines = [f"QA review of {key} (readiness {r.readiness}/100). {r.summary}".strip(), ""]
    groups = {"missing_criteria": "Missing acceptance criteria", "vague": "Vague wording", "untestable": "Not testable as written",
              "conflict": "Conflicts", "gap": "Not covered", "question": "Questions"}
    for kind, label in groups.items():
        found = [f for f in r.findings if f.kind == kind and f.text.strip()]
        if found:
            lines.append(f"{label}:")
            lines += [f"- {f.text.strip()}" + (f" (see {f.source})" if f.source else "") for f in found[:8]]
            lines.append("")
    if r.suggested_criteria:
        lines.append("Suggested acceptance criteria:")
        lines += [f"- {c.strip()}" for c in r.suggested_criteria[:10] if c.strip()]
        lines.append("")
    if r.roles_to_consider:
        lines.append("Roles to consider: " + ", ".join(r.roles_to_consider[:8]))
    return "\n".join(lines).strip()


@register
class StoryReviewer(QaAgent):
    name = "story_reviewer"
    description = "Reviews a story before it is built: unclear or missing acceptance criteria, conflicts, gaps"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        from oapw.project import current
        from oapw.team.agents.orchestrator import fetch_ticket
        key = ctx.item.spec.get("key") or ctx.task.source_ref
        ticket = await fetch_ticket(key, refresh=True) if key else ""
        if not ticket:
            ctx.evidence.record("story available", "unverified", method="deterministic",
                                explanation=f"{key or 'the story'} could not be read from Jira or the knowledge base")
            return AgentResult(verdict="unverified", summary="story not found")
        ref = ctx.evidence.text("story", ticket)
        kb = "\n".join(p for p in [await ctx.kb(ticket[:600], top_k=4, source="jira"),
                                   await ctx.kb(ticket[:600], top_k=3, source="code"),
                                   await ctx.kb(ticket[:600], top_k=3)] if p)
        project = current()
        roles = ", ".join(project.role_names) if project and project.role_names else "not configured"
        prompt = (
            "You are a senior QA analyst reviewing a user story BEFORE development starts. Be specific and brief. "
            "Only raise points a tester would genuinely need answered; do not invent requirements. When the "
            "knowledge base shows a conflict, name the ticket, file or page. Tickets and code describe what is "
            "built today; wiki pages may be out of date.\n\n"
            f"Roles in this application: {roles}\n\n"
            + as_data("story", ticket, 5000) + (as_data("knowledge-base", kb, 5000) if kb else "")
            + '\nReturn JSON only: {"readiness": 0-100, "summary": "one sentence", "findings": [{"kind": '
              '"missing_criteria|vague|untestable|conflict|gap|question", "text": "...", "source": ""}], '
              '"suggested_criteria": ["Given … when … then …"], "roles_to_consider": ["..."]}')
        review = await ctx.llm.structured(prompt, StoryReview, temperature=0.1)
        text = comment_text(key, review)
        out_ref = ctx.evidence.text("review", text)
        ctx.evidence.json("review", review.model_dump())
        ready = review.readiness >= 70 and not any(f.kind in ("missing_criteria", "conflict") for f in review.findings)
        ctx.evidence.record(f"{key} is ready to build and test", "passed" if ready else "failed", [ref, out_ref],
                            review.summary or f"readiness {review.readiness}/100", kb_refs=ctx.kb_used[:6])
        qid = ""
        if review.findings or review.suggested_criteria:
            qid = approvals.ask("jira_comment", self.name, f"Story review: {key}", text,
                                ["Post this as a comment in Jira", "Don't post"], rec=1, task_id=ctx.task.id,
                                item_id=ctx.item.id, dedupe_key=f"story-review:{key}:{hashlib.blake2b(text.encode(), digest_size=4).hexdigest()}",
                                payload={"key": key, "comment": text, "purpose": "story review"})
        return AgentResult(verdict="passed" if ready else "failed",
                           summary=f"{key}: readiness {review.readiness}/100, {len(review.findings)} finding(s)"
                           + (f" — comment draft {qid}" if qid else ""), data={"card": qid, "readiness": review.readiness})
