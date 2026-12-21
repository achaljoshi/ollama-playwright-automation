"""Page-level quality agents: accessibility, performance, visual regression, passive security.

They visit the project's key pages (home + Setup → Key pages, or the work item's urls), signed in
when a persona exists. Every check is deterministic; baselines for performance and visual are only
used once the owner has approved them (a "baseline" card), so a bad first run never becomes the norm.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from oapw.team import approvals
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import page_urls, sign_in_if_possible, snapshot
from oapw.team.appliers import baseline
from oapw.team.store import team_dir


async def _open(ctx: AgentContext, url: str) -> tuple[bool, str]:
    try:
        resp = await ctx.page.goto(url, wait_until="load", timeout=30000)  # type: ignore[union-attr]
        try:
            await ctx.page.wait_for_load_state("networkidle", timeout=10000)  # type: ignore[union-attr]
        except Exception:
            pass
        status = resp.status if resp else 0
        return status < 400, f"HTTP {status}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"


# ── Accessibility ─────────────────────────────────────────────────────────────

@register
class Accessibility(QaAgent):
    name = "accessibility"
    description = "axe-core audit of key pages: no critical or serious WCAG violations"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        from oapw.verification.accessibility import AccessibilityChecker
        await sign_in_if_possible(ctx)
        checker = AccessibilityChecker()
        for label, url in page_urls(ctx):
            ok, why = await _open(ctx, url)
            if not ok:
                ref = ctx.evidence.text(f"{label}_unreachable", f"{url}: {why}")
                ctx.evidence.record(f"{label}: no critical or serious accessibility violations", "unverified", [ref],
                                    f"page did not load ({why})", method="deterministic")
                continue
            try:
                report = await checker.check(ctx.page)  # type: ignore[arg-type]
            except Exception as exc:
                ctx.evidence.record(f"{label}: no critical or serious accessibility violations", "unverified",
                                    explanation=f"axe-core could not run: {str(exc)[:200]}", method="deterministic")
                continue
            data = [{"id": v.id, "impact": v.impact, "description": v.description, "help": v.help_url,
                     "nodes": v.nodes_affected, "targets": v.target_selectors} for v in report.violations]
            refs = [ctx.evidence.json(f"axe_{label}", data), (await snapshot(ctx, f"a11y_{label}"))[0][0]]
            # Issue #16: pass/fail on WCAG level tags (2.0/2.1/2.2 A+AA),
            # not axe impact labels; incomplete checks are unverified.
            failures = report.wcag_failures()
            if failures:
                status, why = "failed", "; ".join(
                    f"{v.impact} {v.id} ({v.nodes_affected} elements)" for v in failures[:6])
            elif report.incomplete:
                status, why = "unverified", (
                    f"{len(report.incomplete)} check(s) incomplete "
                    f"(e.g. {report.incomplete[0].id}); no WCAG-tagged violations found")
            else:
                status, why = "passed", "no WCAG A/AA violations"
            ctx.evidence.record(
                f"{label}: no WCAG A/AA accessibility violations", status, refs, why,
                method="deterministic")
        return AgentResult(verdict=ctx.evidence.overall, summary=f"{len(page_urls(ctx))} page(s) audited")


# ── Performance ───────────────────────────────────────────────────────────────

BUDGET_MS = {"ttfb_ms": 1800, "fcp_ms": 3000, "lcp_ms": 4000}
REGRESSION_FACTOR = 1.3


@register
class Performance(QaAgent):
    name = "performance"
    description = "Web vitals per key page against absolute budgets and the approved baseline"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        from oapw.verification.performance import PerformanceCapture
        await sign_in_if_possible(ctx)
        capture = PerformanceCapture()
        proposals: dict[str, dict] = {}
        for label, url in page_urls(ctx):
            ok, why = await _open(ctx, url)
            if not ok:
                ctx.evidence.record(f"{label}: within performance budget", "unverified",
                                    explanation=f"page did not load ({why})", method="deterministic")
                continue
            m = await capture.capture_median(ctx.page)  # type: ignore[arg-type]
            values = {"ttfb_ms": round(m.ttfb_ms), "fcp_ms": round(m.fcp_ms),
                      "lcp_ms": round(m.lcp_ms) if m.lcp_ms is not None else None,
                      "dom_complete_ms": round(m.dom_complete_ms),
                      "cls": round(m.cls_score, 3) if m.cls_score is not None else None}
            ref = ctx.evidence.json(f"vitals_{label}", values)
            over = [f"{k} {values[k]} > {limit}" for k, limit in BUDGET_MS.items() if values[k] and values[k] > limit]
            unmeasured = [k for k in BUDGET_MS if values[k] is None]
            status = "failed" if over else ("unverified" if unmeasured else "passed")
            ctx.evidence.record(f"{label}: within performance budget", status, [ref],
                                "; ".join(over)
                                or (f"unmeasured: {', '.join(unmeasured)}" if unmeasured else "")
                                or ", ".join(f"{k}={v}" for k, v in values.items()),
                                method="deterministic")
            base = baseline("performance", ctx.env.name, label)
            if base is None:
                proposals[label] = values
                continue
            slower = [f"{k} {values[k]} vs baseline {base[k]}" for k in BUDGET_MS
                      if base.get(k) and values[k] > base[k] * REGRESSION_FACTOR]
            ctx.evidence.record(f"{label}: no regression against the approved baseline", "failed" if slower else "passed",
                                [ref], "; ".join(slower) or f"within {int((REGRESSION_FACTOR - 1) * 100)}% of baseline",
                                method="deterministic")
        for label, values in proposals.items():
            approvals.ask("baseline", self.name, f"Performance baseline for '{label}' on {ctx.env.name}?",
                          "No approved baseline yet. Measured now:\n" + json.dumps(values, indent=1)
                          + "\n\nApprove to compare future runs against these numbers.",
                          ["Use as the baseline", "Reject"], task_id=ctx.task.id, item_id=ctx.item.id,
                          payload={"kind": "performance", "env": ctx.env.name, "key": label, "value": values},
                          dedupe_key=f"baseline:performance:{ctx.env.name}:{label}")
        return AgentResult(verdict=ctx.evidence.overall,
                           summary=f"{len(page_urls(ctx))} page(s) measured" + (f"; {len(proposals)} baseline(s) proposed" if proposals else ""))


# ── Visual regression ─────────────────────────────────────────────────────────

VISUAL_THRESHOLD = 0.02


@register
class Visual(QaAgent):
    name = "visual"
    description = "Pixel diff of key pages against owner-approved baselines"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        from oapw.verification.visual import _compute_diff
        await sign_in_if_possible(ctx)
        base_dir = team_dir() / "baselines" / ctx.env.name
        cand_dir = team_dir() / "baselines" / "candidates" / ctx.env.name
        base_dir.mkdir(parents=True, exist_ok=True)
        cand_dir.mkdir(parents=True, exist_ok=True)
        for label, url in page_urls(ctx):
            ok, why = await _open(ctx, url)
            name = re.sub(r"[^a-zA-Z0-9]+", "_", label).strip("_") or "page"
            if not ok:
                ctx.evidence.record(f"{label}: looks like the approved baseline", "unverified",
                                    explanation=f"page did not load ({why})", method="deterministic")
                continue
            await ctx.page.wait_for_timeout(800)  # type: ignore[union-attr]  # let animations settle
            current = cand_dir / f"{name}.png"
            await ctx.page.screenshot(path=str(current), full_page=True)  # type: ignore[union-attr]
            cur_ref = ctx.evidence.add_file(current, "shots")
            approved = base_dir / f"{name}.png"
            if not approved.exists():
                approvals.ask("baseline", self.name, f"Visual baseline for '{label}' on {ctx.env.name}?",
                              f"No approved screenshot yet for {url}. Approve this one as the baseline "
                              f"(see the run's evidence: {cur_ref}).",
                              ["Use as the baseline", "Reject"], task_id=ctx.task.id, item_id=ctx.item.id,
                              payload={"kind": "visual", "env": ctx.env.name, "key": label,
                                       "candidate_path": str(current), "baseline_path": str(approved)},
                              dedupe_key=f"baseline:visual:{ctx.env.name}:{label}:{int(time.time() // 86400)}")
                ctx.evidence.record(f"{label}: looks like the approved baseline", "unverified", [cur_ref],
                                    "no approved baseline yet: proposed this screenshot", method="deterministic")
                continue
            ratio, diff_path = _compute_diff(approved, current, name, cand_dir)
            refs = [cur_ref, ctx.evidence.add_file(approved, "baseline")]
            if diff_path and Path(diff_path).exists():
                refs.append(ctx.evidence.add_file(Path(diff_path), "diff"))
            ctx.evidence.record(f"{label}: looks like the approved baseline",
                                "passed" if ratio <= VISUAL_THRESHOLD else "failed", refs,
                                f"{ratio:.2%} of pixels changed (threshold {VISUAL_THRESHOLD:.0%})",
                                method="deterministic")
        return AgentResult(verdict=ctx.evidence.overall, summary=f"{len(page_urls(ctx))} page(s) compared")


# ── Passive security ──────────────────────────────────────────────────────────

_LEAK = re.compile(r"(Traceback \(most recent call last\)|at [A-Z][\w.]+\.[\w<>]+\(|System\.[A-Z]\w+Exception|"
                   r"java\.lang\.\w+Exception|SQLSTATE|ORA-\d{5}|stack trace|Microsoft\.AspNetCore)", re.I)
_SESSION_COOKIE = re.compile(r"sess|auth|token|jwt|sid|identity", re.I)


@register
class Security(QaAgent):
    name = "security"
    description = "Passive security checks: headers, cookies, mixed content, error leakage, CORS, unauthenticated API"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        page, bc = ctx.page, ctx.browser_context
        assert page is not None and bc is not None
        insecure: list[str] = []
        page.on("request", lambda r: insecure.append(r.url)
                if ctx.env.web_url.startswith("https://") and r.url.startswith("http://") else None)
        resp = await page.goto(ctx.env.web_url, wait_until="load")
        headers = {k.lower(): v for k, v in (resp.headers if resp else {}).items()}
        href = ctx.evidence.json("web_headers", headers)
        https = ctx.env.web_url.startswith("https://")
        checks = [
            ("HTTPS is enforced with HSTS", (not https) or "strict-transport-security" in headers, "missing Strict-Transport-Security"),
            ("X-Content-Type-Options is nosniff", headers.get("x-content-type-options", "").lower() == "nosniff", "missing or wrong"),
            ("clickjacking protection (X-Frame-Options or CSP frame-ancestors)",
             "x-frame-options" in headers or "frame-ancestors" in headers.get("content-security-policy", ""), "neither header set"),
            ("a Content-Security-Policy is set", "content-security-policy" in headers, "no CSP header"),
            ("server software version is not disclosed",
             not re.search(r"\d+\.\d+", headers.get("server", "") + headers.get("x-powered-by", "")),
             f"server: {headers.get('server', '')} {headers.get('x-powered-by', '')}".strip()),
        ]
        for name, ok, why in checks:
            ctx.evidence.record(name, "passed" if ok else "failed", [href], "ok" if ok else why, method="deterministic")

        await sign_in_if_possible(ctx)
        cookies = await bc.cookies()
        weak = [f"{c['name']} ({', '.join(x for x, bad in (('not Secure', https and not c.get('secure')), ('not HttpOnly', not c.get('httpOnly')), ('SameSite=None', c.get('sameSite') == 'None')) if bad)})"
                for c in cookies if _SESSION_COOKIE.search(c["name"])
                and ((https and not c.get("secure")) or not c.get("httpOnly") or c.get("sameSite") == "None")]
        cref = ctx.evidence.json("cookies", [{k: c.get(k) for k in ("name", "domain", "secure", "httpOnly", "sameSite")} for c in cookies])
        ctx.evidence.record("session cookies are Secure, HttpOnly and SameSite", "failed" if weak else "passed", [cref],
                            "; ".join(weak) or f"{len(cookies)} cookie(s) checked", method="deterministic")
        ctx.evidence.record("no insecure (http) resources on https pages", "failed" if insecure else "passed", [href],
                            "; ".join(insecure[:5]) or "none", method="deterministic")

        api = ctx.env.api_url or ctx.env.web_url
        probe = api.rstrip("/") + "/qa-agent-team-probe-does-not-exist-404"
        if ctx.policy.enforce("GET", probe).allowed:
            r = await bc.request.get(probe, timeout=15000)
            body = await r.text()
            ref = ctx.evidence.http("GET", probe, r.status, None, body[:3000])
            leak = _LEAK.search(body)
            ctx.evidence.record("error responses do not leak stack traces or internals", "failed" if leak else "passed",
                                [ref], f"found '{leak.group(0)}'" if leak else f"HTTP {r.status}, no internals",
                                method="deterministic")
            r2 = await bc.request.get(api, headers={"Origin": "https://evil.example"}, timeout=15000)
            acao = r2.headers.get("access-control-allow-origin", "")
            creds = r2.headers.get("access-control-allow-credentials", "").lower() == "true"
            ref2 = ctx.evidence.http("GET", api, r2.status, {"Origin": "https://evil.example"}, json.dumps(dict(r2.headers)))
            bad = acao == "https://evil.example" or (acao == "*" and creds)
            ctx.evidence.record("CORS does not trust arbitrary origins", "failed" if bad else "passed", [ref2],
                                f"Access-Control-Allow-Origin: {acao or '(none)'}" + (" with credentials" if creds else ""),
                                method="deterministic")

        # Endpoints that tests needed a role for must refuse anonymous callers.
        from oapw.team import board
        paths = sorted({i.spec["case"]["api"]["path"] for i in board.list_items() if i.agent_type == "api"
                        and (i.spec.get("case") or {}).get("role") and (i.spec["case"].get("api") or {}).get("method", "GET") == "GET"
                        and not re.search(r"\{|/:|<\w", i.spec["case"]["api"]["path"])})[:8]   # only concrete paths
        if paths and ctx.env.api_url:
            import httpx
            async with httpx.AsyncClient(timeout=15) as anon:
                for path in paths:
                    url = ctx.env.api_url.rstrip("/") + "/" + path.lstrip("/")
                    if not ctx.policy.enforce("GET", url).allowed:
                        continue
                    anon_resp = await anon.get(url)
                    code = anon_resp.status_code
                    ref = ctx.evidence.http("GET", url, code, None, anon_resp.text[:1500])
                    ok = code in (401, 403) or (300 <= code < 400)
                    ctx.evidence.record(f"{path} refuses anonymous callers", "passed" if ok else "failed", [ref],
                                        f"anonymous GET answered {code}", method="deterministic")
        return AgentResult(verdict=ctx.evidence.overall, summary=f"{len(ctx.evidence.criteria)} passive checks")
