"""Access — role-based access testing: does each role see and reach what it should, and nothing more?

For every role that has a test user in the environment (Users & roles), in a clean session:
  1. it can sign in (and lands where expected, if a landing path is set);
  2. every "can access" entry is reachable (a path) or visible in its menu (a label);
  3. every "cannot access" entry is refused: redirect, 401/403/404, back to the login form, or a
     denial message — or, for a label, not shown.

Discovery mode (no access matrix yet, or asked for): it records each role's visible menu and the
pages it can actually open, then signs in as each role again and tries the pages that only *other*
roles were shown. A page hidden from a role's menu but still reachable is a classic access-control
gap and fails the check. The learned map goes to the owner as a "role_map" card; approving it writes
the access matrix into the project, so later runs test against it.
"""

from __future__ import annotations

from urllib.parse import urljoin, urlparse

from oapw.project import Role, current
from oapw.team import approvals
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import LoginError, fresh_session, pick_persona, secret_for, sign_in

MAX_CRAWL = 15
MAX_CROSS = 10

_NAV_JS = """() => {
  const roots = document.querySelectorAll('nav, [role=navigation], header, aside, [class*=menu i], [class*=sidebar i], [class*=nav i]');
  const seen = new Set(), out = [];
  const visible = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  for (const root of roots) for (const el of root.querySelectorAll('a, button, [role=menuitem], [role=tab]')) {
    const text = (el.innerText || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ').slice(0, 60);
    const href = el.getAttribute('href') || '';
    const key = text + '|' + href;
    if (!text || seen.has(key) || !visible(el)) continue;
    seen.add(key); out.push({ text, href });
  }
  return out.slice(0, 80);
}"""


def _path(url: str) -> str:
    return (urlparse(url).path or "/").rstrip("/") or "/"


async def _password_field_visible(page) -> bool:
    try:
        return bool(await page.locator("input[type=password]:visible").count())
    except Exception:
        return False


async def _open(ctx: AgentContext, target: str, denied_texts: list[str]) -> dict:
    """Open a path; describe whether it was allowed or refused."""
    page = ctx.page
    url = target if target.startswith("http") else urljoin(ctx.env.web_url.rstrip("/") + "/", target.lstrip("/"))
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=20000)  # type: ignore[union-attr]
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)  # type: ignore[union-attr]
        except Exception:
            pass
    except Exception as exc:
        return {"url": url, "state": "error", "why": f"{type(exc).__name__}: {str(exc)[:100]}"}
    status = resp.status if resp else 0
    text = ""
    try:
        text = (await page.inner_text("body", timeout=5000))[:4000].lower()  # type: ignore[union-attr]
    except Exception:
        pass
    final = page.url  # type: ignore[union-attr]
    reasons = []
    if status in (401, 403, 404):
        reasons.append(f"HTTP {status}")
    if _path(final) != _path(url):
        reasons.append(f"redirected to {_path(final)}")
    if await _password_field_visible(page):
        reasons.append("sent to the login form")
    hit = next((t for t in denied_texts if t and t.lower() in text), "")
    if hit:
        reasons.append(f"page says '{hit}'")
    if status >= 500:
        return {"url": url, "state": "error", "why": f"HTTP {status}", "final": final}
    return {"url": url, "final": final, "status": status,
            "state": "denied" if reasons else "allowed", "why": "; ".join(reasons) or f"HTTP {status}, page shown"}


def _label_visible(nav: list[dict], label: str) -> bool:
    lab = label.strip().lower()
    return any(lab == n["text"].lower() or lab in n["text"].lower() for n in nav)


