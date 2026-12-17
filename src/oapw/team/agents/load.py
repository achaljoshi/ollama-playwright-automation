"""Light load check — a few simultaneous users on the key pages and the API reads, for a short time.

Opt-in per environment (Setup → Environments → "Allow light load checks"), because test environments
are shared. Defaults: 5 users for 30 seconds (at most 20 users and 120 seconds), GET requests only,
each URL checked against the environment policy first, signed in with the environment's test user.

Per URL: error rate under 1 %, and the 95th-percentile response time under 2 seconds — or, once you
have approved a baseline, under 1.5 × that baseline. The first run offers its numbers as the baseline.
"""

from __future__ import annotations

import asyncio
import statistics
import time

import httpx

from oapw.project import current
from oapw.team import approvals
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import capture_auth, page_urls, sign_in_if_possible
from oapw.team.appliers import baseline

DEFAULT_USERS, DEFAULT_SECONDS = 5, 30
MAX_USERS, MAX_SECONDS = 20, 120
P95_BUDGET_MS = 2000
REGRESSION_FACTOR = 1.5
MAX_ERROR_RATE = 0.01


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    if len(values) < 20:
        return max(values)
    return statistics.quantiles(values, n=20)[18]


@register
class LightLoad(QaAgent):
    name = "load"
    description = "A few simultaneous users on key pages and API reads: error rate and p95 response time"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        env = project.environments.get(ctx.env.name) if project else None
        if env is None or not env.allow_load:
            ctx.evidence.record("load checks allowed here", "unverified", method="deterministic",
                                explanation=f"{ctx.env.name} does not allow load checks (Setup → Environments)")
            return AgentResult(verdict="unverified", summary="not allowed on this environment")
        users = max(1, min(int(ctx.item.spec.get("users") or DEFAULT_USERS), MAX_USERS))
        seconds = max(5, min(int(ctx.item.spec.get("seconds") or DEFAULT_SECONDS), MAX_SECONDS))
        capture_auth(ctx)
        await sign_in_if_possible(ctx)
        urls = [u for _, u in page_urls(ctx)]
        from oapw.team import suite
        for c in suite.list_cases(include_quarantined=False):
            api = c.case.get("api") or {}
            if api.get("path") and api.get("method", "GET").upper() == "GET" and "{" not in api["path"] and ctx.env.api_url:
                urls.append(ctx.env.api_url.rstrip("/") + "/" + api["path"].lstrip("/"))
        urls = [u for u in dict.fromkeys(urls) if ctx.policy.enforce("GET", u).allowed][:15]
        cookies = {c["name"]: c["value"] for c in await ctx.browser_context.cookies()}  # type: ignore[union-attr]
        headers = {"authorization": ctx.extra["authorization"]} if ctx.extra.get("authorization") else {}
        if cookies:
            headers["cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        timings: dict[str, list[float]] = {u: [] for u in urls}
        errors: dict[str, int] = {u: 0 for u in urls}
        stop_at = time.monotonic() + seconds

        async def user(n: int, client: httpx.AsyncClient) -> None:
            from oapw.team.policy import PolicyViolation, fetch
            i = n
            while time.monotonic() < stop_at:
                url = urls[i % len(urls)]
                i += 1
                start = time.monotonic()
                try:
                    r = await fetch(client, "GET", url, policy=ctx.policy, headers=headers)
                    timings[url].append((time.monotonic() - start) * 1000)
                    if r.status_code >= 400:
                        errors[url] += 1
                except (httpx.HTTPError, PolicyViolation):
                    errors[url] += 1

        async with httpx.AsyncClient(timeout=30) as client:
            await asyncio.gather(*(user(n, client) for n in range(users)))
        summary = {}
        proposals = {}
        for url in urls:
            n = len(timings[url]) + (errors[url] if not timings[url] else 0)
            rate = errors[url] / max(1, n)
            p = round(p95(timings[url]))
            summary[url] = {"requests": n, "errors": errors[url], "error_rate": round(rate, 4), "p95_ms": p,
                            "median_ms": round(statistics.median(timings[url])) if timings[url] else 0}
            key = url.split("://", 1)[-1].split("/", 1)[-1] or "/"
            base = baseline("load", ctx.env.name, key)
            budget = base["p95_ms"] * REGRESSION_FACTOR if base else P95_BUDGET_MS
            ctx.evidence.record(f"{key}: under {users} users, fewer than 1% errors", "passed" if rate < MAX_ERROR_RATE else "failed",
                                explanation=f"{errors[url]} error(s) in {n} request(s)", method="deterministic")
            ctx.evidence.record(f"{key}: p95 under {round(budget)} ms", "passed" if p <= budget else "failed",
                                explanation=f"p95 {p} ms" + (f" (baseline {base['p95_ms']} ms)" if base else ""),
                                method="deterministic")
            if base is None and n:
                proposals[key] = {"p95_ms": p}
        ref = ctx.evidence.json("load", {"users": users, "seconds": seconds, "urls": summary})
        for crit in ctx.evidence.criteria:
            crit.evidence.append(ref)
        if proposals:
            for key, value in proposals.items():
                approvals.ask("baseline", self.name, f"Load baseline for {key} on {ctx.env.name}",
                              f"Under {users} users for {seconds}s: p95 {value['p95_ms']} ms. Use it as the baseline?",
                              ["Use as the baseline", "Reject"], task_id=ctx.task.id, item_id=ctx.item.id,
                              payload={"kind": "load", "env": ctx.env.name, "key": key, "value": value},
                              dedupe_key=f"baseline:load:{ctx.env.name}:{key}")
        total = sum(v["requests"] for v in summary.values())
        return AgentResult(verdict=ctx.evidence.overall, summary=f"{users} users × {seconds}s: {total} requests on {len(urls)} URL(s)")
