"""The QA Agent Team's runs, browser and approvals as MCP tools, for Claude Code's QA subagents.

The thinking agents (designer, functional and exploratory testers, reviewer, bug reporter, re-tester,
automation engineer, auditor) run in Claude Code; the app keeps what makes a run trustworthy:

* **Browser sessions** go through the app's own browser and request policy: test environments only
  (production hosts are blocked), writes only where the environment and agent allow them, sign-in with
  the project's test users (passwords stay in the keyring), and every step, screenshot, console error,
  blocked request, trace and video saved as the item's evidence, shown on the run page.
* **Runs** are the app's tasks. The checks that need no model (smoke, accessibility, security,
  performance, visual, access, data access, contract, load, responsive, localization, coverage) run in
  the app's dispatcher; Claude Code's tests are added to the same run as work items, reviewed by a
  Claude reviewer, then the app's Curator turns the run into knowledge, bug and suite proposals.
* **Cards**: bugs, knowledge proposals, Jira comments, automation and audits are drafts for the owner;
  nothing reaches Jira or the repository without an answered card.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

from oapw.mcp_server import ToolError

ACTOR = "claude-code"
EXTERNAL = "claude-code"

# Issue #19: items this MCP server process tested itself. review_save
# refuses them — a verdict must be finalized by a *distinct* reviewer
# session (a separate MCP process), not by the session that ran the test.
_TESTED_HERE: set[str] = set()


def _confined_refs(base: Path, refs: Any) -> list[str]:
    """Evidence refs that resolve inside ``base`` only (issue #19): a ref
    like ``../../secret.txt`` is dropped, never recorded or embedded."""
    out: list[str] = []
    root = Path(base).resolve()
    for r in refs or []:
        p = (root / str(r)).resolve()
        if p.is_relative_to(root) and p.exists():
            out.append(str(r))
    return out
APP_CHECKS = ("access", "accessibility", "security", "performance", "visual", "data_access", "contract",
              "load", "responsive", "localization", "coverage")
TEXT_LIMIT = 6_000                       # characters of page text an action returns
_sessions: dict[str, Session] = {}
_dispatching: asyncio.Task | None = None


# ── The app's dispatcher (runs the checks that need no model) ─────────────────

def kick() -> None:
    """Run queued work in the background (the web app's dispatcher takes over if it is already running)."""
    global _dispatching
    if _dispatching is not None and not _dispatching.done():
        return
    _dispatching = asyncio.get_running_loop().create_task(_drain())


async def _drain() -> None:
    from oapw.team import board, dispatcher
    for _ in range(40):                                  # about 20 minutes at most
        try:
            await dispatcher.dispatch_once(drain=True, headless=True)
        except dispatcher.DispatcherBusy:
            return                                       # the web app is dispatching: it will finish the work
        except Exception:
            return
        if not board.list_items(stage="queued"):
            return
        await asyncio.sleep(30)


def _task(run: str) -> Any:
    from oapw.team import board
    task = board.get_task(run.strip().upper())
    if task is None:
        raise ToolError(f"No run {run}.")
    return task


def _item(item_id: str) -> Any:
    from oapw.team import board
    item = board.get_item(item_id.strip().upper())
    if item is None:
        raise ToolError(f"No work item {item_id}.")
    return item


# ── Runs ─────────────────────────────────────────────────────────────────────

def _latest_design(key: str) -> dict[str, Any] | None:
    from oapw.mcp_server import _folder
    files = sorted(_folder().glob(f"{key}-*.json"))
    return json.loads(files[-1].read_text()) if files else None


async def run_start(story: str, environment: str = "", checks: list[str] | None = None) -> str:
    """A run for a story: smoke (plus the app checks asked for) in the app; the latest saved design listed."""
    from oapw.mcp_server import _environment
    from oapw.team import board, service
    key = story.strip().upper()
    env = _environment(environment)
    checks = [c for c in (checks or []) if c]
    unknown = [c for c in checks if c not in APP_CHECKS]
    if unknown:
        raise ToolError(f"Not an app check: {', '.join(unknown)}. App checks: {', '.join(APP_CHECKS)}. "
                        "Functional, API and exploratory tests run in Claude Code (test_start / explore_start).")
    if checks:
        task = service.create_task(key, env.name, checks)         # plans smoke + the checks, no model needed
    else:
        task = board.create_task(key, env.name, source="jira", source_ref=key)
        board.add_item(task.id, "smoke", f"Smoke {env.name}", {"login": True})
    kick()
    design = _latest_design(key)
    lines = [f"Run {task.id} for {key} on {env.name} started: smoke" + (f" + {', '.join(checks)}" if checks else "")
             + " run in the app (run_status shows them).",
             "Wait for the smoke check to pass before testing: a failed smoke means the environment is down."]
    if design:
        lines += ["", f"Latest saved design ({design['saved']}): {len(design['cases'])} cases. Test each with "
                  f"test_start(run='{task.id}', case_id=...):"]
        lines += [f"- {c['id']} [{c['priority']}, {c['type']}] {c['title']}" for c in design["cases"]]
    else:
        lines += ["", f"No saved design for {key}: design it first (qa-test-designer), or test a case you pass "
                  "to test_start directly."]
    return "\n".join(lines)


def _brief(it: Any) -> str:
    return (f"{it.id} {it.agent_type:<14} {it.stage:<12} {it.verdict or '-':<10} {it.title[:70]}"
            + (f" — {it.result.get('summary', '')[:120]}" if it.result.get("summary") else "")
            + (f" (reason: {it.reason[:120]})" if it.stage in ("blocked", "failed") and it.reason else ""))


async def run_status(run: str) -> str:
    from oapw.team import approvals, board
    task = _task(run)
    kick()
    items = board.list_items(task.id)
    cards = [c for c in approvals.list_cards("open") if c.task_id == task.id]
    counts: dict[str, int] = {}
    for it in items:
        counts[it.stage] = counts.get(it.stage, 0) + 1
    lines = [f"Run {task.id} {task.title} on {task.env}: " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())),
             "Items (id, agent, stage, verdict, title):"] + [_brief(it) for it in items]
    if cards:
        lines += ["Open cards for the owner:"] + [f"- {c.id} {c.kind}: {c.title}" for c in cards]
    waiting = [it.id for it in items if it.stage == "review" and it.spec.get("external")]
    if waiting:
        lines.append(f"Waiting for review (qa-reviewer): {', '.join(waiting)}")
    return "\n".join(lines)


