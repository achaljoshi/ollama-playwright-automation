"""Teach by showing — the owner clicks through a flow once; it becomes a test case.

From the Record page the app opens a real browser window with the Playwright Inspector (Playwright's
recorder), already signed in as the chosen role's test user. The owner does the flow and may add
checks with the Inspector's "assert visibility / text" buttons, then closes the window. The recording
is turned into plain-language steps ("Click the "Save" button") and checks, and offered as a card:

    Add to the regression suite · Add to the suite and the knowledge base · Discard

Typed passwords are never kept: a fill into a password field becomes "<password>". The signed-in
session handed to the recorder is deleted as soon as the window closes. Production is refused.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from oapw.team import approvals, ledger
from oapw.team.store import team_dir

_LINE = re.compile(r"^\s*(?:await\s+)?(?P<expr>(?:expect\()?page\d*\..+)$")
_STR = r'"((?:[^"\\]|\\.)*)"'


class _Naming(BaseModel):
    title: str = ""
    criteria: list[str] = Field(default_factory=list)


def _target(expr: str) -> tuple[str, bool]:
    """Plain words for a locator, and whether it looks like a password field."""
    calls = re.findall(r"(get_by_\w+|locator)\(([^()]*(?:\([^()]*\)[^()]*)*)\)", expr)
    if not calls:
        return "the page", False
    name, args = calls[-1]
    strings = re.findall(_STR, args)
    first = strings[0] if strings else args.strip()
    # Issue #20: detect password fields by input type as well as by label
    # text — codegen for a password input is locator("input[type=password]")
    # whose visible label may say nothing about passwords.
    secret = "pass" in (args.lower()) or "password" in expr.lower()
    if name == "get_by_role":
        label = re.search(r"name=" + _STR, args)
        role = strings[0] if strings else "element"
        return (f'the "{label.group(1)}" {role}' if label else f"the {role}"), secret
    if name in ("get_by_label", "get_by_placeholder"):
        return f'the "{first}" field', secret
    if name == "get_by_text":
        return f'"{first}"', False
    if name == "get_by_title":
        return f'the element titled "{first}"', False
    if name == "get_by_alt_text":
        return f'the image "{first}"', False
    if name == "get_by_test_id":
        return f'the element with test id "{first}"', False
    return f'the element "{first}"', secret or "password" in first.lower()


def to_steps(script: str) -> tuple[list[str], list[str]]:
    """(steps, checks) from a Playwright codegen script (python or python-async)."""
    steps: list[str] = []
    checks: list[str] = []
    for raw in script.splitlines():
        m = _LINE.match(raw)
        if not m:
            continue
        expr = m.group("expr").strip()
        if expr.startswith("expect("):
            target, _ = _target(expr)
            text = re.search(r"\.to_(?:have|contain)_text\(" + _STR, expr)
            if text:
                checks.append(f'{target} shows "{text.group(1)}"')
            elif ".to_be_visible(" in expr:
                checks.append(f"{target} is visible")
            elif ".to_be_checked(" in expr:
                checks.append(f"{target} is checked")
            elif ".to_have_value(" in expr:
                vm = re.search(r"\.to_have_value\(" + _STR, expr)
                checks.append(f'{target} contains "{vm.group(1) if vm else ""}"')
            continue
        goto = re.search(r"\.goto\(" + _STR, expr)
        if goto:
            path = urlparse(goto.group(1)).path or "/"
            steps.append(f"Open {path}")
            continue
        target, secret = _target(expr)
        if m2 := re.search(r"\.fill\(" + _STR, expr):
            value = "<password>" if secret else m2.group(1)
            steps.append(f'Type "{value}" into {target}')
        elif m2 := re.search(r"\.press\(" + _STR, expr):
            steps.append(f"Press {m2.group(1)} in {target}")
        elif m2 := re.search(r"\.select_option\(" + _STR, expr):
            steps.append(f'Choose "{m2.group(1)}" in {target}')
        elif ".dblclick(" in expr:
            steps.append(f"Double-click {target}")
        elif ".uncheck(" in expr:
            steps.append(f"Untick {target}")
        elif ".check(" in expr:
            steps.append(f"Tick {target}")
        elif ".click(" in expr:
            steps.append(f"Click {target}")
        elif ".hover(" in expr:
            steps.append(f"Hover over {target}")
    deduped: list[str] = []
    for s in steps:
        if not deduped or deduped[-1] != s:
            deduped.append(s)
    return deduped, checks


async def _signed_in_state(env, persona, project, state: Path) -> str:
    """Sign in headless and save the session for the recorder. Returns the URL reached."""
    from oapw.core.browser import managed_browser
    from oapw.team.agents.common import secret_for, sign_in
    from oapw.team.policy import Policy
    async with managed_browser(headless=True) as browser:
        async with browser.new_context() as context:
            await Policy(env=env, agent="recorder").install(context)
            page = await context.new_page()
            url = await sign_in(page, env, persona, secret_for(project, persona), project.login)
            await context.storage_state(path=str(state))
            return url


async def record(env_name: str, role: str = "", title: str = "", log=print, cancelled=lambda: False) -> dict[str, Any]:
    from oapw.project import current
    from oapw.team.agents.common import pick_persona, secret_for
    from oapw.team.envs import load_env
    env = load_env(env_name)                         # refuses production
    project = current()
    folder = team_dir() / "recordings" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    folder.mkdir(parents=True, exist_ok=True)
    script, state = folder / "flow.py", folder / "session.json"
    start = env.web_url
    persona = pick_persona(project, env.name, role) if project and role else None
    if role and persona is None:
        raise ValueError(f"No test user for role '{role}' in {env.name} (Users & roles).")
    try:
        if persona and secret_for(project, persona):
            log(f"Signing in as {persona.name} …")
            start = await _signed_in_state(env, persona, project, state)
        cmd = [sys.executable, "-m", "playwright", "codegen", "--target", "python-async", "--browser", "chromium",
               "-o", str(script)]
        if state.exists():
            cmd += ["--load-storage", str(state)]
        proc = await asyncio.create_subprocess_exec(*cmd, start, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL)
        log("A browser window and the Playwright Inspector are open. Do the flow; to add a check, use the "
            "Inspector's 'Assert visibility' or 'Assert text' buttons. Close the browser window when you are done.")
        while proc.returncode is None:
            if cancelled():
                proc.terminate()
                await proc.wait()
                raise RuntimeError("recording cancelled")
            try:
                await asyncio.wait_for(proc.wait(), timeout=1)
            except TimeoutError:
                pass
    finally:
        state.unlink(missing_ok=True)                  # the session cookies never outlive the recording
    if not script.exists() or not script.read_text(encoding="utf-8").strip():
        raise RuntimeError("Nothing was recorded (the window was closed before any action).")
    text = script.read_text(encoding="utf-8")
    text = re.sub(r'storage_state="[^"]*"', 'storage_state="<signed-in session>"', text)
    script.write_text(text, encoding="utf-8")
    steps, checks = to_steps(text)
    if not steps:
        raise RuntimeError("The recording has no actions.")
    log(f"Recorded {len(steps)} step(s) and {len(checks)} check(s).")

    if not title or not checks:
        try:
            from oapw.team.config import DEFAULT
            from oapw.team.llm import TeamLLM, as_data
            named = await TeamLLM("recorder", DEFAULT).structured(
                "Name this recorded UI test in at most 10 words, and if it has no checks, say in 1-3 short "
                "sentences what should be true when the flow is done. Only use what the steps show.\n"
                + as_data("steps", "\n".join(steps), 3000)
                + '\nReturn JSON only: {"title": "...", "criteria": ["..."]}', _Naming)
            title = title or named.title
            checks = checks or [c for c in named.criteria if c.strip()][:3]
        except Exception as exc:
            log(f"(could not name it automatically: {exc})")
    title = (title or f"Recorded flow on {env.name}").strip()[:150]
    case = {"title": title, "type": "functional", "priority": "medium", "role": persona.role if persona else "",
            "preconditions": f"Signed in as a '{persona.role}' user" if persona else "", "steps": steps,
            "criteria": checks or [f"{title} can be completed"]}
    kb_text = f"How to: {title} (recorded by the owner on {env.name})\n\n" + "\n".join(
        f"{i}. {s}" for i, s in enumerate(steps, 1)) + ("\n\nExpected:\n" + "\n".join(f"- {c}" for c in checks) if checks else "")
    body = ("Steps:\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))
            + "\n\nChecks:\n" + "\n".join(f"- {c}" for c in case["criteria"])
            + (f"\n\nRecorded as {persona.name} ({persona.role})." if persona else ""))
    qid = approvals.ask("recorded_flow", "recorder", title, body,
                        ["Add to the regression suite", "Add to the suite and the knowledge base", "Discard"], rec=1,
                        payload={"case": case, "kb_text": kb_text, "env": env.name, "script": str(script)})
    ledger.log("owner", "recorded", f"{qid}: {title} ({len(steps)} steps)")
    log(f"Card {qid} is waiting on the Approvals page.")
    return {"card": qid, "case": case}
