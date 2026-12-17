"""Test Data — creates the data a run needs through the application's API, and removes it afterwards.

Recipes are defined on the Test data page: a list of API calls for setup (e.g. create a customer, then
a job for it) and for teardown (delete them). ``{{run}}`` is a unique name for this run
(``qa-T12-4f9c``) so test data is easy to recognise; values saved from a response (``id`` →
``{{customer_id}}``) can be used by the following calls and by the tests themselves, which see them
as preconditions.

Every call goes through the environment policy: on a read-mostly environment the writes are refused
and recorded, never sent. Teardown runs once the run's tests have finished, even if they failed.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from typing import Any

from oapw.project import current
from oapw.team import board
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import capture_auth, sign_in_if_possible

_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def render(text: str, values: dict[str, str]) -> str:
    """Fill {{name}} placeholders; an unknown name is left as it is (and reported)."""
    return _VAR.sub(lambda m: str(values.get(m.group(1), m.group(0))), text or "")


def pick(data: Any, path: str) -> Any:
    cur = data
    for part in path.split("."):
        if isinstance(cur, list):
            cur = cur[int(part)] if part.isdigit() and int(part) < len(cur) else (cur[0] if cur else None)
            if not part.isdigit() and isinstance(cur, dict):
                cur = cur.get(part)
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def setup_vars(task_id: str) -> dict[str, str]:
    """Values the run's setup created (for tests and for teardown)."""
    for it in board.list_items(task_id):
        if it.agent_type == "test_data" and it.spec.get("phase") == "setup" and it.stage == "done":
            return dict((it.result.get("data") or {}).get("vars", {}))
    return {}


def describe(values: dict[str, str]) -> str:
    shown = {k: v for k, v in values.items() if k != "run"}
    if not values:
        return ""
    return f"Test data created for this run (name tag '{values.get('run', '')}')" + (
        ": " + ", ".join(f"{k} = {v}" for k, v in shown.items()) if shown else "")


@register
class TestData(QaAgent):
    __test__ = False
    name = "test_data"
    description = "Creates a run's test data through the API before testing, and removes it afterwards"
    needs_browser = True        # to sign in and reuse the app's own session for the API calls
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        phase = ctx.item.spec.get("phase", "setup")
        names = ctx.item.spec.get("recipes", [])
        recipes = [r for r in (project.recipe(n) for n in names) if r] if project else []
        if not recipes:
            ctx.evidence.record(f"test data {phase}", "unverified", method="deterministic",
                                explanation="none of the requested recipes exist (Test data page)")
            return AgentResult(verdict="unverified", summary="no recipes")

        values: dict[str, str] = setup_vars(ctx.task.id) if phase == "teardown" else {}
        values.setdefault("run", f"qa-{ctx.task.id}-{secrets.token_hex(2)}")
        capture_auth(ctx)
        await sign_in_if_possible(ctx)
        done: list[str] = []

        for recipe in recipes:
            requests = recipe.teardown if phase == "teardown" else recipe.setup
            for n, req in enumerate(requests, 1):
                label = f"[{recipe.name}] {phase} {n}: {req.method.upper()} {render(req.path, values)}"
                base = ctx.env.url(req.service) if req.service else ctx.env.api_url
                if not base:
                    ctx.evidence.record(label, "unverified", method="deterministic",
                                        explanation=f"no API service '{req.service or 'main'}' in {ctx.env.name}")
                    continue
                url = base.rstrip("/") + "/" + render(req.path, values).lstrip("/")
                missing = sorted(set(_VAR.findall(req.path + req.body)) - set(values))
                if missing:
                    ctx.evidence.record(label, "unverified", method="deterministic",
                                        explanation=f"no value for {', '.join(missing)} (an earlier call did not save it)")
                    continue
                decision = ctx.policy.enforce(req.method, url)
                if not decision.allowed:
                    ref = ctx.evidence.text("refused", f"{req.method} {url}\n{decision.reason}")
                    ctx.evidence.record(label, "unverified", [ref], f"not sent: {decision.reason}", method="deterministic")
                    continue
                body: Any = None
                if req.body.strip():
                    try:
                        body = json.loads(render(req.body, values))
                    except ValueError as exc:
                        ctx.evidence.record(label, "failed", method="deterministic",
                                            explanation=f"the body is not valid JSON after filling in values: {exc}")
                        continue
                headers = {"accept": "application/json"}
                if ctx.extra.get("authorization"):
                    headers["authorization"] = ctx.extra["authorization"]
                start = time.monotonic()
                from oapw.team.agents.common import policy_request
                from oapw.team.policy import PolicyViolation
                try:
                    status, text, _final = await policy_request(ctx, req.method.upper(), url, headers, body,
                                                                timeout=30000)
                except PolicyViolation as exc:
                    ref = ctx.evidence.text("refused", f"{req.method} {url}\n{exc}")
                    ctx.evidence.record(label, "unverified", [ref], f"not sent: {exc}", method="deterministic")
                    continue
                ref = ctx.evidence.http(req.method, url, status, body, text, (time.monotonic() - start) * 1000)
                ok = 200 <= status < 300 or (phase == "teardown" and status == 404)
                saved = []
                if ok and req.save:
                    try:
                        data = json.loads(text) if text else None
                    except ValueError:
                        data = None
                    for var, path in req.save.items():
                        value = pick(data, path) if data is not None else None
                        if value is None:
                            ok = False
                            saved.append(f"{var}: nothing at '{path}'")
                        else:
                            values[var] = str(value)
                            saved.append(f"{var} = {value}")
                ctx.evidence.record(label, "passed" if ok else "failed", [ref], f"HTTP {status}"
                                    + (f"; saved {', '.join(saved)}" if saved else ""), method="deterministic")
                if ok:
                    done.append(label)

        ctx.evidence.json("values", values)
        verdict = ctx.evidence.overall
        return AgentResult(verdict=verdict, summary=f"{phase}: {len(done)} call(s) done" + (
            f"; {describe(values)}" if phase == "setup" else ""), data={"vars": values, "done": done})
