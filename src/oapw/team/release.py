"""Release go/no-go — one page per Jira release for release managers and executives.

For a fix version (e.g. "2026.12") and a test environment it gathers:

  * the release's stories and whether each was tested there, and how the latest run went;
  * open bugs in the release, by priority;
  * the regression suite's latest results on that environment;
  * bug drafts still waiting for the owner.

and turns them into a score and a call. The scoring is plain arithmetic, shown on the page, so the
call can be argued with:

    coverage   30  share of stories with a finished run on the environment
    quality    40  share of those runs' test results that passed
    bugs       20  minus 10 per open blocker/highest, 5 per critical/high, 1 per other open bug
    regression 10  share of suite cases whose last result passed

    GO ≥ 85 with no open blocker and no failed run · CONDITIONAL ≥ 65 · NO-GO below
"""

from __future__ import annotations

import datetime as dt
import html
from typing import Any

from oapw.team import approvals, board, suite
from oapw.team.insights import TESTS

SEVERE = ("blocker", "highest")
HIGH = ("critical", "high")


async def versions(limit: int = 30) -> list[str]:
    """Recent fix versions seen on stories (no extra Jira permission needed)."""
    from oapw.project import current
    from oapw.team.stories import jira_search
    p = current()
    base = (p.stories.jql.split(" ORDER BY")[0] if p else "") or "statusCategory != Done"
    issues, _ = await jira_search(f"fixVersion is not EMPTY AND ({base}) ORDER BY updated DESC", ["fixVersions"], 100)
    if not issues:
        issues, _ = await jira_search("fixVersion is not EMPTY ORDER BY updated DESC", ["fixVersions"], 100)
    seen: list[str] = []
    for i in issues:
        for v in (i.get("fields", {}).get("fixVersions") or []):
            name = v.get("name", "")
            if name and name not in seen:
                seen.append(name)
    return seen[:limit]


def _latest_run(story: str, env: str) -> board.Task | None:
    runs = [t for t in board.list_tasks() if t.source == "jira" and t.source_ref == story and t.env == env]
    return max(runs, key=lambda t: t.created_at) if runs else None


def score(stories: list[dict[str, Any]], bugs: list[dict[str, Any]], regression: dict[str, Any]) -> dict[str, Any]:
    total = len(stories)
    tested = [s for s in stories if s["run"] and s["run"]["status"] in ("done", "failed")]
    passed = sum(s["run"]["passed"] for s in tested)
    results = sum(s["run"]["passed"] + s["run"]["failed"] for s in tested)
    coverage = len(tested) / total if total else 0.0
    quality = passed / results if results else (1.0 if tested else 0.0)
    severe = sum(1 for b in bugs if b["priority"].lower() in SEVERE)
    high = sum(1 for b in bugs if b["priority"].lower() in HIGH)
    other = len(bugs) - severe - high
    bug_points = max(0.0, 20 - 10 * severe - 5 * high - 1 * other)
    reg_rate = regression["passed"] / regression["cases"] if regression["cases"] else 1.0
    parts = {"coverage": round(30 * coverage, 1), "quality": round(40 * quality, 1),
             "bugs": round(bug_points, 1), "regression": round(10 * reg_rate, 1)}
    total_score = round(sum(parts.values()), 1)
    failed_runs = sum(1 for s in tested if s["run"]["failed"])
    if total_score >= 85 and not severe and not failed_runs:
        call = "GO"
    elif total_score >= 65:
        call = "CONDITIONAL"
    else:
        call = "NO-GO"
    reasons = []
    if total and len(tested) < total:
        reasons.append(f"{total - len(tested)} of {total} stories not tested on this environment")
    if failed_runs:
        reasons.append(f"{failed_runs} story run(s) with failed tests")
    if severe:
        reasons.append(f"{severe} open blocker/highest bug(s)")
    if high:
        reasons.append(f"{high} open critical/high bug(s)")
    if regression["failed"]:
        reasons.append(f"{regression['failed']} regression case(s) failing")
    return {"score": total_score, "call": call, "parts": parts, "reasons": reasons,
            "coverage": round(coverage, 3), "pass_rate": round(quality, 3), "tested": len(tested), "story_count": total}


