"""'Verify sign-in' for one test user: the agents' own sign-in code, in a real browser, under the policy."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from oapw.project import Persona, Project
from oapw.team import ledger
from oapw.team.envs import EnvProfile
from oapw.team.policy import Policy
from oapw.team.store import evidence_root


async def _verify(project: Project, env: EnvProfile, persona: Persona, password: str) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    from oapw.team.agents.common import LoginError, login_start_url, sign_in

    folder = evidence_root() / "_verify"
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", persona.name)
    shot = folder / f"{name}.png"
    policy = Policy(env=env, agent="sign-in-check", may_write=False)
    start = time.monotonic()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            context = await browser.new_context()
            await policy.install(context)
            page = await context.new_page()
            try:
                landed = await sign_in(page, env, persona, password, project.login)
                ok, message = True, f"Signed in as {persona.username or persona.name}; landed on {landed}"
            except LoginError as exc:
                ok, message = False, str(exc)
            except Exception as exc:  # unreachable site, timeout …
                ok, message = False, f"{type(exc).__name__}: {str(exc)[:200]}"
            try:
                await page.screenshot(path=str(shot))
            except Exception:
                pass
        finally:
            await browser.close()
    ledger.log("owner", "verify-sign-in", f"{persona.name} on {env.name}: {'ok' if ok else 'failed'}")
    return {"ok": ok, "message": message, "seconds": round(time.monotonic() - start, 1),
            "start_url": login_start_url(env, persona, project.login),
            "screenshot": f"/evidence/_verify/{shot.name}?t={int(time.time())}" if shot.exists() else ""}


def verify_sign_in(project: Project, env: EnvProfile, persona: Persona, password: str) -> dict[str, Any]:
    return asyncio.run(_verify(project, env, persona, password))
