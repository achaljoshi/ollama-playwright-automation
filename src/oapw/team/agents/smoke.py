"""Smoke — is the environment healthy enough to test? Plain checks, no model.

Every configured service is probed; the main web app, the main API and (when personas exist) the
login decide the verdict. A failed Smoke check holds the rest of the task as an environment issue,
so a down environment is never reported as a pile of bugs.
"""

from __future__ import annotations

import time

from oapw.project import current
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import LoginError, fresh_session, secret_for, sign_in, snapshot

API_HEALTH_PATHS = ("", "/health", "/healthz", "/api/health")


async def _probe_api(ctx: AgentContext, url: str) -> tuple[bool, list[str], str]:
    refs: list[str] = []
    last = "unreachable"
    for path in API_HEALTH_PATHS:
        target = url.rstrip("/") + path
        if not ctx.policy.enforce("GET", target).allowed:
            return False, refs, "blocked by policy"
        start = time.monotonic()
        try:
            resp = await ctx.browser_context.request.get(target, timeout=15000, max_redirects=3)  # type: ignore[union-attr]
        except Exception as exc:
            last = f"{type(exc).__name__}: {str(exc)[:120]}"
            continue
        ms = (time.monotonic() - start) * 1000
        body = (await resp.text())[:2000]
        refs.append(ctx.evidence.http("GET", target, resp.status, None, body, ms))
        if resp.status < 500:
            return True, refs, f"GET {path or '/'} answered {resp.status} in {ms:.0f} ms"
        last = f"GET {path or '/'} answered {resp.status}"
    if not refs:
        refs.append(ctx.evidence.text("api_unreachable", f"{url}: {last}"))
    return False, refs, last


async def _probe_web(ctx: AgentContext, key: str, url: str) -> tuple[bool, list[str], str]:
    page = ctx.page
    assert page is not None
    start = time.monotonic()
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
    except Exception as exc:
        ref = ctx.evidence.text(f"{key}_unreachable", f"{url}: {type(exc).__name__}: {exc}")
        return False, [ref], f"{type(exc).__name__}: {str(exc)[:120]}"
    ms = (time.monotonic() - start) * 1000
    status = resp.status if resp else 0
    refs, text = await snapshot(ctx, key)
    ok = bool(resp) and status < 400 and bool(text.strip())
    why = f"HTTP {status} in {ms:.0f} ms" + ("" if text.strip() else ", empty page")
    return ok, refs, why


@register
class Smoke(QaAgent):
    name = "smoke"
    description = "Environment health gate: every service answers, the main app loads, login works"
    needs_browser = True
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        wanted = ctx.item.spec.get("services") or list(ctx.env.services)
        decisive = {ctx.env.web_key, ctx.env.api_key}
        down: list[str] = []
        decisive_down: list[str] = []

        for key in wanted:
            url = ctx.env.services.get(key)
            if not url:
                continue
            is_api = key.endswith("api") or key == ctx.env.api_key
            ok, refs, why = await (_probe_api(ctx, url) if is_api else _probe_web(ctx, key, url))
            ctx.evidence.record(f"{key} is up ({url})", "passed" if ok else "failed", refs, why,
                                method="deterministic", expected="up", actual="up" if ok else "down")
            if not ok:
                down.append(key)
                if key in decisive:
                    decisive_down.append(key)

        project = current()
        personas = project.personas_for(ctx.env.name) if project else []
        if ctx.item.spec.get("login") and personas and not decisive_down:
            signed_in = 0
            for persona in personas:
                label = f"test user '{persona.name}' ({persona.role or 'no role'}) can sign in"
                password = secret_for(project, persona)
                if not password:
                    ctx.evidence.record(label, "unverified", explanation="no password stored (Users & roles)",
                                        method="deterministic")
                    continue
                await fresh_session(ctx)
                assert ctx.page is not None and project is not None
                try:
                    await sign_in(ctx.page, ctx.env, persona, password, project.login)
                    refs, _ = await snapshot(ctx, f"signed_in_{persona.name}")
                    ctx.evidence.record(label, "passed", refs, f"landed on {ctx.page.url}", method="deterministic",
                                        expected="signed in", actual="signed in")
                    signed_in += 1
                except LoginError as exc:
                    shot = await ctx.evidence.screenshot(ctx.page, f"login_failed_{persona.name}")
                    ctx.evidence.record(label, "failed", [shot], str(exc), method="deterministic",
                                        expected="signed in", actual="sign-in failed")
            if signed_in == 0 and any(secret_for(project, p) for p in personas):
                decisive_down.append("login")          # nobody can sign in: signed-in testing is pointless
            await fresh_session(ctx)
        elif ctx.item.spec.get("login") and not personas:
            ctx.evidence.record("a persona can sign in", "unverified",
                                explanation=f"no persona configured for {ctx.env.name}: tests run signed out",
                                method="deterministic")

        if decisive_down:
            return AgentResult(verdict="failed", summary=f"environment not usable: {', '.join(decisive_down)} down",
                               data={"down": down})
        if down:
            # Non-decisive services are down: testing may proceed, but the verdict
            # must match the evidence (a failed criterion), so this is unverified,
            # not a declared pass over a failed check.
            return AgentResult(verdict="unverified",
                               summary=f"{len(wanted) - len(down)}/{len(wanted)} services up; also down: {', '.join(down)}",
                               data={"down": down})
        return AgentResult(verdict="passed", summary=f"{len(wanted)}/{len(wanted)} services up",
                           data={"down": down})