async def run_evidence(run: str, item: str, screenshots: int = 0) -> list[dict[str, Any]] | str:
    """The raw evidence of one item: criteria, notes, blocked requests, console, page texts, screenshots."""
    from oapw.team import board
    task = _task(run)
    it = _item(item)
    if it.task_id != task.id:
        raise ToolError(f"{it.id} is not part of {task.id}.")
    if not it.evidence_dir:
        return f"{it.id} has no evidence yet (stage {it.stage})."
    folder = Path(it.evidence_dir)
    data = json.loads((folder / "evidence.json").read_text()) if (folder / "evidence.json").exists() else {}
    out = [f"{it.id} {it.agent_type} · {it.title} · stage {it.stage} · tester verdict {it.verdict or '-'}"]
    if it.spec.get("case"):
        c = it.spec["case"]
        out += ["Case:", json.dumps({k: c.get(k) for k in ("title", "role", "preconditions", "steps", "criteria")},
                                    indent=1)]
    out.append("Criteria (tester):")
    out += [f"- [{c['verdict']}] {c['criterion']} — {c.get('explanation', '')} (evidence: {', '.join(c.get('evidence', []))})"
            for c in data.get("criteria", [])]
    if data.get("notes"):
        out += ["Notes:"] + [f"- {n}" for n in data["notes"][-15:]]
    if data.get("blocked_requests"):
        out += ["Blocked by the policy:"] + [f"- {b}" for b in data["blocked_requests"][-10:]]
    console = folder / "console.txt"
    if console.exists():
        out += ["Console:", console.read_text(errors="replace")[-1500:]]
    budget = 6_000
    for f in sorted((folder / "pages").glob("*.txt")) if (folder / "pages").is_dir() else []:
        text = f.read_text(errors="replace")
        piece = text[: min(len(text), 3000, budget)]
        if not piece:
            break
        out += [f"--- pages/{f.name} ---", piece]
        budget -= len(piece)
    content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(out)}]
    shots = sorted((folder / "shots").glob("*.png")) if (folder / "shots").is_dir() else []
    for shot in shots[-max(0, min(screenshots, 3)):] if screenshots else []:
        import base64
        content.append({"type": "image", "data": base64.b64encode(shot.read_bytes()).decode(), "mimeType": "image/png"})
    board.event(ACTOR, "evidence-read", f"{it.id} read by Claude Code", task.id, it.id)
    return content


# ── Browser sessions ─────────────────────────────────────────────────────────

class Session:
    """One external test or exploration: a work item, its evidence bundle and a policy-guarded page."""

    def __init__(self) -> None:
        self.id = "S" + uuid.uuid4().hex[:6]
        self.task: Any = None
        self.item: Any = None
        self.env: Any = None
        self.evidence: Any = None
        self.policy: Any = None
        self.manager: Any = None
        self.stack = contextlib.AsyncExitStack()
        self.page: Any = None
        self.steps: list[str] = []
        self.values: dict[str, str] = {}
        self.case: dict[str, Any] = {}
        self.kb_refs: list[str] = []
        self.shots = 0

    def log(self, line: str) -> None:
        self.steps.append(line)

    async def state(self, full: bool = False) -> str:
        page = self.page
        try:
            title = await page.title()
        except Exception:
            title = ""
        try:
            text = await page.locator("body").aria_snapshot()
        except Exception:
            try:
                text = await page.inner_text("body")
            except Exception:
                text = ""
        limit = TEXT_LIMIT * 3 if full else TEXT_LIMIT
        lines = [f"URL: {page.url}", f"Title: {title}"]
        blocked = self.policy.blocked[-3:] if self.policy else []
        if blocked:
            lines.append("Blocked by the policy: " + "; ".join(blocked))
        lines += ["Page (accessibility outline):", text[:limit] + ("\n[cut]" if len(text) > limit else "")]
        return "\n".join(lines)


def _session(sid: str) -> Session:
    s = _sessions.get(sid.strip())
    if s is None:
        raise ToolError(f"No open browser session {sid} (sessions end with test_finish).")
    return s


async def _open(task: Any, agent: str, title: str, spec: dict[str, Any], role: str, visible: bool) -> Session:
    from oapw.core.browser import BrowserManager
    from oapw.project import current
    from oapw.team import board, recordings
    from oapw.team.agents.common import LoginError, pick_persona, secret_for, sign_in
    from oapw.team.config import agent_config
    from oapw.team.envs import load_env
    from oapw.team.evidence import EvidenceBundle
    from oapw.team.policy import Policy
    s = Session()
    s.task = task
    s.env = load_env(task.env)                       # refuses production and unknown environments
    item = board.add_item(task.id, agent, title, {**spec, "external": EXTERNAL})
    board.claim(item.id, ACTOR)
    s.item = board.get_item(item.id)
    cfg = agent_config(agent)
    s.evidence = EvidenceBundle(s.item.id, s.item.attempts, s.env.name, agent)
    s.policy = Policy(env=s.env, agent=agent, task_id=task.id, may_write=cfg.writes,
                      allow_write_paths=cfg.allow_write_paths)
    try:
        s.manager = BrowserManager()
        await s.manager.start(headless=not visible)
        s.stack.push_async_callback(s.manager.stop)
        context = await s.stack.enter_async_context(s.manager.new_context(**recordings.context_options(s.evidence.dir)))
        tracing = await recordings.start(context)
        s.stack.push_async_callback(recordings.stop, context, s.evidence.dir, tracing)
        await s.policy.install(context)
        s.page = await context.new_page()
        s.page.on("console", lambda m: s.evidence.console(f"{m.type}: {m.text}") if m.type in ("error", "warning") else None)
        s.page.on("requestfailed", lambda r: s.evidence.console(f"request failed: {r.method} {r.url}"))
        project = current()
        persona = pick_persona(project, s.env.name, role) if project and role else None
        if role and persona is None:
            s.evidence.note(f"no test user for role '{role}' in {s.env.name}")
            s.log(f"no test user for role '{role}': not signed in")
            await s.page.goto(s.env.web_url)
        elif persona is not None:
            try:
                url = await sign_in(s.page, s.env, persona, secret_for(project, persona),
                                    project.login if project else None)
                s.log(f"signed in as {persona.name} ({persona.role or role}) → {url}")
                s.evidence.note(f"signed in as {persona.name}")
            except LoginError as exc:
                await s.evidence.screenshot(s.page, "sign_in_failed")
                s.log(f"sign-in as {persona.name} failed: {exc}")
                s.evidence.note(f"sign-in failed: {exc}")
        else:
            await s.page.goto(s.env.web_url)
            s.log(f"opened {s.env.web_url}")
    except Exception:
        await s.stack.aclose()
        board.move(s.item.id, "blocked", ACTOR, "could not open the browser")
        raise
    _sessions[s.id] = s
    board.event(ACTOR, "claude-session", f"{s.item.id} driven from Claude Code ({s.id})", task.id, s.item.id)
    return s


