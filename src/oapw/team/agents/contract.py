"""Contract — the API answers as its OpenAPI spec says.

The environment's spec URL is set on Setup (Environments → OpenAPI URL). The agent:

  1. reads the spec (signed in when needed) and compares its endpoint list with the last run: added
     or removed endpoints become a knowledge-base proposal, so the KB only changes with approval;
  2. calls every GET operation it can (no unknown required parameters; examples in the spec are
     used for the rest), through the environment policy;
  3. checks that each status code is documented and that a JSON answer matches the response schema.

Everything is checked by code; no model is involved.
"""

from __future__ import annotations

import hashlib
import json
import time

from oapw.knowledge import learned
from oapw.project import current
from oapw.team import openapi
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import capture_auth, sign_in_if_possible
from oapw.team.store import team_dir

MAX_OPS = 25


def _seen_path(env: str):
    d = team_dir() / "openapi"
    d.mkdir(exist_ok=True)
    return d / f"{env}.json"


@register
class Contract(QaAgent):
    name = "contract"
    description = "Checks the API against its OpenAPI spec: documented status codes, response schemas, endpoint changes"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        env = project.environments.get(ctx.env.name) if project else None
        spec_url = env.openapi_url if env else ""
        if not spec_url:
            ctx.evidence.record("OpenAPI spec available", "unverified", method="deterministic",
                                explanation=f"no OpenAPI URL for {ctx.env.name} (Setup → Environments)")
            return AgentResult(verdict="unverified", summary="no OpenAPI URL set")

        capture_auth(ctx)
        await sign_in_if_possible(ctx)
        headers = {"accept": "application/json, application/yaml, text/yaml, */*"}
        if ctx.extra.get("authorization"):
            headers["authorization"] = ctx.extra["authorization"]
        if not ctx.policy.enforce("GET", spec_url).allowed:
            ctx.evidence.record("OpenAPI spec available", "unverified", method="deterministic",
                                explanation="the policy refused the spec URL")
            return AgentResult(verdict="unverified", summary="spec URL refused")
        from oapw.team.agents.common import policy_request
        from oapw.team.policy import PolicyViolation
        try:
            spec_status, text, _final = await policy_request(ctx, "GET", spec_url, headers, timeout=30000)
        except PolicyViolation as exc:
            ctx.evidence.record("OpenAPI spec available", "unverified", method="deterministic",
                                explanation=f"the policy refused a redirect from the spec URL: {exc}")
            return AgentResult(verdict="unverified", summary="spec redirect refused")
        try:
            spec = openapi.load(text)
        except Exception as exc:
            ref = ctx.evidence.http("GET", spec_url, spec_status, None, text[:2000])
            ctx.evidence.record("OpenAPI spec available", "failed", [ref], f"HTTP {spec_status}: {exc}", method="deterministic")
            return AgentResult(verdict="failed", summary="spec could not be read")
        endpoints = openapi.summary(spec)
        spec_ref = ctx.evidence.json("spec_endpoints", endpoints)
        ctx.evidence.record("OpenAPI spec available", "passed", [spec_ref], f"{len(endpoints)} operations", method="deterministic")
        self._drift(ctx, endpoints, spec.get("info", {}).get("version", ""))

        server, prefix = openapi.base_path(spec)
        base = (ctx.env.api_url or ctx.env.web_url).rstrip("/")
        from urllib.parse import urlparse
        if server and urlparse(server).hostname in ctx.env.hosts:
            base = server
        skipped = []
        checked = 0
        for op in openapi.operations(spec):
            if op["method"] != "GET" or op["deprecated"]:
                continue
            filled = openapi.fill(spec, op)
            if filled is None:
                skipped.append(f"{op['method']} {op['path']}")
                continue
            if checked >= MAX_OPS:
                skipped.append(f"{op['method']} {op['path']} (limit)")
                continue
            path, query = filled
            url = base + prefix + path + (f"?{query}" if query else "")
            if not ctx.policy.enforce("GET", url).allowed:
                continue
            checked += 1
            start = time.monotonic()
            try:
                status, body, _final = await policy_request(ctx, "GET", url, dict(headers))
            except Exception as exc:
                ref = ctx.evidence.text("call_error", f"GET {url}: {type(exc).__name__}: {exc}")
                ctx.evidence.record(f"GET {op['path']} answers", "failed", [ref], f"{type(exc).__name__}: {exc}",
                                    method="deterministic")
                continue
            ref = ctx.evidence.http("GET", url, status, None, body[:6000], (time.monotonic() - start) * 1000)
            ok = openapi.documented(op["responses"], status)
            ctx.evidence.record(f"GET {op['path']}: status {status} is documented", "passed" if ok else "failed", [ref],
                                "documented" if ok else f"the spec lists {', '.join(map(str, op['responses'])) or 'no responses'}",
                                method="deterministic")
            schema = openapi.response_schema(spec, op["responses"], status) if 200 <= status < 300 else None
            if schema:
                try:
                    data = json.loads(body)
                except ValueError:
                    ctx.evidence.record(f"GET {op['path']}: answer matches the schema", "failed", [ref],
                                        "the answer is not JSON", method="deterministic")
                    continue
                problems = openapi.validate(spec, schema, data)
                ctx.evidence.record(f"GET {op['path']}: answer matches the schema", "failed" if problems else "passed",
                                    [ref], "; ".join(problems[:5]) or "matches", method="deterministic")
        if skipped:
            ctx.evidence.note(f"not called (required parameters without examples in the spec, or the limit): "
                              f"{', '.join(skipped[:20])}")
        return AgentResult(verdict=ctx.evidence.overall,
                           summary=f"{checked} GET operation(s) checked against the spec; {len(skipped)} skipped")

    def _drift(self, ctx: AgentContext, endpoints: list[str], version: str) -> None:
        path = _seen_path(ctx.env.name)
        try:
            before = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        except ValueError:
            before = None
        path.write_text(json.dumps({"endpoints": endpoints, "version": version}), encoding="utf-8")
        old = set(before["endpoints"]) if before else set()
        added, removed = sorted(set(endpoints) - old), sorted(old - set(endpoints))
        if before is not None and not added and not removed:
            return
        digest = hashlib.blake2b("\n".join(endpoints).encode(), digest_size=6).hexdigest()
        if before is None:
            title = f"API endpoints on {ctx.env.name}" + (f" (spec {version})" if version else "")
            text = "The API offers these operations:\n" + "\n".join(f"- {e}" for e in endpoints[:200])
        else:
            title = f"API changed on {ctx.env.name}: {len(added)} added, {len(removed)} removed"
            text = "\n".join([*(f"- added: {e}" for e in added[:80]), *(f"- removed: {e}" for e in removed[:80])])
            ctx.evidence.note(title)
        learned.propose("new", title, text, agent=self.name, task_id=ctx.task.id, item_id=ctx.item.id,
                        env=ctx.env.name, dedupe_key=f"openapi:{ctx.env.name}:{digest}")
