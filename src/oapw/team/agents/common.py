"""Helpers shared by the testing agents: login, auth capture, page snapshots, criterion judgment."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

import oapw.prompts as prompts
from oapw.project import Persona, current, persona_secret
from oapw.team.agents.models import CriterionJudgment
from oapw.team.llm import as_data

if TYPE_CHECKING:
    from oapw.team.agents.base import AgentContext

_LOGIN_WORDS = re.compile(r"log ?in|sign ?in|continue|next|submit", re.I)
_USER_FIELD = (
    "input[type=email]:visible, input[autocomplete=username]:visible, input[name*=user i]:visible, "
    "input[name*=email i]:visible, input[id*=user i]:visible, input[id*=email i]:visible, "
    "input[type=text]:visible"
)
CONFIDENCE_FLOOR = 0.6   # below this a model verdict counts as unverified


class LoginError(RuntimeError):
    pass


async def policy_request(ctx: AgentContext, method: str, url: str, headers: dict[str, str] | None = None,
                         data: Any = None, timeout: int = 20000) -> tuple[int, str, str]:
    """A Playwright request-client call with every redirect hop re-checked against the policy.

    The request client does not pass through browser routing, so redirects are followed manually:
    each hop is policy-checked, and the Authorization header never rides to a different host.
    Returns (status, body text, final URL). Raises PolicyViolation when a hop is refused.
    """
    from oapw.team.policy import REDIRECT_STATUSES, PolicyViolation
    headers = dict(headers or {})
    current_method, current_url, current_data = method.upper(), url, data
    for hop in range(6):
        if isinstance(current_data, str):
            body = current_data
        elif isinstance(current_data, dict):
            import json as _json
            body = _json.dumps(current_data)
        else:
            body = ""
        if hop == 0:
            decision = ctx.policy.check(current_method, current_url, headers, body)
            if not decision.allowed:
                ctx.policy.enforce(current_method, current_url, headers, body)
                raise PolicyViolation(decision.reason)
        else:
            decision = ctx.policy.enforce(current_method, current_url, headers, body)
            if not decision.allowed:
                raise PolicyViolation(decision.reason)
        kwargs: dict[str, Any] = {"method": current_method, "headers": headers, "timeout": timeout,
                                  "max_redirects": 0}
        if current_data is not None and current_method != "GET":
            kwargs["data"] = current_data
        resp = await ctx.browser_context.request.fetch(current_url, **kwargs)  # type: ignore[union-attr]
        location = resp.headers.get("location", "")
        if resp.status not in REDIRECT_STATUSES or not location:
            return resp.status, await resp.text(), current_url
        next_url = urljoin(current_url, location)
        if (urlparse(next_url).hostname or "") != (urlparse(current_url).hostname or ""):
            headers = {k: v for k, v in headers.items() if k.lower() not in ("authorization", "cookie")}
        if resp.status == 303 and current_method != "HEAD":
            current_method = "GET"
        elif resp.status in (301, 302) and current_method == "POST":
            current_method = "GET"
        if current_method == "GET":
            current_data = None
        current_url = next_url
    raise PolicyViolation(f"too many redirects from {url}")


def _sign_in_origin_hosts(env, persona: Persona, login_cfg) -> set[str]:
    """Hosts a sign-in may legitimately be on when credentials are typed."""
    hosts = {h.lower() for h in (getattr(env, "hosts", None) or [])}
    for url in (getattr(env, "web_url", ""), getattr(env, "login_url", ""), getattr(env, "api_url", "")):
        host = urlparse(url or "").hostname
        if host:
            hosts.add(host.lower())
    for url in (getattr(env, "services", None) or {}).values():
        host = urlparse(url or "").hostname
        if host:
            hosts.add(host.lower())
    start_host = urlparse(login_start_url(env, persona, login_cfg)).hostname
    if start_host:
        hosts.add(start_host.lower())
    hosts |= {h.strip().lower() for h in (getattr(env, "login_hosts", None) or []) if h.strip()}
    hosts.add("login.microsoftonline.com")          # shared Microsoft sign-in host (tenant in path)
    return hosts


def assert_sign_in_origin(url: str, env, persona: Persona, login_cfg=None) -> None:
    """Refuse to type credentials anywhere but the environment or a pinned sign-in host."""
    host = (urlparse(url).hostname or "").lower()
    if host and host in _sign_in_origin_hosts(env, persona, login_cfg):
        return
    raise LoginError(f"sign-in reached an unexpected origin ({host or url}): "
                     "credentials were not typed. Pin the sign-in host in the project settings if it is yours.")


def choose_persona(ctx: AgentContext, role: str = "") -> Persona | None:
    project = current()
    if project is None:
        return None
    return pick_persona(project, ctx.env.name, role)


def secret_for(project, persona: Persona) -> str:
    """A persona's password from the keyring (one place, so tests can replace it)."""
    return persona_secret(project.slug, persona)