async def test_start(run: str, case_id: str = "", case: dict[str, Any] | None = None, visible: bool = False) -> str:
    """Open a browser for one test case of the run's latest design (or a case passed in)."""
    from oapw.team import case_data
    from oapw.team.agents.models import TestCase
    task = _task(run)
    if case is None:
        design = _latest_design(task.source_ref or task.title)
        found = next((c for c in (design or {}).get("cases", []) if c["id"].upper() == case_id.strip().upper()), None)
        if found is None:
            raise ToolError(f"No case {case_id} in the latest saved design of {task.title}.")
        case = found
    tc = case_data.apply(TestCase.model_validate(case))
    s = await _open(task, tc.type, f"{tc.id} {tc.title}"[:200], {"case": TestCase.model_validate(case).model_dump()},
                    tc.role, visible)
    s.case = tc.model_dump()
    s.values = case_data.values(tc)
    s.kb_refs = tc.kb_refs
    return "\n".join([
        f"Session {s.id} · item {s.item.id} · {s.env.name}",
        f"Case {tc.id}: {tc.title}", f"Role: {tc.role or '(none)'}", f"Preconditions: {tc.preconditions or '-'}",
        "Steps:", *[f"{i}. {x}" for i, x in enumerate(tc.steps, 1)],
        "Criteria to judge:", *[f"- {x}" for x in tc.criteria],
        "Test data (use these exact values; {{name}} in a fill is replaced too):",
        *([f"- {k}: {v}" for k, v in s.values.items()] or ["- none"]),
        "", "Steps so far: " + "; ".join(s.steps), "", await s.state()])


async def explore_start(run: str, charter: str, role: str = "", visible: bool = False) -> str:
    task = _task(run)
    s = await _open(task, "exploratory", f"Explore: {charter}"[:200], {"charter": charter}, role, visible)
    return f"Session {s.id} · item {s.item.id} · {s.env.name}\nCharter: {charter}\n" + "; ".join(s.steps) + \
        "\n\n" + await s.state()


def _locator(page: Any, target: str) -> Any:
    """`role=button name=Save`, `text=Save`, `label=Email`, `placeholder=…`, `testid=…`, `css=…`, or plain text."""
    t = target.strip()
    m = re.match(r"^role=(\w+)(?:\s+name=(.+))?$", t)
    if m:
        return page.get_by_role(m.group(1), name=m.group(2).strip().strip("'\"")) if m.group(2) else page.get_by_role(m.group(1))
    for prefix, fn in (("text=", page.get_by_text), ("label=", page.get_by_label),
                       ("placeholder=", page.get_by_placeholder), ("testid=", page.get_by_test_id)):
        if t.startswith(prefix):
            return fn(t[len(prefix):].strip().strip("'\""))
    if t.startswith("css="):
        return page.locator(t[4:])
    if re.match(r"^[#.\[]|^\w+[#.\[]", t):
        return page.locator(t)
    return page.get_by_role("button", name=t).or_(page.get_by_role("link", name=t)).or_(page.get_by_text(t, exact=True))


def _fill_values(s: Session, value: str) -> str:
    return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: s.values.get(m.group(1).lower(), m.group(0)), value)


async def _act(sid: str, what: str, action: Any) -> str:
    s = _session(sid)
    try:
        await action(s)
        s.log(what)
        await s.page.wait_for_load_state("domcontentloaded", timeout=10_000)
    except Exception as exc:
        message = str(exc).split("\n", 1)[0][:300]
        s.log(f"{what} — FAILED: {message}")
        return f"{what} failed: {message}\n\n" + await s.state()
    return f"{what}: done\n\n" + await s.state()


async def browser_go(session: str, url: str) -> str:
    s = _session(session)
    target = url if url.startswith("http") else s.env.web_url.rstrip("/") + "/" + url.lstrip("/")
    decision = s.policy.enforce("GET", target)
    if not decision.allowed:
        return f"go to {target} refused by policy: {decision.reason}\n\n" + await s.state()
    return await _act(session, f"go to {target}", lambda s: s.page.goto(target, timeout=30_000))


async def browser_click(session: str, target: str) -> str:
    return await _act(session, f"click {target}", lambda s: _locator(s.page, target).first.click(timeout=10_000))


async def browser_fill(session: str, target: str, value: str) -> str:
    s = _session(session)
    real = _fill_values(s, value)
    shown = value if real == value else f"{value} (= {real[:60]})"
    return await _act(session, f"fill {target} with {shown}", lambda s: _locator(s.page, target).first.fill(real, timeout=10_000))


async def browser_select(session: str, target: str, option: str) -> str:
    return await _act(session, f"select {option} in {target}",
                      lambda s: _locator(s.page, target).first.select_option(label=option, timeout=10_000))


async def browser_press(session: str, key: str, target: str = "") -> str:
    async def press(s: Session) -> None:
        if target:
            await _locator(s.page, target).first.press(key, timeout=10_000)
        else:
            await s.page.keyboard.press(key)
    return await _act(session, f"press {key}" + (f" in {target}" if target else ""), press)


