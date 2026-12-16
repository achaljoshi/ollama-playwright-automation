"""Compare two environments — catches configuration and data drift before a release.

For two test environments (say QA and UAT) it opens the same pages in each, signed in as the same
role, and compares what a tester would notice: does the page load, where does it end up, its title
and headings, the menu, script errors, load time, and the build (front-end bundle names or version).
It also lines up the latest result of every regression case in each environment.

Each environment gets its own browser context with its own policy, so production stays blocked and
nothing is written. No model is involved.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from typing import Any
from urllib.parse import urlparse

from oapw.team import board, ledger
from oapw.team.store import team_dir

_PAGE_JS = """() => ({
  title: document.title.trim().slice(0, 120),
  headings: [...document.querySelectorAll('h1, h2')].map(h => h.innerText.trim().replace(/\\s+/g, ' ').slice(0, 80)).filter(Boolean).slice(0, 12),
  scripts: [...document.querySelectorAll('script[src]')].map(s => new URL(s.src, location.href).pathname).sort(),
})"""


def _dir():
    d = team_dir() / "compare"
    d.mkdir(exist_ok=True)
    return d


async def _snapshot(env_name: str, paths: list[str], role: str, log) -> dict[str, Any]:
    from oapw.core.browser import managed_browser
    from oapw.project import current
    from oapw.team.agents.access import _NAV_JS
    from oapw.team.agents.common import LoginError, pick_persona, secret_for, sign_in
    from oapw.team.envs import load_env
    from oapw.team.policy import Policy
    env = load_env(env_name)
    project = current()
    out: dict[str, Any] = {"env": env.name, "pages": {}, "signed_in_as": ""}
    async with managed_browser(headless=True) as browser:
        async with browser.new_context() as context:
            policy = Policy(env=env, agent="compare")
            await policy.install(context)
            page = await context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)[:160]))
            persona = pick_persona(project, env.name, role) if project else None
            if project and persona and secret_for(project, persona):
                try:
                    await sign_in(page, env, persona, secret_for(project, persona), project.login)
                    out["signed_in_as"] = f"{persona.name} ({persona.role})"
                except LoginError as exc:
                    out["signed_in_as"] = f"sign-in failed: {exc}"
            for path in paths:
                url = env.web_url.rstrip("/") + "/" + path.lstrip("/") if path != "/" else env.web_url
                errors.clear()
                start = time.monotonic()
                row: dict[str, Any] = {}
                try:
                    resp = await page.goto(url, wait_until="load", timeout=30000)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=8000)
                    except Exception:
                        pass
                    row["status"] = resp.status if resp else 0
                    row["ms"] = round((time.monotonic() - start) * 1000)
                    row["final"] = urlparse(page.url).path or "/"
                    row.update(await page.evaluate(_PAGE_JS))
                    row["menu"] = sorted({n["text"] for n in await page.evaluate(_NAV_JS)})[:40]
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                row["errors"] = list(errors)
                out["pages"][path] = row
                log(f"{env.name} {path}: {row.get('status', row.get('error'))}")
    return out


def _suite_results(env: str) -> dict[str, str]:
    """Latest verdict per regression case on an environment."""
    latest: dict[str, tuple[str, str]] = {}
    tasks = {t.id: t for t in board.list_tasks() if t.env == env}
    for it in board.list_items():
        sid = it.spec.get("suite_id")
        if sid and it.task_id in tasks and it.verdict and not it.spec.get("rerun"):
            if sid not in latest or it.finished_at > latest[sid][1]:
                latest[sid] = (it.verdict, it.finished_at)
    return {k: v[0] for k, v in latest.items()}


def diff(a: dict[str, Any], b: dict[str, Any]) -> list[dict[str, Any]]:
    """Differences per page: [{page, what, a, b, severity}]."""
    out = []
    for path in a["pages"]:
        pa, pb = a["pages"][path], b["pages"].get(path, {})

        def add(what: str, va: Any, vb: Any, severity: str = "info", page: str = path) -> None:
            out.append({"page": page, "what": what, "a": va, "b": vb, "severity": severity})

        if pa.get("error") or pb.get("error"):
            if bool(pa.get("error")) != bool(pb.get("error")):
                add("loads", pa.get("error") or f"HTTP {pa.get('status')}", pb.get("error") or f"HTTP {pb.get('status')}", "high")
            continue
        if (pa.get("status", 0) >= 400) != (pb.get("status", 0) >= 400) or pa.get("status") != pb.get("status"):
            add("HTTP status", pa.get("status"), pb.get("status"), "high" if max(pa.get("status", 0), pb.get("status", 0)) >= 400 else "info")
        if pa.get("final") != pb.get("final"):
            add("ends up at", pa.get("final"), pb.get("final"), "medium")
        if pa.get("title") != pb.get("title"):
            add("title", pa.get("title"), pb.get("title"), "low")
        if pa.get("headings") != pb.get("headings"):
            add("headings", ", ".join(sorted(set(pa.get("headings", [])) - set(pb.get("headings", []))))[:200] or "—",
                ", ".join(sorted(set(pb.get("headings", [])) - set(pa.get("headings", []))))[:200] or "—", "medium")
        ma, mb = set(pa.get("menu", [])), set(pb.get("menu", []))
        if ma != mb:
            add("menu items only here", ", ".join(sorted(ma - mb))[:200] or "—", ", ".join(sorted(mb - ma))[:200] or "—", "medium")
        if bool(pa.get("errors")) != bool(pb.get("errors")):
            add("script errors", len(pa.get("errors", [])), len(pb.get("errors", [])), "high")
        sa, sb = set(pa.get("scripts", [])), set(pb.get("scripts", []))
        if sa != sb:
            add("front-end build (script bundles)", f"{len(sa - sb)} of {len(sa)} only here",
                f"{len(sb - sa)} of {len(sb)} only here", "info")
        ta, tb = pa.get("ms", 0), pb.get("ms", 0)
        if ta and tb and max(ta, tb) > 1.5 * min(ta, tb) and abs(ta - tb) > 800:
            add("load time (ms)", ta, tb, "low")
    return out


async def run(env_a: str, env_b: str, paths: list[str] | None = None, role: str = "", log=print) -> dict[str, Any]:
    from oapw.project import current
    from oapw.team import deploys
    if env_a == env_b:
        raise ValueError("Pick two different environments.")
    project = current()
    pages = ["/"] + [p for p in (paths if paths is not None else (project.key_pages if project else [])) if p.strip() and p != "/"]
    pages = pages[:12]
    a = await _snapshot(env_a, pages, role, log)
    b = await _snapshot(env_b, pages, role, log)
    versions = {}
    for e in (env_a, env_b):
        try:
            versions[e] = (await deploys.read_version(e))[0]
        except Exception as exc:
            versions[e] = f"unknown ({str(exc)[:60]})"
    ra, rb = _suite_results(env_a), _suite_results(env_b)
    suite_diff = [{"case": sid, "a": ra.get(sid, "not run"), "b": rb.get(sid, "not run")}
                  for sid in sorted(set(ra) | set(rb), key=lambda x: int(x[1:]) if x[1:].isdigit() else 0)
                  if ra.get(sid) != rb.get(sid)]
    result = {"id": dt.datetime.now().strftime("%Y%m%d-%H%M%S"), "at": dt.datetime.now().isoformat(timespec="seconds"),
              "a": env_a, "b": env_b, "role": role, "pages": pages, "versions": versions,
              "signed_in": {env_a: a["signed_in_as"], env_b: b["signed_in_as"]},
              "differences": diff(a, b), "suite": suite_diff, "raw": {env_a: a["pages"], env_b: b["pages"]}}
    (_dir() / f"{result['id']}.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    ledger.log("compare", "compared", f"{env_a} vs {env_b}: {len(result['differences'])} difference(s)")
    return result


def history(limit: int = 20) -> list[dict[str, Any]]:
    out = []
    for f in sorted(_dir().glob("*.json"), reverse=True)[:limit]:
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        out.append({k: r[k] for k in ("id", "at", "a", "b", "role")} | {"differences": len(r["differences"]),
                                                                       "suite": len(r["suite"])})
    return out


def get(result_id: str) -> dict[str, Any]:
    path = _dir() / f"{result_id}.json"
    if not path.is_file() or path.parent != _dir():
        raise KeyError(result_id)
    return json.loads(path.read_text(encoding="utf-8"))