def pick_persona(project, env: str, role: str = "") -> Persona | None:
    """The persona for a role in an env (exact role, then persona name, then a role mentioned in the text)."""
    personas = project.personas_for(env)
    if role:
        r = role.lower()
        for p in personas:
            if r in (p.role.lower(), p.name.lower()):
                return p
        for p in personas:
            if p.role and p.role.lower() in r:
                return p
        return None
    return personas[0] if personas else None


def login_start_url(env, persona: Persona, login_cfg) -> str:
    """Where sign-in begins: the env's login URL, else the persona's service + login path, else the web app."""
    if env.login_url:
        return env.login_url
    base = env.url(persona.login_service) if persona.login_service else env.web_url
    path = (login_cfg.login_path if login_cfg else "") or ""
    return base.rstrip("/") + "/" + path.lstrip("/") if path else base


async def sign_in(page, env, persona: Persona, password: str, login_cfg=None) -> str:
    """Sign in on ``page``; returns the URL reached. Raises LoginError with a reason a person can act on.

    Works for common forms (one or two steps) and for unusual ones with selectors from Setup → Login.
    """
    cfg = login_cfg
    await page.goto(login_start_url(env, persona, cfg), wait_until="domcontentloaded")
    await _settle(page)
    assert_sign_in_origin(page.url, env, persona, cfg)

    pw_sel = (cfg.password_selector if cfg and cfg.password_selector else "input[type=password]") + ":visible"
    user_sel = (cfg.username_selector + ":visible") if cfg and cfg.username_selector else _USER_FIELD
    if not await page.locator(pw_sel).first.count():
        link = page.get_by_role("link", name=re.compile(r"log ?in|sign ?in", re.I)).first
        if await link.count():
            await link.click()
            await _settle(page)
            assert_sign_in_origin(page.url, env, persona, cfg)
    for _ in range(2):                       # one-step or two-step forms
        assert_sign_in_origin(page.url, env, persona, cfg)
        pw = page.locator(pw_sel).first
        user = page.locator(user_sel).first
        if await pw.count():
            if await user.count() and not await user.input_value():
                await user.fill(persona.username)
            assert_sign_in_origin(page.url, env, persona, cfg)
            await pw.fill(password)
            await _click_submit(page, cfg.submit_selector if cfg else "")
            break
        if await user.count():
            await user.fill(persona.username)
            await _click_submit(page, cfg.submit_selector if cfg else "")
            await _settle(page)
            continue
        raise LoginError(f"no login form found on {page.url}")

    await _wait_until_signed_in(page, pw_sel, persona.name)
    await _settle(page)
    if cfg and cfg.success_url_contains and cfg.success_url_contains not in page.url:
        raise LoginError(f"signed in, but the URL {page.url} does not contain '{cfg.success_url_contains}'")
    if cfg and cfg.success_text:
        try:
            await page.get_by_text(cfg.success_text, exact=False).first.wait_for(state="visible", timeout=10000)
        except Exception as exc:
            raise LoginError(f"signed in, but '{cfg.success_text}' is not visible") from exc
    return page.url


SIGN_IN_WAIT_S = 45    # sign-in through an identity provider, then the app loading, on a busy machine
_SIGN_IN_ERROR = re.compile(
    r"incorrect|invalid (user|email|password|credentials)|wrong password|not authori[sz]ed|account (is )?locked"
    r"|user does not exist|password attempts exceeded|verification code|one-time (pass)?code|authenticator", re.I)


async def _wait_until_signed_in(page, pw_sel: str, who: str) -> None:
    """Wait for the login form to go; fail at once if the page says why sign-in failed.

    Apps that sign in through Cognito, Auth0 or similar make several calls and then load, which on a
    machine also running the model can take far longer than a plain form post.
    """
    import asyncio
    for _ in range(SIGN_IN_WAIT_S * 2):
        if not await page.locator(pw_sel).count():
            return
        try:
            alerts = " ".join(await page.locator("[role=alert]:visible, .error:visible, .alert:visible").all_inner_texts())
        except Exception:
            alerts = ""
        said = _SIGN_IN_ERROR.search(alerts)
        if said:
            extra = " (an extra verification step)" if re.search(r"code|authenticator", said.group(0), re.I) else ""
            raise LoginError(f"'{who}' could not sign in{extra}: the page says \"{alerts.strip()[:160]}\"")
        await asyncio.sleep(0.5)
    raise LoginError(f"'{who}' stayed on the login form for {SIGN_IN_WAIT_S} s: wrong username/password, "
                     "or an extra step (MFA)")


async def _click_submit(page, selector: str = "") -> None:
    candidates = [page.locator(selector + ":visible").first] if selector else []
    for locator in (*candidates, page.locator("button[type=submit]:visible").first,
                    page.get_by_role("button", name=_LOGIN_WORDS).first):
        if await locator.count():
            await locator.click()
            return
    await page.keyboard.press("Enter")


async def _settle(page, ms: int = 15000) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=ms)
    except Exception:
        pass