async def browser_read(session: str) -> str:
    s = _session(session)
    return await s.state(full=True)


async def browser_screenshot(session: str, name: str = "") -> list[dict[str, Any]]:
    import base64
    s = _session(session)
    s.shots += 1
    label = re.sub(r"[^a-z0-9]+", "_", (name or f"step_{s.shots}").lower()).strip("_")[:40] or f"step_{s.shots}"
    ref = await s.evidence.screenshot(s.page, label)
    s.log(f"screenshot {ref}")
    data = (s.evidence.dir / ref).read_bytes()
    return [{"type": "text", "text": f"Saved as evidence {ref} (cite it in test_finish)."},
            {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": "image/png"}]


async def test_finish(session: str, criteria: list[dict[str, Any]], summary: str = "") -> str:
    """Record each criterion's verdict with its evidence, close the browser and hand the item to review."""
    from oapw.team import board, gates
    s = _session(session)
    if not criteria:
        raise ToolError("Give a verdict for every criterion: [{criterion, verdict, explanation, evidence}].")
    # Final state is saved for the reviewer's context; it is evidence only when cited.
    await s.evidence.screenshot(s.page, "final")
    s.evidence.text("after_steps", await s.page.inner_text("body") if s.page else "")
    with contextlib.suppress(Exception):
        s.evidence.text("aria_after_steps", await s.page.locator("body").aria_snapshot())
    s.evidence.text("steps", "\n".join(f"{i}. {x}" for i, x in enumerate(s.steps, 1)))
    for c in criteria:
        verdict = str(c.get("verdict", "unverified")).lower()
        verdict = verdict if verdict in ("passed", "failed", "unverified") else "unverified"
        # Only evidence the tester actually cited counts. Auto-attaching the final
        # screenshot/text would manufacture support the tester never claimed, so a
        # passed/failed criterion with no cited evidence is recorded unverified.
        refs = _confined_refs(Path(s.evidence.dir), c.get("evidence"))
        explanation = str(c.get("explanation", ""))[:1500]
        if verdict in ("passed", "failed") and not refs:
            verdict = "unverified"
            explanation = (explanation + " [no evidence cited: recorded unverified]").strip()
        expected, actual = str(c.get("expected") or ""), str(c.get("actual") or "")
        method = "deterministic" if c.get("method") == "deterministic" and expected and actual else "llm"
        s.evidence.record(str(c.get("criterion", ""))[:500], verdict, refs, explanation,
                          kb_refs=s.kb_refs, method=method, expected=expected, actual=actual)
    s.evidence.note(f"run by Claude Code; {len(s.steps)} steps")
    s.evidence.blocked_requests = list(s.policy.blocked)
    s.evidence.save()
    _TESTED_HERE.add(s.item.id)   # this session tested it: it cannot review it (issue #19)
    await s.stack.aclose()
    _sessions.pop(s.id, None)
    gate = gates.check(Path(s.evidence.dir), s.task.env)
    problems = [] if gate.ok else gate.problems
    verdict = s.evidence.overall
    text = summary or f"{verdict} ({len(criteria)} criteria) by Claude Code"
    if problems:
        board.move(s.item.id, "done", ACTOR, f"evidence gate: {'; '.join(problems)[:300]}", verdict="unverified",
                   result={"summary": text, "data": {"by": EXTERNAL, "gate": problems}}, evidence_dir=str(s.evidence.dir))
        from oapw.team.dispatcher import _on_final
        _on_final(s.item.id)
        kick()
        return f"{s.item.id}: the evidence gate refused it ({'; '.join(problems)}): recorded as unverified."
    board.move(s.item.id, "review", ACTOR, "evidence gate passed; waiting for the Claude reviewer", verdict=verdict,
               result={"summary": text, "data": {"by": EXTERNAL, "steps": len(s.steps)}}, evidence_dir=str(s.evidence.dir))
    return (f"{s.item.id} recorded: tester verdict {verdict}; evidence in the run page. Next: qa-reviewer judges "
            f"it (review_save) before it counts.")


async def test_abandon(session: str, reason: str) -> str:
    from oapw.team import board
    s = _session(session)
    s.evidence.note(f"abandoned: {reason}")
    s.evidence.blocked_requests = list(s.policy.blocked)
    s.evidence.save()
    await s.stack.aclose()
    _sessions.pop(s.id, None)
    board.move(s.item.id, "blocked", ACTOR, f"stopped in Claude Code: {reason}"[:300], evidence_dir=str(s.evidence.dir))
    kick()
    return f"{s.item.id} marked blocked: {reason}"


# ── Review ───────────────────────────────────────────────────────────────────

async def review_save(run: str, item: str, criteria: list[dict[str, Any]], summary: str = "") -> str:
    """The reviewer's final verdict per criterion; the run page shows it over the tester's."""
    from oapw.team import board
    from oapw.team.dispatcher import _on_final
    from oapw.team.evidence import EvidenceBundle
    task = _task(run)
    target = _item(item)
    if target.task_id != task.id or not target.evidence_dir:
        raise ToolError(f"{target.id} is not a tested item of {task.id}.")
    if target.id in _TESTED_HERE:
        raise ToolError(
            f"{target.id} was tested by this session: a verdict must be finalized by a "
            "distinct reviewer session, not by the session that ran the test (issue #19).")
    from oapw.team import gates
    tester_gate = gates.check(Path(target.evidence_dir), task.env)
    if not tester_gate.ok:
        raise ToolError(f"The tester evidence for {target.id} no longer passes the evidence gate "
                        f"({tester_gate.reason}); it cannot be finalised by review.")
    tester = {c["criterion"]: c for c in EvidenceBundle.load(Path(target.evidence_dir)).get("criteria", [])}
    reviewed = []
    for c in criteria:
        name = str(c.get("criterion", ""))
        if name not in tester:
            raise ToolError(f"'{name[:80]}' is not a criterion of {target.id}: use the exact text from run_evidence.")
        verdict = str(c.get("verdict", "unverified")).lower()
        reviewed.append({"criterion": name, "tester_verdict": tester[name]["verdict"],
                         "verdict": verdict if verdict in ("passed", "failed", "unverified") else "unverified",
                         "classification": str(c.get("classification", "none")),
                         "explanation": str(c.get("explanation", ""))[:1500],
                         "method": tester[name].get("method", "llm"), "evidence": tester[name].get("evidence", []),
                         "kb_refs": tester[name].get("kb_refs", [])})
    missing = [n for n in tester if n not in {r["criterion"] for r in reviewed}]
    if missing:
        raise ToolError(f"Review every criterion; missing: {'; '.join(m[:60] for m in missing)}")
    rev = board.add_item(task.id, "reviewer", f"Review {target.id}: {target.title}"[:200],
                         {"target": target.id, "evidence_dir": target.evidence_dir, "external": EXTERNAL})
    board.claim(rev.id, ACTOR)
    attempt = (board.get_item(rev.id) or rev).attempts
    bundle = EvidenceBundle(rev.id, attempt, task.env, "reviewer")
    ref = bundle.json("review", {"target": target.id, "criteria": reviewed})
    for r in reviewed:
        # The reviewer's bundle cites the tester's actual evidence (copied in),
        # not only the review file itself, so the gate can verify every verdict.
        refs = [ref]
        for tester_ref in _confined_refs(Path(target.evidence_dir), r["evidence"]):
            src = Path(target.evidence_dir) / tester_ref
            refs.append(bundle.add_file(src, subdir="tester_evidence"))
        expected, actual = str(tester[r["criterion"]].get("expected") or ""), str(tester[r["criterion"]].get("actual") or "")
        method = r["method"] if expected and actual else "llm"
        bundle.record(r["criterion"], r["verdict"], refs, r["explanation"] or "kept",
                      kb_refs=r["kb_refs"], method=method, expected=expected, actual=actual)
    bundle.save()
    review_gate = gates.check(Path(bundle.dir), task.env)
    if not review_gate.ok:
        raise ToolError(f"The review evidence does not pass the evidence gate ({review_gate.reason}); "
                        f"{target.id} stays in review.")
    counts = {v: sum(1 for r in reviewed if r["verdict"] == v) for v in ("passed", "failed", "unverified")}
    text = summary or f"{counts['passed']} passed, {counts['failed']} failed, {counts['unverified']} unverified"
    bugs = [r["criterion"] for r in reviewed if r["classification"] == "real_bug"]
    board.move(rev.id, "done", ACTOR, text, verdict=bundle.overall,
               result={"summary": text, "data": {"criteria": reviewed, "likely_bugs": bugs, "counts": counts}},
               evidence_dir=str(bundle.dir))
    board.move(target.id, "done", ACTOR, f"reviewed by {rev.id}: {text}", verdict=bundle.overall)
    _on_final(target.id)
    kick()
    return f"{target.id} final verdict {bundle.overall} ({text}); review {rev.id}." + \
        (f" Likely bugs: {'; '.join(b[:80] for b in bugs)} — draft them with qa-bug-reporter." if bugs else "")


# ── Bugs, knowledge, comments ────────────────────────────────────────────────

async def bug_draft(run: str, item: str, summary: str, steps: list[str], expected: str, actual: str,
                    criterion: str = "", severity: str = "") -> str:
    from oapw.mcp_server import _Context
    from oapw.team import approvals, duplicates
    task = _task(run)
    it = _item(item)
    if it.task_id != task.id:
        raise ToolError(f"{it.id} is not part of {task.id}.")
    folder = Path(it.evidence_dir) if it.evidence_dir else None
    files = [str(p) for p in sorted((folder / "shots").glob("*.png"))[-3:]] if folder and (folder / "shots").is_dir() else []
    if folder and (folder / "video").is_dir():
        files += [str(p) for p in sorted((folder / "video").glob("*.webm"))[:1]]
    case = it.spec.get("case") or {}
    description = "\n".join([
        f"Environment: {task.env}", f"Signed in as: {case.get('role') or 'n/a'}",
        f"Preconditions: {case.get('preconditions') or 'n/a'}", "Steps to reproduce:",
        *[f"{i}. {x}" for i, x in enumerate(steps, 1)], f"Expected: {expected}", f"Actual: {actual}",
        *([f"Severity (suggested): {severity}"] if severity else []),
        f"Found by the QA Agent Team (Claude Code) in run {task.id}, item {it.id}."])
    similar = await duplicates.find(_Context(), summary, f"{expected}\n{actual}")  # type: ignore[arg-type]
    dupes = [s for s in similar if s.get("score", 0) >= duplicates.LIKELY_SCORE]
    options = (["File it in Jira as a new bug", f"Add to {similar[0]['key']} as a comment (same problem)", "Discard"]
               if similar else ["File it in Jira", "Discard"])
    body = description + ("\n\nPossibly the same as:\n" + "\n".join(
        f"- {s['key']} {s.get('summary', '')} ({s.get('status', '')}, similarity {s.get('score', 0):.2f})" for s in similar)
        if similar else "")
    qid = approvals.ask("bug_draft", "claude_bug_reporter", f"[{task.env}] {summary}"[:200], body, options,
                        rec=2 if dupes else 1, task_id=task.id, item_id=it.id,
                        dedupe_key=f"bug:{it.id}:{(criterion or summary)[:60]}",
                        payload={"summary": f"[{task.env}] {summary}", "description": description, "files": files,
                                 "env": task.env, "duplicates": [s["key"] for s in dupes], "similar": similar,
                                 "comment_on": similar[0]["key"] if similar else "", "criterion": criterion,
                                 "observed": actual})
    return f"Bug draft {qid} is waiting for the owner." + (
        f" Possible duplicates: {', '.join(s['key'] for s in similar)}" if similar else "")


async def kb_propose(title: str, text: str, kind: str = "new", run: str = "", item: str = "",
                     jira_keys: list[str] | None = None, affects_doc_id: str = "") -> str:
    from oapw.knowledge import learned
    if kind not in ("new", "drift"):
        raise ToolError("kind is new (something the KB does not say) or drift (the KB says something else)")
    task = _task(run) if run else None
    qid = learned.propose(kind, title, text, agent="claude_code", task_id=task.id if task else "",
                          item_id=item, env=task.env if task else "", evidence=[item] if item else [],
                          affects_doc_id=affects_doc_id, jira_keys=jira_keys or [])
    return f"Knowledge proposal {qid} is waiting for the owner." if qid else "The owner already rejected this proposal."


async def comment_card(key: str, comment: str, purpose: str, run: str = "") -> str:
    from oapw.team import approvals
    task = _task(run) if run else None
    qid = approvals.ask("jira_comment", "claude_code", f"Comment on {key}: {purpose}"[:200], comment,
                        ["Post this as a comment in Jira", "Don't post"], rec=1, task_id=task.id if task else "",
                        payload={"key": key.upper(), "comment": comment, "purpose": purpose},
                        dedupe_key=f"comment:{key}:{purpose}:{task.id if task else ''}"[:200])
    return f"Comment card {qid} is waiting for the owner."


# ── Re-testing a bug ─────────────────────────────────────────────────────────

async def bug_case(bug: str) -> str:
    from oapw.team import board
    from oapw.team.agents.bug_retester import filed, neighbours
    from oapw.team.agents.orchestrator import fetch_ticket
    key = bug.strip().upper()
    row = filed(key)
    case, origin = None, ""
    if row and row.get("item_id"):
        original = board.get_item(row["item_id"])
        if original is not None and original.spec.get("case"):
            case, origin = original.spec["case"], f"the case that found it (item {original.id}, run {original.task_id})"
    ticket = await fetch_ticket(key, refresh=True)
    text = f"{case.get('title', '') if case else ''}\n{ticket[:1500]}"
    near = neighbours(text)
    out = [f"Bug {key}" + (f": {origin}" if case else ": not filed by this team; build the re-test case from the ticket.")]
    if case:
        out += ["Original case (pass it to test_start as `case`):", json.dumps(case, indent=1)]
    out += ["Ticket:", ticket[:3000] or "(not found)"]
    if near:
        out += ["Regression suite cases nearby (re-run them too):"] + [
            f"- {c.id}: {json.dumps(c.case)}" for c in near]
    return "\n".join(out)


# ── Automation ───────────────────────────────────────────────────────────────

def _automation_dir() -> Path:
    from oapw.team import automation
    return automation.workspace() / "project"


async def automation_context(run: str, item: str) -> str:
    from oapw.project import current
    from oapw.team import automation
    from oapw.team.agents.automation import _latest_evidence
    task = _task(run)
    it = _item(item)
    case = it.spec.get("case")
    if not case or it.verdict not in ("passed", "unverified"):
        raise ToolError(f"{it.id} is not a passing test case: automate cases that passed.")
    page_text, aria, steps = _latest_evidence("", it.id)
    project = current()
    lg = project.login if project else None
    project_dir = _automation_dir()
    ready = (project_dir / "node_modules" / "@playwright" / "test").exists()
    files = automation.scaffold(lg.login_path if lg else "", lg.username_selector if lg else "",
                                lg.password_selector if lg else "", lg.submit_selector if lg else "")
    if ready:
        automation.prepare(project_dir, files)            # writes missing skeleton files only
    name = automation.slug(case.get("title", "test"))
    return "\n".join([
        f"Workspace: {project_dir}" + ("" if ready else
            "  (NOT PREPARED: @playwright/test is not installed. Stop and tell the owner it needs their OK to "
            "run `npm install` there once; do not install it yourself.)"),
        f"Write: pages/{name}.page.ts (page object) and specs/{name}.spec.ts (spec importing from '../fixtures').",
        "Rules: base URL from the fixtures (no absolute URLs), credentials only from the fixtures' environment "
        "variables, at least one expect(), web-first assertions, role/label locators from the outline below.",
        "Skeleton files already there:", *[f"- {f}" for f in sorted(files)],
        f"Environment: {task.env}; role: {case.get('role') or '(none)'}",
        "Case:", json.dumps(case, indent=1),
        "Steps as run:", steps[:2000] or "(none recorded)",
        "Accessibility outline after the steps:", aria[:5000] or "(none)",
        "Page text after the steps:", page_text[:1500] or "(none)"])


async def automation_check(run: str, spec: str, page_object: str = "", role: str = "") -> str:
    from oapw.team import automation
    from oapw.team.envs import load_env
    task = _task(run)
    project_dir = _automation_dir()
    if not (project_dir / "node_modules" / "@playwright" / "test").exists():
        raise ToolError("The automation workspace is not prepared (needs the owner's OK for npm install).")
    spec_path, po_path = (project_dir / spec).resolve(), (project_dir / page_object).resolve() if page_object else None
    for p in (spec_path, po_path):
        if p is not None and project_dir.resolve() not in p.parents:
            raise ToolError("Files must be inside the automation workspace.")
    spec_code = spec_path.read_text()
    po_code = po_path.read_text() if po_path else ""
    problems = automation.check_code(spec_code, po_code, load_env(task.env).hosts)
    if problems:
        return "Fix these before running: " + "; ".join(problems)
    from oapw.core.sandbox import code_hash
    digest = code_hash(spec_code, po_code)
    if not automation.approved_code(digest):
        if automation.code_declined(digest):
            return "The owner declined to run this generated code. Revise it or ask the owner."
        qid = automation.request_code_approval(digest, spec_code, po_code, agent="claude_automation",
                                               task_id=task.id, title=spec_path.stem)
        return (f"Generated code runs only after the owner approves it. Card {qid} is waiting: "
                "call automation_check again once the owner has answered.")
    env_vars = automation.test_env(task.env, role)
    rel = str(spec_path.relative_to(project_dir.resolve()))
    passed, out = await automation.run_spec(project_dir, rel, env_vars, repeat=3, approval_hash=digest)
    lines = [f"Stable (3 runs): {'yes' if passed else 'NO'}", out[-2500:]]
    if passed:
        mutated = automation.mutate(spec_code)
        can_fail = False
        if mutated:
            mut = project_dir / "specs" / f"__mutation__{spec_path.stem}.ts"
            mut.write_text(mutated)
            ok, _ = await automation.run_spec(project_dir, str(mut.relative_to(project_dir)), env_vars,
                                              approval_hash=digest)
            mut.unlink(missing_ok=True)
            can_fail = not ok
        lines.insert(1, f"Fails when an assertion is broken: {'yes' if can_fail else 'NO — strengthen the assertions'}")
    return "\n".join(lines)


async def automation_propose(run: str, item: str, files: list[str]) -> str:
    from oapw.project import current
    from oapw.team import approvals, automation
    task = _task(run)
    it = _item(item)
    project_dir = _automation_dir()
    contents = {}
    for rel in files:
        path = (project_dir / rel).resolve()
        if project_dir.resolve() not in path.parents or not path.exists():
            raise ToolError(f"{rel} is not a file in the automation workspace.")
        contents[str(path.relative_to(project_dir.resolve()))] = path.read_text()
    project = current()
    repo = project.automation if project else None
    has_repo = repo is not None and bool(repo.repo_url)
    options = (["Commit and open a pull request", "Keep it in the local folder only", "Discard"] if has_repo
               else ["Keep it in the local folder only", "Discard"])
    title = (it.spec.get("case") or {}).get("title", it.title)
    qid = approvals.ask("automation_pr", "claude_automation", f"Playwright test: {title}"[:200],
                        "Written in Claude Code and checked with automation_check (3 stable runs, fails when broken).\n"
                        "Files:\n" + "\n".join(f"- {f}" for f in contents) + "\n\n"
                        + next((c for f, c in contents.items() if f.startswith("specs/")), "")[:2500],
                        options, rec=1, task_id=task.id, item_id=it.id, dedupe_key=f"automate:{it.id}",
                        payload={"case_id": it.spec.get("suite_id", ""), "title": title, "files": contents,
                                 "env": task.env, "project_dir": str(project_dir)})
    spec_rel = next((f for f in contents if f.startswith("specs/")), "")
    automation.record(it.spec.get("suite_id", "") or automation.slug(title), spec_rel, "proposed")
    return f"Automation card {qid} is waiting for the owner."


# ── Auditing the team ────────────────────────────────────────────────────────

async def team_metrics(days: int = 7) -> str:
    from oapw.team import insights
    return json.dumps({"metrics": insights.metrics(days=max(1, min(days, 90))),
                       "readiness": insights.readiness(days=max(1, min(days, 90)))}, default=str)


async def db_query(env: str, sql: str, database: str = "") -> str:
    """One read-only SQL query against the project's test database (the Database page's pipeline).

    The same guarded path as the app's Database page (oapw.team.dbquery): a
    single SELECT / WITH / EXPLAIN / SHOW statement, a read-only transaction
    with a 30s statement timeout, a 500-row cap, signed in as the project's
    read-only database user. Built for fixture discovery (“which records are
    already in state X?”), precondition proof and post-test verification.
    Data creation stays in the app UI/API — this tool cannot write. Only
    works when the project has a databases.json."""
    from oapw.team import dbquery as dbq
    try:
        result = await asyncio.to_thread(dbq.run_query, env, database, sql)
    except (ValueError, dbq.DbError) as exc:  # SsoExpiredError is a DbError
        raise ToolError(str(exc)) from exc
    return json.dumps(result, default=str)


async def audit_card(summary: str, findings: list[str], suggestions: list[str]) -> str:
    import datetime as dt

    from oapw.team import approvals
    week = dt.date.today().isocalendar()
    body = summary + "\n\nFindings:\n" + "\n".join(f"- {f}" for f in findings) + \
        "\n\nSuggestions:\n" + "\n".join(f"- {s}" for s in suggestions)
    qid = approvals.ask("question", "claude_auditor", "Weekly QA team audit", body, ["Noted", "Let's discuss"],
                        rec=1, dedupe_key=f"audit:claude:{week[0]}-{week[1]}")
    return f"Audit card {qid} is waiting for the owner."


# ── Tool definitions ─────────────────────────────────────────────────────────

_RUN = {"type": "string", "description": "Run id from run_start, e.g. T12"}
_ITEM = {"type": "string", "description": "Work item id, e.g. W40"}
_SESSION = {"type": "string", "description": "Browser session id from test_start / explore_start"}
_TARGET = {"type": "string", "description": "role=button name=Save | text=… | label=… | placeholder=… | testid=… | css=… | plain text"}
_CRITERIA = {"type": "array", "items": {"type": "object", "properties": {
    "criterion": {"type": "string"}, "verdict": {"type": "string", "enum": ["passed", "failed", "unverified"]},
    "explanation": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}}},
    "required": ["criterion", "verdict", "explanation"]}}


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required}