async def report(version: str, env: str) -> dict[str, Any]:
    from oapw.team.envs import load_env
    from oapw.team.stories import FIELDS, jira_search
    env = load_env(env).name                         # refuses production
    v = version.replace('"', "")
    issues, site = await jira_search(f'fixVersion = "{v}" ORDER BY priority DESC, key ASC', FIELDS, 200)
    stories, bugs = [], []
    for i in issues:
        f = i.get("fields", {})
        row = {"key": i["key"], "summary": f.get("summary", ""), "url": f"{site}/browse/{i['key']}",
               "type": (f.get("issuetype") or {}).get("name", ""), "status": (f.get("status") or {}).get("name", ""),
               "done": ((f.get("status") or {}).get("statusCategory") or {}).get("key") == "done",
               "priority": (f.get("priority") or {}).get("name", "")}
        if row["type"].lower() == "bug":
            if not row["done"]:
                bugs.append(row)
            continue
        t = _latest_run(i["key"], env)
        if t:
            tests = [x for x in board.list_items(t.id) if x.agent_type in TESTS]
            row["run"] = {"task": t.id, "status": t.status, "at": t.created_at[:16],
                          "passed": sum(x.verdict == "passed" for x in tests),
                          "failed": sum(x.verdict == "failed" for x in tests),
                          "unverified": sum(x.verdict == "unverified" for x in tests)}
        else:
            row["run"] = None
        stories.append(row)
    from oapw.team.compare import _suite_results
    latest = _suite_results(env)                       # each case's latest result on this environment
    cases = suite.list_cases(include_quarantined=False)
    regression = {"cases": len(cases), "passed": sum(latest.get(c.id) == "passed" for c in cases),
                  "failed": sum(latest.get(c.id) == "failed" for c in cases),
                  "not_run": sum(c.id not in latest for c in cases)}
    env_of = {t.id: t.env for t in board.list_tasks()}
    drafts = [c for c in approvals.list_cards(status="open", kind="bug_draft") if env_of.get(c.task_id) == env]
    return {"version": version, "env": env, "generated": dt.datetime.now().isoformat(timespec="minutes"),
            "stories": stories, "bugs": bugs, "regression": regression, "pending_drafts": len(drafts),
            **score(stories, bugs, regression)}


_CALL_COLOR = {"GO": "#15803d", "CONDITIONAL": "#a16207", "NO-GO": "#b91c1c"}


def to_html(r: dict[str, Any]) -> str:
    e = html.escape
    color = _CALL_COLOR.get(r["call"], "#334155")
    rows = "".join(
        f"<tr><td><a href='{e(s['url'])}'>{e(s['key'])}</a></td><td>{e(s['summary'][:90])}</td><td>{e(s['status'])}</td>"
        + (f"<td>{e(s['run']['task'])} · {s['run']['passed']} passed · {s['run']['failed']} failed · {s['run']['unverified']} unclear</td>"
           if s["run"] else "<td style='color:#b91c1c'>not tested</td>") + "</tr>" for s in r["stories"])
    bug_rows = "".join(f"<tr><td><a href='{e(b['url'])}'>{e(b['key'])}</a></td><td>{e(b['priority'])}</td>"
                       f"<td>{e(b['summary'][:100])}</td><td>{e(b['status'])}</td></tr>" for b in r["bugs"])
    parts = " · ".join(f"{k} {v}" for k, v in r["parts"].items())
    reg = r["regression"]
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Release {e(r['version'])} on {e(r['env'])}</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:1000px;margin:28px auto;padding:0 18px;color:#0f172a}}
.call{{display:inline-block;color:#fff;background:{color};border-radius:10px;padding:6px 16px;font-size:26px;font-weight:700}}
table{{width:100%;border-collapse:collapse;margin:8px 0 20px}}td,th{{border-top:1px solid #e2e8f0;padding:6px 8px;text-align:left;vertical-align:top}}
.muted{{color:#64748b}}.grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:14px 0}}
.tile{{border:1px solid #e2e8f0;border-radius:10px;padding:10px 12px}}.tile b{{font-size:22px;display:block}}
a{{color:#4338ca}}@media print{{a{{color:inherit;text-decoration:none}}}}</style></head><body>
<h1>Release {e(r['version'])} on {e(r['env'])}</h1>
<p class="muted">Generated {e(r['generated'].replace('T', ' '))} by the QA Agent Team.</p>
<p><span class="call">{e(r['call'])}</span> &nbsp; score <b>{r['score']}</b> / 100 <span class="muted">({e(parts)})</span></p>
{"<ul>" + "".join(f"<li>{e(x)}</li>" for x in r["reasons"]) + "</ul>" if r["reasons"] else "<p>No open risks found.</p>"}
<div class="grid"><div class="tile"><b>{r['tested']}/{r['story_count']}</b>stories tested</div>
<div class="tile"><b>{round(r['pass_rate'] * 100)}%</b>test results passing</div>
<div class="tile"><b>{len(r['bugs'])}</b>open bugs in the release</div>
<div class="tile"><b>{reg['passed']}/{reg['cases']}</b>regression cases passing</div></div>
<h2>Stories</h2><table><tr><th>Story</th><th>Summary</th><th>Jira status</th><th>Latest run on {e(r['env'])}</th></tr>{rows or "<tr><td colspan=4>No stories in this release.</td></tr>"}</table>
<h2>Open bugs</h2><table><tr><th>Bug</th><th>Priority</th><th>Summary</th><th>Status</th></tr>{bug_rows or "<tr><td colspan=4>None.</td></tr>"}</table>
<p class="muted">Bug drafts waiting for review: {r['pending_drafts']}. Scoring: coverage 30, quality 40, bugs 20, regression 10.
GO needs 85+ with no open blocker and no failed run; CONDITIONAL 65+.</p></body></html>"""


async def to_pdf(r: dict[str, Any]) -> bytes:
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page()
            await page.route("**/*", lambda route: route.abort())        # render the HTML only: no requests
            await page.set_content(to_html(r), wait_until="domcontentloaded")
            return await page.pdf(format="A4", print_background=True,
                                  margin={"top": "14mm", "bottom": "14mm", "left": "12mm", "right": "12mm"})
        finally:
            await browser.close()