async def login(ctx: AgentContext, role: str = "", required: bool = False) -> str:
    """Sign in with the project's persona for this env and role. Returns the persona name, or "".

    Works for common login forms, including two-step ones (user name, then password).
    The password comes from the OS keyring and is never written to evidence or the ledger.
    """
    persona = choose_persona(ctx, role)
    if persona is None:
        if required:
            raise LoginError(f"no persona configured for env '{ctx.env.name}'" + (f" and role '{role}'" if role else ""))
        return ""
    project = current()
    assert project is not None
    password = secret_for(project, persona)
    if not password:
        raise LoginError(f"persona '{persona.name}' has no password stored (Users & roles)")

    page = ctx.page
    assert page is not None
    try:
        await sign_in(page, ctx.env, persona, password, project.login)
    except LoginError as exc:
        shot = await ctx.evidence.screenshot(page, "login_failed")
        ctx.evidence.note(f"sign-in as {persona.name} failed: {exc} (see {shot})")
        raise
    ctx.evidence.note(f"signed in as persona '{persona.name}' ({persona.role or 'no role'})")
    ctx.extra["persona"] = persona.name
    ctx.extra["role"] = persona.role
    return persona.name


async def fresh_session(ctx: AgentContext) -> None:
    """Forget the current user (cookies and web storage) before signing in as someone else."""
    if ctx.browser_context is not None:
        await ctx.browser_context.clear_cookies()
    if ctx.page is not None:
        try:
            await ctx.page.evaluate("() => { try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} }")
        except Exception:
            pass


def capture_auth(ctx: AgentContext) -> None:
    """Remember the Authorization header the app itself sends to its own hosts (for API tests)."""
    if ctx.browser_context is None:
        return

    def _on_request(request) -> None:
        try:
            host = request.url.split("/")[2].split(":")[0]
            auth = request.headers.get("authorization")
            if auth and host in ctx.env.hosts:
                ctx.extra["authorization"] = auth
        except Exception:
            pass

    ctx.browser_context.on("request", _on_request)


def page_urls(ctx: AgentContext) -> list[tuple[str, str]]:
    """(label, url) of the pages the page-level agents check: spec urls, else home + key pages."""
    spec_urls = ctx.item.spec.get("urls") or []
    if spec_urls:
        return [(u, u) for u in spec_urls]
    base = ctx.env.web_url.rstrip("/")
    project = current()
    paths = project.key_pages if project else []
    out = [("home", ctx.env.web_url)]
    out += [(p, base + "/" + p.lstrip("/")) for p in paths if p.strip()]
    return out


async def sign_in_if_possible(ctx: AgentContext) -> str:
    """Sign in with any persona for the env; never fails the item (pages are then checked signed out)."""
    if not ctx.item.spec.get("login", True) or choose_persona(ctx, ctx.item.spec.get("role", "")) is None:
        return ""
    try:
        return await login(ctx, ctx.item.spec.get("role", ""))
    except LoginError as exc:
        ctx.evidence.note(f"checked signed out: {exc}")
        return ""


async def page_text(ctx: AgentContext, limit: int = 8000) -> str:
    try:
        return (await ctx.page.inner_text("body", timeout=5000))[:limit]  # type: ignore[union-attr]
    except Exception:
        return ""


async def snapshot(ctx: AgentContext, name: str) -> tuple[list[str], str]:
    """Screenshot + page-text file. Returns (evidence refs, the page text)."""
    shot = await ctx.evidence.screenshot(ctx.page, name)  # type: ignore[arg-type]
    text = await page_text(ctx)
    ref = ctx.evidence.text(name, f"URL: {ctx.page.url}\n\n{text}")  # type: ignore[union-attr]
    return [shot, ref], text


async def judge(ctx: AgentContext, criterion: str, observed: str, kb: str = "",
                context: str = "") -> CriterionJudgment:
    """Ask the model whether the observation satisfies the criterion. Low confidence → unverified."""
    from oapw.team import lessons
    try:
        examples = lessons.as_prompt(lessons.similar(criterion, observed))
    except Exception:
        examples = ""
    prompt = prompts.render(
        "team_judge.j2",
        criterion=criterion,
        observed=as_data("observed", observed, 6000),
        kb_context=kb,
        context=context,
        lessons=as_data("owner-decisions", examples, 1500) if examples else "",
    )
    try:
        result = await ctx.llm.structured(prompt, CriterionJudgment, intent="evaluate")
    except Exception as exc:
        return CriterionJudgment(verdict="unverified", explanation=f"model could not judge: {exc}")
    result = result.model_copy(update={
        "model": getattr(ctx.llm, "last_model", ""),
        "downgraded": bool(getattr(ctx.llm, "last_downgraded", False)),
    })
    if result.verdict != "unverified" and result.confidence < CONFIDENCE_FLOOR:
        result = result.model_copy(update={
            "verdict": "unverified",
            "explanation": f"low confidence ({result.confidence:.2f}): {result.explanation}",
        })
    return result
