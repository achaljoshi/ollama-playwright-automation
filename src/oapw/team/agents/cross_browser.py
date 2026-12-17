"""Cross-browser — re-runs a functional case on Firefox and WebKit (Safari's engine).

Each engine gets its own browser, with the same environment policy installed on its context.
An engine that is not installed is reported as unverified with the command to install it.
"""

from __future__ import annotations

from playwright.async_api import async_playwright

from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import LoginError, judge, login, snapshot
from oapw.team.agents.functional import _goal
from oapw.team.agents.models import TestCase

ENGINES = ("firefox", "webkit")


@register
class CrossBrowser(QaAgent):
    name = "cross_browser"
    description = "Re-runs functional cases on Firefox and WebKit"

    async def run(self, ctx: AgentContext) -> AgentResult:
        from oapw.team import case_data
        case, need = case_data.prepare(ctx, TestCase.model_validate(ctx.item.spec["case"]))
        criteria = case.criteria or [f"{case.title} can be completed"]
        if need:
            why = case_data.needs_note(need, ctx.env.name)
            for c in criteria:
                ctx.evidence.record(c, "unverified", explanation=why, method="deterministic")
            return AgentResult(verdict="unverified", summary=f"{case.id}: {why}")
        note = case_data.describe(case)
        if note:
            case.preconditions = (case.preconditions + "\n" if case.preconditions else "") + note
        engines = ctx.item.spec.get("engines") or list(ENGINES)
        from oapw.llm.base import ModelUnavailable
        from oapw.team.llm import legacy_stepping_ready
        ready, why_not = await legacy_stepping_ready()
        if not ready:
            raise ModelUnavailable(why_not)
        from oapw.agents.runner import AgentRunner
        from oapw.core.config import get_config

        async with async_playwright() as pw:
            for engine in engines:
                try:
                    browser = await getattr(pw, engine).launch(headless=get_config().browser_headless)
                except Exception:
                    for c in criteria:
                        ctx.evidence.record(f"[{engine}] {c}", "unverified", method="deterministic",
                                            explanation=f"{engine} is not installed: run `poetry run playwright install {engine}`")
                    continue
                try:
                    context = await browser.new_context()
                    await ctx.policy.install(context)
                    ctx.browser_context, ctx.page = context, await context.new_page()
                    try:
                        persona = await login(ctx, case.role, required=bool(case.role))
                    except LoginError as exc:
                        for c in criteria:
                            ctx.evidence.record(f"[{engine}] {c}", "unverified", explanation=f"could not sign in: {exc}",
                                                method="deterministic")
                        continue
                    if not persona:
                        await ctx.page.goto(ctx.env.web_url, wait_until="domcontentloaded")
                    run = await AgentRunner(max_steps=25, max_retries=1).run(_goal(case), ctx.page)
                    refs, text = await snapshot(ctx, f"{engine}_after_steps")
                    for c in criteria:
                        j = await judge(ctx, c, f"Browser: {engine}\nURL: {ctx.page.url}\nSteps: {len(run.steps_executed)} "
                                                f"({len(run.failed_steps)} failed)\n\nPage text:\n{text}", context=case.title)
                        ctx.evidence.record(f"[{engine}] {c}", j.verdict, refs, j.explanation)
                finally:
                    await browser.close()
        return AgentResult(verdict=ctx.evidence.overall, summary=f"{case.id} on {', '.join(engines)}")
