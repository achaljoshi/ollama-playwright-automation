"""API — contract checks for one API test case: status, required fields, latency, plus judged criteria.

Requests go through the browser context's request client, so a session cookie from signing in is
reused; the Authorization header the app itself sends is captured and reused too. The request
client does not pass through browser routing, so every call is checked against the policy first.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import LoginError, capture_auth, choose_persona, judge, login
from oapw.team.agents.models import ApiCheck, TestCase

PLACEHOLDER = re.compile(r"/:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)\}|<([A-Za-z_]\w*)>")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def fill_placeholders(path: str, values: dict[str, str]) -> tuple[str, list[str]]:
    """Route templates the model copied from code (``/:projectId``, ``{id}``, ``<id>``) filled from test data.

    Returns the path and the placeholder names nothing could fill: such a path must not be sent, because
    the answer (usually 404) would say nothing about the application.
    """
    known = {_norm(k): str(v) for k, v in values.items() if k != "run"}
    missing: list[str] = []

    def sub(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2) or m.group(3)
        value = known.get(_norm(name))
        if value is None:
            missing.append(name)
            return m.group(0)
        # Issue #18: values are data, not path syntax — a value containing
        # ../../admin must arrive percent-encoded, never as traversal.
        from urllib.parse import quote
        return ("/" if m.group(1) else "") + quote(value, safe="")

    return PLACEHOLDER.sub(sub, path), missing


def _has_path(data: Any, dotted: str) -> bool:
    cur = data[0] if isinstance(data, list) and data else data
    for part in dotted.split("."):
        if isinstance(cur, list):
            cur = cur[0] if cur else None
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


@register
class ApiTester(QaAgent):
    name = "api"
    description = "API contract tests: status codes, required fields, latency, auth, judged criteria"
    needs_browser = True   # for signing in and reusing the session

    async def _call(self, ctx: AgentContext, check: ApiCheck, url: str) -> tuple[int, str, float]:
        from oapw.team.agents.common import policy_request
        headers = {"accept": "application/json"}
        if ctx.extra.get("authorization"):
            headers["authorization"] = ctx.extra["authorization"]
        data = check.body if check.body is not None and check.method != "GET" else None
        start = time.monotonic()
        status, body, _final = await policy_request(ctx, check.method, url, headers, data)
        return status, body, (time.monotonic() - start) * 1000

    async def run(self, ctx: AgentContext) -> AgentResult:
        from oapw.team import case_data
        case, need = case_data.prepare(ctx, TestCase.model_validate(ctx.item.spec["case"]))
        if need:
            why = case_data.needs_note(need, ctx.env.name)
            ref = ctx.evidence.text("test-data", why)
            for c in case.criteria or [case.title]:
                ctx.evidence.record(c, "unverified", [ref], why, method="deterministic")
            return AgentResult(verdict="unverified", summary=f"{case.id}: {why}")
        check = case.api or ApiCheck()
        base = ctx.env.url(check.service) if check.service else ctx.env.api_url
        if not base:
            ctx.evidence.record(case.title, "unverified", explanation="no API service configured for this environment",
                                method="deterministic")
            return AgentResult(verdict="unverified", summary="no API service configured")
        from oapw.team.agents.testdata import setup_vars
        path, missing = fill_placeholders(check.path, {**setup_vars(ctx.task.id), **case_data.values(case)})
        if missing:
            why = (f"{check.path} needs a real value for {', '.join(missing)}: add it under Known test data "
                   f"(Test data page) or a recipe that creates one and saves it as {missing[0]}")
            ref = ctx.evidence.text("placeholders", f"{check.method} {check.path}\nnot sent: {why}")
            for c in case.criteria or [case.title]:
                ctx.evidence.record(c, "unverified", [ref], f"not sent: {why}", method="deterministic")
            return AgentResult(verdict="unverified", summary=f"{case.id}: not sent: {why}")
        check = check.model_copy(update={"path": path})
        url = base.rstrip("/") + "/" + path.lstrip("/")

        decision = ctx.policy.enforce(check.method, url)
        if not decision.allowed:
            ref = ctx.evidence.text("policy", f"{check.method} {url}\nrefused: {decision.reason}")
            for c in case.criteria or [case.title]:
                ctx.evidence.record(c, "unverified", [ref], f"not sent: {decision.reason}", method="deterministic")
            return AgentResult(verdict="unverified", summary=f"not sent: {decision.reason}")

        capture_auth(ctx)
        persona = ""
        try:
            if case.role:
                persona = await login(ctx, case.role, required=True)
            status, body, ms = await self._call(ctx, check, url)
            if status in (401, 403) and not set(check.expected_status) & {401, 403} \
                    and not persona and choose_persona(ctx) is not None:
                persona = await login(ctx)
                status, body, ms = await self._call(ctx, check, url)
        except LoginError as exc:
            ref = ctx.evidence.text("login", str(exc))
            for c in case.criteria or [case.title]:
                ctx.evidence.record(c, "unverified", [ref], f"could not sign in: {exc}", method="deterministic")
            return AgentResult(verdict="unverified", summary=f"not run: {exc}")
        except Exception as exc:
            from oapw.team.policy import PolicyViolation
            if not isinstance(exc, PolicyViolation):
                raise
            ref = ctx.evidence.text("policy", f"{check.method} {url}\nrefused: {exc}")
            for c in case.criteria or [case.title]:
                ctx.evidence.record(c, "unverified", [ref], f"not sent: {exc}", method="deterministic")
            return AgentResult(verdict="unverified", summary=f"not sent: {exc}")

        ref = ctx.evidence.http(check.method, url, status, check.body, body, ms)
        try:
            data = json.loads(body) if body else None
        except json.JSONDecodeError:
            data = None

        ok = status in check.expected_status
        ctx.evidence.record(f"{check.method} {check.path} returns {check.expected_status}", "passed" if ok else "failed",
                            [ref], f"got {status}", method="deterministic",
                            expected=str(check.expected_status), actual=str(status))
        for field in check.expect_fields:
            present = data is not None and _has_path(data, field)
            ctx.evidence.record(f"response has '{field}'", "passed" if present else "failed", [ref],
                                "present" if present else ("body is not JSON" if data is None else "missing"),
                                method="deterministic", expected="present",
                                actual="present" if present else "missing")
        if check.max_ms:
            fast = ms <= check.max_ms
            ctx.evidence.record(f"responds within {check.max_ms} ms", "passed" if fast else "failed", [ref],
                                f"{ms:.0f} ms", method="deterministic",
                                expected=f"<= {check.max_ms}", actual=f"{ms:.0f}")
        for criterion in case.criteria:
            before = len(ctx.kb_used)
            kb = await ctx.kb(criterion, top_k=3)
            j = await judge(ctx, criterion, f"{check.method} {check.path} -> HTTP {status} in {ms:.0f} ms\n\n{body[:4000]}",
                            kb=kb, context=case.title)
            ctx.evidence.record(criterion, j.verdict, [ref], j.explanation, kb_refs=ctx.kb_used[before:])

        verdict = ctx.evidence.overall
        return AgentResult(verdict=verdict, summary=f"{case.id}: {check.method} {check.path} → {status} ({verdict})",
                           data={"case": case.id, "status": status, "ms": round(ms), "persona": persona})
