"""Exploratory — a time-boxed charter session that hunts for anomalies instead of checking a script.

The model picks each next action from the visible elements (a tour, guided by the charter and the
KB); plain code watches for what matters and records it as deterministic criteria:

  * server errors (5xx) from the application's own hosts
  * uncaught JavaScript errors
  * pages that answer 4xx when navigated to
  * slow navigations (over SLOW_MS)

It may not submit data (no write permission), so exploring is safe on shared environments. The
pages it visits become a screen-map observation the Curator offers for the knowledge base.
"""

from __future__ import annotations

import time
from typing import Literal

from pydantic import BaseModel

from oapw.agents.models import Step, StepAction
from oapw.core.dom import get_dom_context
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import sign_in_if_possible
from oapw.team.llm import as_data

SLOW_MS = 5000
MAX_ACTIONS = 12


class _Next(BaseModel):
    action: Literal["click", "fill", "navigate", "back", "stop"] = "stop"
    target: str = ""
    value: str = ""
    reason: str = ""


_PROMPT = """You are an exploratory tester on a time-boxed charter.

Charter: {charter}
{kb}
Pages visited so far: {visited}
Current page: {url}
Visible interactive elements:
{dom}

Pick ONE next action that explores something not yet visited and relevant to the charter.
Prefer menus, tabs, filters, details views, edge inputs (empty, very long, special characters).
Never log out, delete, or submit payments. Use "stop" when the charter is covered.

Return JSON only: {{"action": "click|fill|navigate|back|stop", "target": "element description", "value": "", "reason": "..."}}"""


@register
class Exploratory(QaAgent):
    name = "exploratory"
    description = "Charter-driven exploration: finds server errors, JS errors, broken pages, slow pages"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        page = ctx.page
        assert page is not None
        charter = ctx.item.spec.get("charter") or ctx.task.title
        budget = int(ctx.item.spec.get("max_actions") or MAX_ACTIONS)
        hosts = ctx.env.hosts
        server_errors: list[str] = []
        js_errors: list[str] = []
        broken: list[str] = []
        slow: list[str] = []
        visited: dict[str, str] = {}

        def on_response(resp) -> None:
            try:
                host = resp.url.split("/")[2].split(":")[0]
                if host in hosts and resp.status >= 500:
                    server_errors.append(f"{resp.status} {resp.request.method} {resp.url}")
                if resp.request.is_navigation_request() and 400 <= resp.status < 500 and host in hosts:
                    broken.append(f"{resp.status} {resp.url}")
            except Exception:
                pass

        page.on("response", on_response)
        page.on("pageerror", lambda exc: js_errors.append(str(exc)[:300]))

        persona = await sign_in_if_possible(ctx)
        if not persona:
            await page.goto(ctx.env.web_url, wait_until="domcontentloaded")
        kb = await ctx.kb(charter, top_k=3)
        from oapw.agents.executor import Executor
        executor = Executor(rag=None)
        shots: list[str] = []
        actions: list[str] = []

        for n in range(budget):
            visited.setdefault(page.url.split("#")[0], await page.title())
            dom = await get_dom_context(page, max_elements=40)
            try:
                nxt = await ctx.llm.structured(_PROMPT.format(
                    charter=charter, kb=f"What the KB says:\n{kb}\n" if kb else "", visited=", ".join(list(visited)[-10:]),
                    url=page.url, dom=as_data("page-elements", dom, 4000)), _Next, temperature=0.3)
            except Exception as exc:
                ctx.evidence.note(f"stopped: the model could not choose an action ({exc})")
                break
            if nxt.action == "stop":
                actions.append(f"{n + 1}. stop — {nxt.reason}")
                break
            start = time.monotonic()
            try:
                if nxt.action == "back":
                    await page.go_back(wait_until="domcontentloaded")
                elif nxt.action == "navigate" and nxt.value.startswith("/"):
                    await page.goto(ctx.env.web_url.rstrip("/") + nxt.value, wait_until="domcontentloaded")
                else:
                    action = StepAction.FILL if nxt.action == "fill" else StepAction.CLICK
                    await executor._dispatch(Step(action=action, target=nxt.target, value=nxt.value or None,
                                                  description=nxt.reason), page)
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                ms = (time.monotonic() - start) * 1000
                if ms > SLOW_MS:
                    slow.append(f"{ms:.0f} ms after '{nxt.action} {nxt.target}' → {page.url}")
                actions.append(f"{n + 1}. {nxt.action} {nxt.target} {nxt.value}".rstrip() + f"  ({ms:.0f} ms) — {nxt.reason}")
            except Exception as exc:
                actions.append(f"{n + 1}. {nxt.action} {nxt.target}: could not do it ({str(exc)[:120]})")
            if (server_errors or js_errors or broken) and len(shots) < 6:
                shots.append(await ctx.evidence.screenshot(page, f"anomaly_{n + 1}"))
        visited.setdefault(page.url.split("#")[0], await page.title())
        if not shots:
            shots.append(await ctx.evidence.screenshot(page, "end_of_session"))

        log_ref = ctx.evidence.text("session", "Charter: " + charter + "\n\nActions:\n" + "\n".join(actions)
                                    + "\n\nPages:\n" + "\n".join(f"{u}  —  {t}" for u, t in visited.items()))
        findings = ctx.evidence.text("anomalies", "\n".join(
            [f"SERVER ERROR {x}" for x in server_errors] + [f"JS ERROR {x}" for x in js_errors]
            + [f"BROKEN {x}" for x in broken] + [f"SLOW {x}" for x in slow]) or "none")
        refs = [log_ref, findings, *shots[:2]]
        for name, found in (("no server errors (5xx)", server_errors), ("no uncaught JavaScript errors", js_errors),
                            ("no broken pages (4xx on navigation)", broken),
                            (f"every navigation under {SLOW_MS // 1000} s", slow)):
            ctx.evidence.record(name, "failed" if found else "passed", refs,
                                "; ".join(found[:5]) if found else f"none in {len(actions)} actions",
                                method="deterministic")
        observation = {
            "key": f"screenmap:{ctx.env.name}:{charter[:60]}",
            "title": f"Screen map ({ctx.env.name}): {charter[:80]}",
            "text": "Pages reached while exploring:\n" + "\n".join(f"- {t or '(untitled)'}: {u}" for u, t in visited.items()),
            "evidence": [log_ref],
        }
        verdict = ctx.evidence.overall
        return AgentResult(verdict=verdict, summary=f"{len(actions)} actions, {len(visited)} pages, "
                           f"{len(server_errors) + len(js_errors) + len(broken) + len(slow)} anomalies",
                           data={"observations": [observation] if len(visited) > 1 else [],
                                 "persona": persona})
