"""Functional — runs one UI test case and judges each criterion from what is on screen.

Steps are executed by the KB-aware step agent (planner + self-healing executor) on a browser
context that carries the environment policy. Each criterion is then judged against a page snapshot
(screenshot + page text) and the KB's expected behaviour; low-confidence judgments are unverified.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from oapw.team import approvals
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import LoginError, judge, login, snapshot
from oapw.team.agents.models import TestCase


class HealedSteps(BaseModel):
    steps: list[str] = Field(default_factory=list)
    reason: str = ""


def _troubled(run) -> bool:
    return bool(run.failed_steps) or any(getattr(r, "attempt", 1) > 1 for r in run.steps_executed) \
        or run.status.value != "completed"


async def propose_healing(ctx: AgentContext, case: TestCase, run, log_lines: list[str], page_text: str) -> str:
    """A regression case whose steps no longer fit the screen: ask for updated steps (owner approves)."""
    from oapw.team.llm import as_data
    sid = ctx.item.spec.get("suite_id", "")
    if not sid or not case.steps or not _troubled(run):
        return ""
    prompt = (
        "A saved UI test needed retries or failed at some steps, probably because the screen changed. "
        "Rewrite its steps so they match the application as it is now, keeping exactly the same intent "
        "and the same checks. Use the labels that appear in the page text. Do not add new checks.\n\n"
        f"Test: {case.title}\n"
        + as_data("original-steps", "\n".join(f"{i}. {s}" for i, s in enumerate(case.steps, 1)), 1500)
        + as_data("what-happened", "\n".join(log_lines), 2500)
        + as_data("page-text-now", page_text, 2500)
        + '\nReturn JSON only: {"steps": ["..."], "reason": "what changed on screen"}')
    try:
        healed = await ctx.llm.structured(prompt, HealedSteps, intent="act")
    except Exception as exc:
        ctx.evidence.note(f"self-healing could not propose steps: {exc}")
        return ""
    steps = [s.strip() for s in healed.steps if s.strip()][:25]
    if not steps or [s.lower() for s in steps] == [s.lower() for s in case.steps]:
        return ""
    old = "\n".join(f"  {i}. {s}" for i, s in enumerate(case.steps, 1))
    new = "\n".join(f"  {i}. {s}" for i, s in enumerate(steps, 1))
    return approvals.ask(
        "heal_case", "functional", f"Update {sid}: {case.title}"[:200],
        f"This regression case struggled on {ctx.env.name} ({len(run.failed_steps)} failed step(s), "
        f"status {run.status.value}). The screen seems to have changed.\n\nWhy: {healed.reason[:300] or '—'}"
        f"\n\nSteps now:\n{old}\n\nProposed steps:\n{new}\n\nApprove to save the new steps; the checks stay the same.",
        ["Update the suite case", "Keep as is"], rec=1, task_id=ctx.task.id, item_id=ctx.item.id,
        payload={"suite_id": sid, "steps": steps, "old_steps": case.steps}, dedupe_key=f"heal:{sid}")


def _goal(case: TestCase) -> str:
    parts = [case.title]
    if case.preconditions:
        parts.append(f"Preconditions: {case.preconditions}")
    if case.steps:
        parts.append("Steps: " + " ; ".join(case.steps))
    return "\n".join(parts)


@register
class Functional(QaAgent):
    name = "functional"
    description = "Runs UI test cases in the browser and judges each acceptance criterion"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        from oapw.team import case_data
        case, need = case_data.prepare(ctx, TestCase.model_validate(ctx.item.spec["case"]))
        criteria = case.criteria or [f"{case.title} can be completed"]
        if need:
            why = case_data.needs_note(need, ctx.env.name)
            ref = ctx.evidence.text("test-data", why)
            for c in criteria:
                ctx.evidence.record(c, "unverified", [ref], why, method="deterministic")
            return AgentResult(verdict="unverified", summary=f"{case.id}: {why}")
        import datetime as _dt
        started = _dt.datetime.now().isoformat(timespec="seconds")
        from oapw.team.agents.testdata import describe, setup_vars
        for note in (describe(setup_vars(ctx.task.id)), case_data.describe(case)):
            if note:
                case.preconditions = (case.preconditions + "\n" if case.preconditions else "") + note
        xss_hits: list[int] = []
        if case_data.has_xss(case):                 # a payload that runs calls back here, on any page of the run
            try:
                await ctx.page.expose_function(case_data.XSS_BINDING, lambda: xss_hits.append(1))  # type: ignore[union-attr]
            except Exception:
                pass

        try:
            persona = await login(ctx, case.role, required=bool(case.role))
        except LoginError as exc:
            ref = ctx.evidence.text("login", str(exc))
            for c in criteria:
                ctx.evidence.record(c, "unverified", [ref], f"could not sign in: {exc}", method="deterministic")
            return AgentResult(verdict="unverified", summary=f"not run: {exc}")
        if not persona:
            await ctx.page.goto(ctx.env.web_url, wait_until="domcontentloaded")  # type: ignore[union-attr]

        from oapw.llm.base import ModelUnavailable
        from oapw.team.llm import legacy_stepping_ready
        ready, why_not = await legacy_stepping_ready()
        if not ready:
            raise ModelUnavailable(why_not)
        from oapw.agents.runner import AgentRunner
        runner = AgentRunner(max_steps=25, max_retries=1)
        run = await runner.run(_goal(case), ctx.page)  # type: ignore[arg-type]

        lines = []
        for r in run.steps_executed:
            mark = "ok " if r.success else "ERR"
            lines.append(f"{mark} {r.step.action.value:<8} {r.step.description or r.step.target or ''}"
                         + (f"  — {r.error}" if r.error else "")
                         + (f"  — observed: {r.extracted_value}" if getattr(r, "extracted_value", None) else ""))
            shot = getattr(r, "screenshot", None)
            if shot and Path(shot).exists():
                ctx.evidence.add_file(Path(shot), "shots")
        steps_ref = ctx.evidence.text("steps", f"Goal:\n{_goal(case)}\n\nStatus: {run.status.value}\n\n" + "\n".join(lines))
        refs, text = await snapshot(ctx, "after_steps")
        try:                                       # roles and names on screen: what automation locators use
            aria = await ctx.page.locator("body").aria_snapshot(timeout=5000)  # type: ignore[union-attr]
            ctx.evidence.text("aria_after_steps", f"URL: {ctx.page.url}\n\n{aria}")  # type: ignore[union-attr]
        except Exception:
            pass
        steps_summary = f"{len(run.steps_executed)} steps, {len(run.failed_steps)} failed, status {run.status.value}"
        if case_data.has_xss(case):
            try:
                flag = await ctx.page.evaluate(f"() => window.{case_data.XSS_FLAG} === 1")  # type: ignore[union-attr]
            except Exception:
                flag = False
            ran = bool(xss_hits) or bool(flag)
            ctx.evidence.record("the injected markup did not run script", "failed" if ran else "passed",
                                [*refs, steps_ref],
                                "the test payload ran script in the page (cross-site scripting)" if ran else
                                "the test payload was entered and its script never ran", method="deterministic")

        for criterion in criteria:
            before = len(ctx.kb_used)
            kb = await ctx.kb(criterion, top_k=3)
            # Judge against the whole run, not only the final snapshot
            # (issue #14): transient states (a toast that appeared and
            # dismissed, an intermediate page) live in the step transcript
            # and its per-step observations, not in the last page text.
            j = await judge(ctx, criterion,
                            f"URL: {ctx.page.url}\nSteps: {steps_summary}\n\nStep transcript:\n"  # type: ignore[union-attr]
                            + "\n".join(lines)
                            + f"\n\nFinal page text:\n{text}",
                            kb=kb, context=case.title)
            ctx.evidence.record(criterion, j.verdict, [*refs, steps_ref], j.explanation,
                                kb_refs=ctx.kb_used[before:] or ctx.kb_used[-3:])

        heal = await propose_healing(ctx, case, run, lines, text)
        if heal:
            ctx.evidence.note(f"self-healing: proposed updated steps as card {heal}")
        verdict = ctx.evidence.overall
        follow = []
        if case.email is not None:
            from oapw.team.agents.base import FollowUp
            follow.append(FollowUp("email_check", f"Email: {case.email.subject_contains or case.title}"[:200],
                                   {"case": case.model_dump(), "since": started, "source_item": ctx.item.id}))
        return AgentResult(verdict=verdict, summary=f"{case.id}: {verdict} ({steps_summary})",
                           data={"case": case.id, "persona": persona, "heal_card": heal}, follow_ups=follow)
