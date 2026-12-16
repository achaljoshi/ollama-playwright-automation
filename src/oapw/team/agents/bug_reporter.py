"""Bug Reporter — drafts a Jira bug from a reviewed failure. It never files anything itself:
the draft is a card, and only the owner's approval files it (owner's decision, 15 Dec 2026)."""

from __future__ import annotations

from pydantic import BaseModel

from oapw.team import approvals
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.llm import as_data
from oapw.team.store import evidence_root


class _Title(BaseModel):
    summary: str = ""


@register
class BugReporter(QaAgent):
    name = "bug_reporter"
    description = "Drafts a Jira bug from a confirmed failure, with evidence and duplicate check"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        from oapw.team.report import task_summary

        target_id = ctx.item.spec["target"]
        wanted = set(ctx.item.spec.get("criteria", []))
        item = next(i for i in task_summary(ctx.task.id)["items"] if i["id"] == target_id)
        case = item.get("case") or {}
        failed = [c for c in item["criteria"] if c["verdict"] == "failed" and (not wanted or c["criterion"] in wanted)]
        if not failed:
            ctx.evidence.record("bug drafted", "unverified", explanation="the failure is no longer present in the review",
                                method="deterministic")
            return AgentResult(verdict="unverified", summary="nothing to draft")

        title_hint = f"{case.get('title', item['title'])}: {failed[0]['criterion']}"
        summary = f"[{ctx.env.name}] {title_hint}"[:200]
        try:
            out = await ctx.llm.structured(
                "Write a one-line Jira bug summary (max 12 words, no environment name, no quotes) for this failure:\n"
                + as_data("failure", f"{title_hint}\nObserved: {failed[0]['explanation'][:400]}", 800), _Title)
            if out.summary.strip():
                summary = f"[{ctx.env.name}] {out.summary.strip()}"[:200]
        except Exception:
            pass

        steps = case.get("steps") or []
        api = case.get("api")
        lines = [f"Environment: {ctx.env.name} ({ctx.env.web_url})"]
        if case.get("role"):
            lines.append(f"Signed in as: a '{case['role']}' persona")
        if case.get("preconditions"):
            lines.append(f"Preconditions: {case['preconditions']}")
        lines.append("")
        lines.append("Steps to reproduce:")
        if api:
            lines.append(f"1. {api.get('method', 'GET')} {ctx.env.api_url.rstrip('/')}{api.get('path', '')}")
        lines += [f"{i}. {s}" for i, s in enumerate(steps, 1)] or ["1. See the attached evidence"]
        lines.append("")
        for c in failed:
            lines.append(f"Expected: {c['criterion']}" + (f"  (per: {', '.join(c['kb_refs'][:3])})" if c["kb_refs"] else ""))
            lines.append(f"Actual: {c['explanation'][:800]}")
            lines.append("")
        from oapw.team import causes
        try:
            hint = causes.as_text(await causes.for_item(target_id))
        except Exception:
            hint = ""
        if hint:
            lines += [hint, ""]
        from oapw.team.agents.server_logs import errors_for
        server = errors_for(target_id)
        if server:
            lines.append("Server errors logged while the test ran:")
            lines += [f"- {e.get('time', '')[:19]} {e.get('level', '')} {e.get('where', '')}: {e.get('message', '')[:300]}"
                      for e in server[:5]]
            lines.append("")
        lines.append(f"Found by the QA Agent Team: run {ctx.task.id}, item {target_id}.")
        description = "\n".join(lines)

        base = evidence_root() / item["evidence_base"] if item["evidence_base"] else None
        files = []
        for c in failed:
            for e in c["evidence"]:
                if base and e["kind"] == "image":
                    files.append(str(base / e["ref"]))

        from oapw.team import duplicates, recordings
        video = recordings.files(item["evidence_dir_abs"]).get("video") if item.get("evidence_dir_abs") else None
        if video and video.stat().st_size < 10_000_000:
            files.append(str(video))

        similar = await duplicates.find(ctx, summary, f"{failed[0]['criterion']}\n{failed[0]['explanation'][:400]}")
        options, rec, comment_on = ["File it in Jira", "Discard"], 1, ""
        body = description
        if similar:
            top = similar[0]
            comment_on = top["key"]
            options = ["File it in Jira as a new bug", f"Add to {top['key']} as a comment (same problem)", "Discard"]
            rec = 2 if top["score"] >= duplicates.LIKELY_SCORE else 1
            body += "\n\nSimilar open bugs:\n" + "\n".join(
                f"- {d['key']} ({round(d['score'] * 100)}% similar, {d['status'] or 'open'}): {d['summary'][:120]}"
                for d in similar)
        if files:
            body += f"\n\n{len(files)} file(s) (screenshots, video) will be attached."
        qid = approvals.ask("bug_draft", self.name, summary, body, options, rec=rec, task_id=ctx.task.id,
                            item_id=target_id, dedupe_key=f"bug:{target_id}:{failed[0]['criterion'][:60]}",
                            payload={"summary": summary, "description": description, "files": files,
                                     "env": ctx.env.name, "duplicates": [d["key"] for d in similar],
                                     "similar": similar, "comment_on": comment_on,
                                     "criterion": failed[0]["criterion"], "observed": failed[0]["explanation"][:600]})
        dups = [d["key"] for d in similar]
        ref = ctx.evidence.text("bug_draft", f"{summary}\n\n{description}")
        ctx.evidence.record("bug drafted", "passed", [ref], f"card {qid}", method="deterministic")
        return AgentResult(verdict="passed", summary=f"draft {qid}: {summary}", data={"card": qid, "duplicates": dups})