TOOLS: dict[str, tuple[Any, str, dict[str, Any]]] = {
    "run_start": (run_start, "Start a run for a story on a test environment: the app runs smoke (and any app checks "
                  "asked for: " + ", ".join(APP_CHECKS) + "). Lists the cases of the latest saved design.",
                  _obj({"story": {"type": "string"}, "environment": {"type": "string"},
                        "checks": {"type": "array", "items": {"type": "string", "enum": list(APP_CHECKS)}}}, ["story"])),
    "run_status": (run_status, "The run's work items (stage, verdict, summary) and open cards; keeps the app's queue moving.",
                   _obj({"run": _RUN}, ["run"])),
    "run_evidence": (run_evidence, "Raw evidence of one item: case, tester criteria, notes, blocked requests, console, "
                     "page texts, and optionally the last screenshots (up to 3).",
                     _obj({"run": _RUN, "item": _ITEM, "screenshots": {"type": "integer", "minimum": 0, "maximum": 3}},
                          ["run", "item"])),
    "test_start": (test_start, "Open a browser session for one test case (from the latest saved design by id, or a "
                   "case object), signed in as the case's role through the app's safety policy.",
                   _obj({"run": _RUN, "case_id": {"type": "string"}, "case": {"type": "object"},
                         "visible": {"type": "boolean", "description": "show the browser window"}}, ["run"])),
    "explore_start": (explore_start, "Open a browser session for charter-driven exploration, optionally signed in as a role.",
                      _obj({"run": _RUN, "charter": {"type": "string"}, "role": {"type": "string"},
                            "visible": {"type": "boolean"}}, ["run", "charter"])),
    "browser_go": (browser_go, "Open a URL or a path of the environment's web app.",
                   _obj({"session": _SESSION, "url": {"type": "string"}}, ["session", "url"])),
    "browser_click": (browser_click, "Click an element.", _obj({"session": _SESSION, "target": _TARGET}, ["session", "target"])),
    "browser_fill": (browser_fill, "Type into a field ({{name}} uses the case's test data).",
                     _obj({"session": _SESSION, "target": _TARGET, "value": {"type": "string"}}, ["session", "target", "value"])),
    "browser_select": (browser_select, "Choose an option of a select by its label.",
                       _obj({"session": _SESSION, "target": _TARGET, "option": {"type": "string"}}, ["session", "target", "option"])),
    "browser_press": (browser_press, "Press a key (Enter, Tab, Escape …), optionally in an element.",
                      _obj({"session": _SESSION, "key": {"type": "string"}, "target": _TARGET}, ["session", "key"])),
    "browser_read": (browser_read, "The page now: URL, title, accessibility outline, requests the policy blocked.",
                     _obj({"session": _SESSION}, ["session"])),
    "browser_screenshot": (browser_screenshot, "Screenshot saved as evidence; returns the image and its evidence ref.",
                           _obj({"session": _SESSION, "name": {"type": "string"}}, ["session"])),
    "test_finish": (test_finish, "Finish the session: a verdict, explanation and evidence refs for every criterion. "
                    "Closes the browser; the item waits for qa-reviewer.",
                    _obj({"session": _SESSION, "criteria": _CRITERIA, "summary": {"type": "string"}}, ["session", "criteria"])),
    "test_abandon": (test_abandon, "Stop a session that cannot go on (environment down, test user missing).",
                     _obj({"session": _SESSION, "reason": {"type": "string"}}, ["session", "reason"])),
    "review_save": (review_save, "The reviewer's final verdict for every criterion of a tested item, with a "
                    "classification (real_bug, test_problem, environment, unclear, none).",
                    _obj({"run": _RUN, "item": _ITEM, "summary": {"type": "string"}, "criteria": {
                        "type": "array", "items": {"type": "object", "properties": {
                            "criterion": {"type": "string"}, "verdict": {"type": "string", "enum": ["passed", "failed", "unverified"]},
                            "classification": {"type": "string", "enum": ["real_bug", "test_problem", "environment", "unclear", "none"]},
                            "explanation": {"type": "string"}}, "required": ["criterion", "verdict", "explanation"]}}},
                         ["run", "item", "criteria"])),
    "bug_draft": (bug_draft, "Draft a Jira bug from a failed, reviewed item (duplicates are checked; the owner files it).",
                  _obj({"run": _RUN, "item": _ITEM, "summary": {"type": "string"},
                        "steps": {"type": "array", "items": {"type": "string"}}, "expected": {"type": "string"},
                        "actual": {"type": "string"}, "criterion": {"type": "string"}, "severity": {"type": "string"}},
                       ["run", "item", "summary", "steps", "expected", "actual"])),
    "kb_propose": (kb_propose, "Propose a knowledge-base update the run proved (the owner approves).",
                   _obj({"title": {"type": "string"}, "text": {"type": "string"},
                         "kind": {"type": "string", "enum": ["new", "drift"]}, "run": _RUN, "item": _ITEM,
                         "jira_keys": {"type": "array", "items": {"type": "string"}},
                         "affects_doc_id": {"type": "string"}}, ["title", "text"])),
    "comment_card": (comment_card, "Draft a Jira comment (for example a re-test result); the owner posts it.",
                     _obj({"key": {"type": "string"}, "comment": {"type": "string"}, "purpose": {"type": "string"},
                           "run": _RUN}, ["key", "comment", "purpose"])),
    "bug_case": (bug_case, "For re-testing a bug: the case that found it (if this team filed it), the ticket, and "
                 "nearby regression-suite cases.", _obj({"bug": {"type": "string"}}, ["bug"])),
    "automation_context": (automation_context, "What to automate a passing case with: workspace, rules, the case, "
                           "and the steps and accessibility outline from its run.",
                           _obj({"run": _RUN, "item": _ITEM}, ["run", "item"])),
    "automation_check": (automation_check, "Check a written spec: code rules, 3 stable runs against the environment "
                         "(credentials injected by the app), and that a broken assertion makes it fail.",
                         _obj({"run": _RUN, "spec": {"type": "string"}, "page_object": {"type": "string"},
                               "role": {"type": "string"}}, ["run", "spec"])),
    "automation_propose": (automation_propose, "Hand checked test files to the owner (pull request or local folder).",
                           _obj({"run": _RUN, "item": _ITEM, "files": {"type": "array", "items": {"type": "string"}}},
                                ["run", "item", "files"])),
    "db_query": (db_query, "Run ONE read-only SQL query (SELECT / WITH / EXPLAIN / SHOW only) against the "
                 "project's test database, signed in as a read-only user (500-row cap); the env is a test "
                 "environment the project has set up for the Database page (e.g. qa). Use it "
                 "before designing cases to find fixtures already in the state the story needs, to prove a "
                 "precondition exists, and after a test to verify the data. It cannot write: create data "
                 "through the app UI/API, never by SQL.",
                 _obj({"env": {"type": "string"}, "sql": {"type": "string"},
                       "database": {"type": "string", "description": "Empty = the project's default database"}},
                      ["env", "sql"])),
    "team_metrics": (team_metrics, "The team's own metrics and release readiness for the last N days.",
                     _obj({"days": {"type": "integer", "minimum": 1, "maximum": 90}}, [])),
    "audit_card": (audit_card, "Send the weekly audit to the owner as a card.",
                   _obj({"summary": {"type": "string"}, "findings": {"type": "array", "items": {"type": "string"}},
                         "suggestions": {"type": "array", "items": {"type": "string"}}},
                        ["summary", "findings", "suggestions"])),
}