@register
class Access(QaAgent):
    name = "access"
    description = "Role-based access: each role signs in, reaches what it should, is refused the rest; learns each role's menu"
    needs_browser = True

    async def _sign_in(self, ctx: AgentContext, project, role: Role) -> bool:
        persona = pick_persona(project, ctx.env.name, role.name)
        label = f"[{role.name}] can sign in"
        if persona is None:
            ctx.evidence.record(label, "unverified", method="deterministic",
                                explanation=f"no test user for role '{role.name}' in {ctx.env.name} (Users & roles)")
            return False
        password = secret_for(project, persona)
        if not password:
            ctx.evidence.record(label, "unverified", method="deterministic",
                                explanation=f"user '{persona.name}' has no password stored (Users & roles)")
            return False
        await fresh_session(ctx)
        try:
            landing = await sign_in(ctx.page, ctx.env, persona, password, project.login)
        except LoginError as exc:
            shot = await ctx.evidence.screenshot(ctx.page, f"{role.name}_login_failed")  # type: ignore[arg-type]
            ctx.evidence.record(label, "failed", [shot], str(exc), method="deterministic")
            return False
        shot = await ctx.evidence.screenshot(ctx.page, f"{role.name}_signed_in")  # type: ignore[arg-type]
        ctx.evidence.record(label, "passed", [shot], f"as '{persona.name}', landed on {_path(landing)}", method="deterministic")
        if role.landing_path:
            ok = _path(landing).startswith(_path(role.landing_path))
            ctx.evidence.record(f"[{role.name}] lands on {role.landing_path}", "passed" if ok else "failed", [shot],
                                f"landed on {_path(landing)}", method="deterministic")
        return True

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        if project is None:
            ctx.evidence.record("roles configured", "unverified", explanation="no active project", method="deterministic")
            return AgentResult(verdict="unverified", summary="no active project")
        roles = list(project.roles) or [Role(name=n) for n in project.role_names]
        if not roles:
            ctx.evidence.record("roles configured", "unverified", method="deterministic",
                                explanation="no roles or test users yet: add them on the Users & roles page")
            return AgentResult(verdict="unverified", summary="no roles configured")
        denied_texts = project.login.denied_texts
        discover = bool(ctx.item.spec.get("discover")) or not any(r.can_access or r.cannot_access for r in roles)
        maps: dict[str, dict] = {}

        for role in roles:
            if not await self._sign_in(ctx, project, role):
                continue
            nav = await ctx.page.evaluate(_NAV_JS)  # type: ignore[union-attr]
            nav_ref = ctx.evidence.json(f"menu_{role.name}", nav)
            for target in role.can_access:
                if target.startswith(("/", "http")):
                    r = await _open(ctx, target, denied_texts)
                    shot = await ctx.evidence.screenshot(ctx.page, f"{role.name}_can_{target}")  # type: ignore[arg-type]
                    verdict = {"allowed": "passed", "denied": "failed"}.get(r["state"], "unverified")
                    ctx.evidence.record(f"[{role.name}] can open {target}", verdict, [shot], r["why"], method="deterministic")
                else:
                    seen = _label_visible(nav, target)
                    ctx.evidence.record(f"[{role.name}] sees '{target}' in the menu", "passed" if seen else "failed", [nav_ref],
                                        "shown" if seen else "not in the visible menu", method="deterministic")
            for target in role.cannot_access:
                if target.startswith(("/", "http")):
                    r = await _open(ctx, target, denied_texts)
                    shot = await ctx.evidence.screenshot(ctx.page, f"{role.name}_cannot_{target}")  # type: ignore[arg-type]
                    verdict = {"denied": "passed", "allowed": "failed"}.get(r["state"], "unverified")
                    ctx.evidence.record(f"[{role.name}] is refused {target}", verdict, [shot],
                                        r["why"] if verdict != "failed" else f"OPENED: {r['why']}", method="deterministic")
                else:
                    seen = _label_visible(nav, target)
                    ctx.evidence.record(f"[{role.name}] does not see '{target}'", "failed" if seen else "passed", [nav_ref],
                                        "shown in the menu" if seen else "not shown", method="deterministic")

            if discover:
                base_host = urlparse(ctx.env.web_url).hostname
                links: list[tuple[str, str]] = []
                for n in nav:
                    href = n["href"]
                    if not href or href.startswith(("#", "javascript:", "mailto:")):
                        continue
                    full = urljoin(ctx.page.url, href)  # type: ignore[union-attr]
                    if urlparse(full).hostname == base_host and _path(full) not in {_path(x) for _, x in links}:
                        links.append((n["text"], full))
                pages = []
                for text, full in links[:MAX_CRAWL]:
                    r = await _open(ctx, full, denied_texts)
                    pages.append({"label": text, "path": _path(full), "state": r["state"], "why": r["why"]})
                maps[role.name] = {"menu": [n["text"] for n in nav][:40],
                                   "pages": [p["path"] for p in pages if p["state"] == "allowed"], "crawl": pages}
                ctx.evidence.json(f"reach_{role.name}", maps[role.name])

        if discover and len(maps) > 1:
            # Pages only other roles were shown: are they really closed to this role?
            for role in roles:
                if role.name not in maps or not await self._sign_in(ctx, project, role):
                    continue
                own = set(maps[role.name]["pages"])
                others = sorted({p for name, m in maps.items() if name != role.name for p in m["pages"]} - own)
                cannot = []
                for path in others[:MAX_CROSS]:
                    r = await _open(ctx, path, denied_texts)
                    shot = await ctx.evidence.screenshot(ctx.page, f"{role.name}_probe_{path}")  # type: ignore[arg-type]
                    if r["state"] == "denied":
                        cannot.append(path)
                        verdict, why = "passed", r["why"]
                    elif r["state"] == "allowed":
                        verdict, why = "failed", f"not in {role.name}'s menu, but it opens: {r['why']}"
                    else:
                        verdict, why = "unverified", r["why"]
                    ctx.evidence.record(f"[{role.name}] cannot open {path} (another role's page)", verdict, [shot], why,
                                        method="deterministic")
                maps[role.name]["cannot"] = cannot

        if maps:
            lines = []
            for name, m in maps.items():
                lines.append(f"{name}: menu {', '.join(m['menu'][:12]) or '—'}")
                lines.append(f"   can open: {', '.join(m['pages']) or '—'}")
                if m.get("cannot"):
                    lines.append(f"   refused: {', '.join(m['cannot'])}")
            approvals.ask("role_map", self.name, f"What each role can reach on {ctx.env.name}",
                          "Learned by signing in as each role:\n\n" + "\n".join(lines)
                          + "\n\nApprove to save this as the access matrix (Users & roles). Later runs then test against it.",
                          ["Use as the access matrix", "Reject"], task_id=ctx.task.id, item_id=ctx.item.id,
                          payload={"env": ctx.env.name, "roles": {n: {"can": m["pages"], "cannot": m.get("cannot", [])}
                                                                  for n, m in maps.items()}},
                          dedupe_key=f"rolemap:{ctx.env.name}:{ctx.task.id}")
        observations = [{
            "key": f"roles:{ctx.env.name}", "title": f"Role-based menus on {ctx.env.name}",
            "text": "\n".join(f"- {n}: {', '.join(m['menu'][:20])}" for n, m in maps.items()), "evidence": []}] if maps else []
        verdict = ctx.evidence.overall
        return AgentResult(verdict=verdict, summary=f"{len(roles)} role(s) checked" + (f"; {len(maps)} mapped" if maps else ""),
                           data={"observations": observations, "roles": list(maps)})
