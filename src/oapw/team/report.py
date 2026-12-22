"""Task reports: a structured summary (web page), a self-contained HTML file, and JUnit XML for CI.

Final verdicts come from the Evidence Reviewer where it ran; every criterion links to its evidence
and names the KB sources its expectation came from.
"""

from __future__ import annotations

import base64
import html
import json
import re
from pathlib import Path
from typing import Any

from oapw.team import approvals, board
from oapw.team.store import evidence_root

TESTING = ("smoke", "functional", "api", "exploratory", "accessibility",
           "performance", "visual", "security", "cross_browser", "access", "data_access", "contract", "responsive")


def _rel(path: Path) -> str:
    try:
        return path.relative_to(evidence_root()).as_posix()
    except ValueError:
        return ""


def _review_for(items: list[board.WorkItem], target_id: str, old: dict[str, str] | None = None) -> tuple[str, list[dict]]:
    """The latest review of a test that is still current (an earlier attempt's review does not count)."""
    old = old or {}
    for it in reversed(items):
        if it.id in old:
            continue
        if it.agent_type == "reviewer" and it.spec.get("target") == target_id and it.evidence_dir:
            path = Path(it.evidence_dir) / "data" / "review.json"
            if path.exists():
                return it.id, json.loads(path.read_text(encoding="utf-8")).get("criteria", [])
    return "", []


def _item_views(items: list[board.WorkItem]) -> list[dict[str, Any]]:
    """The page-ready view of every work item in a run (criteria, evidence,
    review verdicts folded in). One builder for the run summary and for the
    R11 paging endpoints, so a paged item looks exactly like an unpaged one."""
    old = board.outdated(items)
    out_items = []
    for it in items:
        evidence_dir = Path(it.evidence_dir) if it.evidence_dir else None
        data: dict[str, Any] = {}
        if evidence_dir and (evidence_dir / "evidence.json").exists():
            data = json.loads((evidence_dir / "evidence.json").read_text(encoding="utf-8"))
        review_id, reviewed = _review_for(items, it.id, old)
        by_name = {r["criterion"]: r for r in reviewed}
        base = _rel(evidence_dir) if evidence_dir else ""
        from oapw.team import recordings
        recs = {k: f"/evidence/{_rel(p)}" for k, p in recordings.files(evidence_dir).items()}
        criteria = []
        overrides = it.result.get("overrides", {})
        for c in data.get("criteria", []):
            r = by_name.get(c["criterion"], {})
            o = overrides.get(c["criterion"])
            criteria.append({
                "criterion": c["criterion"],
                "owner": o or None,
                "verdict": o["verdict"] if o else r.get("verdict", c["verdict"]),
                "tester_verdict": c["verdict"],
                "classification": r.get("classification", ""),
                "explanation": r.get("explanation") or c.get("explanation", ""),
                "method": c.get("method", "llm"),
                "kb_refs": c.get("kb_refs", []),
                "evidence": [{"ref": ref, "url": f"/evidence/{base}/{ref}" if base else "",
                              "kind": "image" if ref.endswith(".png") else "file"} for ref in c.get("evidence", [])],
            })
        out_items.append({
            "id": it.id, "agent": it.agent_type, "title": it.title, "stage": it.stage, "verdict": it.verdict,
            "reason": it.reason, "summary": it.result.get("summary", ""), "attempts": it.attempts,
            "case": it.spec.get("case"), "target": it.spec.get("target", ""), "review": review_id,
            "suite_id": it.spec.get("suite_id", ""), "rerun_of": it.spec.get("rerun_of", ""),
            "observations": (it.result.get("data") or {}).get("observations", []),
            "depends_on": it.depends_on, "kb_used": it.result.get("kb_used", []),
            "blocked_requests": data.get("blocked_requests", []), "notes": data.get("notes", []),
            "criteria": criteria, "evidence_base": base, "recordings": recs, "evidence_dir_abs": it.evidence_dir,
            "overrides": it.result.get("overrides", {}), "heal_card": (it.result.get("data") or {}).get("heal_card", ""),
            "started_at": it.started_at, "finished_at": it.finished_at, "outdated": old.get(it.id, ""),
            "spec_phase": it.spec.get("phase", ""),
        })
    return out_items


def task_summary(task_id: str) -> dict[str, Any]:
    task = board.get_task(task_id)
    if task is None:
        raise KeyError(task_id)
    items = board.list_items(task_id)
    out_items = _item_views(items)
    tests = [i for i in out_items if i["agent"] in TESTING and i["agent"] != "smoke"]
    counts = {v: sum(1 for i in tests if i["verdict"] == v) for v in ("passed", "failed", "unverified")}
    counts["open"] = sum(1 for i in tests if i["stage"] not in ("done", "failed", "blocked"))
    counts["blocked"] = sum(1 for i in tests if i["stage"] in ("failed", "blocked"))
    cards = [c.__dict__ for c in approvals.list_cards() if c.task_id == task_id]
    return {"task": task.__dict__, "items": out_items, "counts": counts, "cards": cards,
            "events": board.events(task_id)}


# ── Run-detail paging (R11): the run page loads items and events in pages ────
#
# A big run (T19: 501 items, 2,013 events) used to ship every item — criteria,
# evidence lists and all — in the one run-detail payload (2.5 MB measured).
# The summary now carries the first page of items and the latest events page;
# these helpers serve the rest. Views are still built in full server-side
# (the flow, outcome and record derivations need them all) — only the
# *payload* is paged.

ITEMS_PAGE = 100
EVENTS_PAGE = 200
MAX_PAGE = 500


def _page(offset: int, limit: int, total: int) -> tuple[int, int]:
    return max(0, offset), max(1, min(limit, MAX_PAGE))


def task_items(task_id: str, offset: int = 0, limit: int = ITEMS_PAGE) -> dict[str, Any]:
    """One page of a run's item views, with the run's total."""
    if board.get_task(task_id) is None:
        raise KeyError(task_id)
    views = _item_views(board.list_items(task_id))
    offset, limit = _page(offset, limit, len(views))
    return {"items": views[offset:offset + limit], "total": len(views),
            "offset": offset, "limit": limit}


def task_item(task_id: str, item_id: str) -> dict[str, Any] | None:
    """One item's view (the page fetches it when a case links to an item that
    is not in the pages loaded so far). None when the run has no such item."""
    if board.get_task(task_id) is None:
        raise KeyError(task_id)
    wanted = item_id.upper()
    return next((v for v in _item_views(board.list_items(task_id)) if v["id"] == wanted), None)


def task_events(task_id: str, offset: int = 0, limit: int = EVENTS_PAGE) -> dict[str, Any]:
    """One page of a run's events (offset walks back from the newest), with
    the run's total."""
    if board.get_task(task_id) is None:
        raise KeyError(task_id)
    total = board.event_count(task_id)
    offset, limit = _page(offset, limit, total)
    return {"events": board.events(task_id, limit=limit, offset=offset),
            "total": total, "offset": offset, "limit": limit}


# ── Test record: what was designed for the story, what ran, and the evidence ─────

CASE_AGENTS = ("functional", "api", "cross_browser")


def test_record(task_id: str, summary: dict[str, Any] | None = None) -> dict[str, Any]:
    """Every designed case with what it checks, the items that tested it and each check's result and evidence."""
    s = summary or task_summary(task_id)
    t, items = s["task"], s["items"]
    designers = [i for i in items if i["agent"] == "test_designer"]
    designed: list[dict[str, Any]] = []
    knowledge: list[dict[str, Any]] = []
    conditions: list[dict[str, Any]] = []
    searches: list[dict[str, Any]] = []
    for d in designers:
        it = board.get_item(d["id"])
        data = (it.result.get("data") or {}) if it else {}
        knowledge = data.get("sources") or knowledge          # the latest design's sources and conditions
        conditions = data.get("conditions") or conditions
        searches = data.get("searches") or searches
        for c in data.get("cases") or []:
            if c.get("id") not in {x.get("id") for x in designed}:
                designed.append(c)
    runs_by_case: dict[str, list[dict[str, Any]]] = {}
    for i in items:
        case = i.get("case") or {}
        if i["agent"] in CASE_AGENTS and case.get("id"):
            runs_by_case.setdefault(case["id"], []).append(i)
            if case["id"] not in {x.get("id") for x in designed}:
                designed.append(case)            # cases from the suite or a re-run, not this run's design

    def run_view(i: dict[str, Any]) -> dict[str, Any]:
        return {"item": i["id"], "agent": i["agent"], "stage": i["stage"], "verdict": i["verdict"],
                "summary": i["summary"] or i["reason"], "attempts": i["attempts"], "finished_at": i["finished_at"],
                "recordings": i["recordings"],
                "checks": [{"criterion": c["criterion"], "verdict": c["verdict"], "explanation": c["explanation"],
                            "method": c["method"], "evidence": c["evidence"]} for c in i["criteria"]]}

    def why(runs: list[dict[str, Any]]) -> str:
        """In plain words, why the latest run of a case did not pass."""
        if not runs:
            return "not run yet"
        last = runs[-1]
        if last["verdict"] == "passed":
            return ""
        if last["stage"] not in ("done", "failed", "blocked"):
            return "still running"
        summary = (last["summary"] or "").split(": ", 1)[-1] if ": " in (last["summary"] or "") else last["summary"] or ""
        if summary.startswith(("not run", "not sent")):
            return summary
        parts = []
        steps = re.search(r"(\d+) steps, (\d+) failed", last["summary"] or "")
        if steps and steps.group(2) != "0":
            parts.append(f"{steps.group(2)} of {steps.group(1)} steps failed")
        bad = [ch for ch in last["checks"] if ch["verdict"] != "passed" and ch.get("explanation")]
        if bad:
            parts.append(bad[0]["explanation"])
        return "; ".join(parts) or summary

    data_now = _data_resolver(t)
    cases = []
    for c in designed:
        runs = [run_view(i) for i in runs_by_case.get(c.get("id", ""), [])]
        finished = [r for r in runs if r["stage"] in ("done", "failed", "blocked")]
        verdicts = [r["verdict"] for r in finished]
        result = ("failed" if "failed" in verdicts else "unverified" if "unverified" in verdicts or
                  (finished and "" in verdicts) else "passed" if finished and len(finished) == len(runs)
                  else "running" if runs else "not run")
        cases.append({"id": c.get("id", ""), "title": c.get("title", ""), "type": c.get("type", ""),
                      "role": c.get("role", ""), "preconditions": c.get("preconditions", ""),
                      "steps": c.get("steps", []), "expected": c.get("criteria", []), "api": c.get("api"),
                      "conditions": c.get("conditions", []), "sources": c.get("sources", []),
                      "data": data_now(c), "result": result, "why": why(runs), "runs": runs})
    covered = {cid for c in cases for cid in c["conditions"]}
    for cond in conditions:
        cond["covered_by"] = [c["id"] for c in cases if cond["id"] in c["conditions"]]
    missing: dict[str, dict[str, Any]] = {}
    for c in cases:
        for d in c["data"]:
            if d.get("source") == "missing":
                m = missing.setdefault(d["name"], {"name": d["name"], "about": d.get("about", ""), "cases": []})
                m["about"] = m["about"] or d.get("about", "")
                m["cases"].append(c["id"])
    counts: dict[str, int] = {}
    for k in knowledge:
        counts[k.get("kind", "")] = counts.get(k.get("kind", ""), 0) + 1
    others = [{"item": i["id"], "agent": i["agent"], "title": i["title"], "stage": i["stage"],
               "verdict": i["verdict"], "summary": i["summary"] or i["reason"],
               "checks": [{"criterion": c["criterion"], "verdict": c["verdict"], "evidence": c["evidence"]}
                          for c in i["criteria"]]}
              for i in items if i["agent"] in TESTING and i["agent"] not in CASE_AGENTS]
    design_note = ""
    if not designed and designers:
        last = designers[-1]
        design_note = (f"No test cases were designed: {last['reason'] or last['summary']}"
                       if last["stage"] in ("failed", "blocked") else "Test design is still running.")
    return {"task": t["id"], "story": t.get("source_ref") or t["title"], "title": t["title"], "env": t["env"],
            "status": t["status"], "created_at": t["created_at"], "counts": s["counts"],
            "design_note": design_note, "cases": cases, "other_checks": others,
            "knowledge": knowledge, "knowledge_counts": counts, "conditions": conditions,
            "uncovered": [c["id"] for c in conditions if c["id"] not in covered],
            "missing_data": list(missing.values()), "searches": searches, "cost": _cost(t["id"])}


def _cost(task_id: str) -> dict[str, Any] | None:
    """Model tokens and dollars spent on this run (cloud providers), or None when nothing was recorded."""
    try:
        from oapw.llm import usage
        got = usage.totals(task=task_id)
    except Exception:
        return None
    return got if got.get("calls") else None


def _data_resolver(task: dict[str, Any]):
    """Each case's test data as it stands now (values saved after the design are shown as saved)."""
    from oapw.project import current
    from oapw.team import case_data
    from oapw.team.agents.models import TestCase
    from oapw.team.agents.testdata import setup_vars
    project = current()
    setup = setup_vars(task["id"])
    known = project.known_for(task["env"]) if project else {}

    def now(c: dict[str, Any]) -> list[dict[str, Any]]:
        if not c.get("data"):
            return []
        try:
            case = case_data.resolve(TestCase.model_validate(c), env=task["env"], setup=setup, known=known,
                                     run_tag=f"qa-{task['id'].lower()}")
        except Exception:
            return list(c.get("data") or [])
        return [d.model_dump() for d in case.data]
    return now


def test_record_markdown(rec: dict[str, Any]) -> str:
    out = [f"# Test record: {rec['story']} · {rec['title']}", "",
           f"Run {rec['task']} on **{rec['env']}** · status {rec['status']} · created {rec['created_at']}", ""]
    if rec["design_note"]:
        out += [f"> {rec['design_note']}", ""]
    if rec.get("knowledge"):
        out += ["## Knowledge used", ""] + [f"- [{k.get('tag', '')}] {k.get('kind', '')}: {k.get('title', '')}"
                                            + (f" — {k['url']}" if k.get("url") else "")
                                            + (f" ({k['ref']})" if k.get("ref") and k.get("kind") == "code" else "")
                                            for k in rec["knowledge"]] + [""]
    if rec.get("conditions"):
        out += ["## Test conditions", ""] + [
            f"- {c['id']} [{c.get('category', '')}] {c['text']} — "
            + (f"covered by {', '.join(c.get('covered_by') or [])}" if c.get("covered_by") else "**not covered**")
            + f" (sources: {', '.join(s['tag'] for s in c.get('sources', [])) or 'none'})"
            for c in rec["conditions"]] + [""]
    if rec.get("missing_data"):
        out += ["## Test data needed", ""] + [f"- {m['name']}: {m['about'] or '—'} (for {', '.join(m['cases'])})"
                                              for m in rec["missing_data"]] + [""]
    for c in rec["cases"]:
        out += [f"## {c['id']} {c['title']} — {c['result'].upper()}",
                f"Type: {c['type']}" + (f" · as {c['role']}" if c["role"] else ""), ""]
        if c["why"]:
            out += [f"Why: {c['why']}", ""]
        if c.get("sources"):
            out += ["Based on: " + "; ".join(f"{s.get('tag', '')} {s.get('title', '')}".strip() for s in c["sources"]), ""]
        if c.get("conditions"):
            out += ["Covers conditions: " + ", ".join(c["conditions"]), ""]
        if c.get("data"):
            out += ["Test data:"] + [f"- {d['name']} = " + (f"`{d['value']}`" if d.get("source") != "missing" else "**missing**")
                                     + f" ({d.get('source', '')}{': ' + d['about'] if d.get('about') else ''})"
                                     for d in c["data"]] + [""]
        if c["preconditions"]:
            out += [f"Preconditions: {c['preconditions']}", ""]
        if c["steps"]:
            out += ["Steps:"] + [f"{n}. {x}" for n, x in enumerate(c["steps"], 1)] + [""]
        if c["api"]:
            a = c["api"]
            out += [f"API: `{a.get('method', '')} {a.get('path', '')}` → expect {a.get('expected_status', '')}", ""]
        if c["expected"]:
            out += ["Expected:"] + [f"- {x}" for x in c["expected"]] + [""]
        for r in c["runs"]:
            out += [f"Tested by {r['item']} ({r['agent']}): **{r['verdict'] or r['stage']}** — {r['summary']}"]
            out += [f"- [{ch['verdict'] or '—'}] {ch['criterion']} (evidence: "
                    + (", ".join(e["ref"] for e in ch["evidence"]) or "none") + ")" for ch in r["checks"]]
            out.append("")
        if not c["runs"]:
            out += ["Not run yet.", ""]
    if rec["other_checks"]:
        out += ["## Other checks", ""]
        out += [f"- {o['item']} {o['agent']}: **{o['verdict'] or o['stage']}** — {o['summary']}" for o in rec["other_checks"]]
    return "\n".join(out).rstrip() + "\n"


def save_test_record(task_id: str) -> Path:
    """Keep the record next to the run's evidence (rewritten as the run progresses)."""
    rec = test_record(task_id)
    folder = evidence_root() / task_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "test-record.json").write_text(json.dumps(rec, indent=2), encoding="utf-8")
    (folder / "test-record.md").write_text(test_record_markdown(rec), encoding="utf-8")
    return folder


# ── HTML ──────────────────────────────────────────────────────────────────────

_COLORS = {"passed": "#15803d", "failed": "#b91c1c", "unverified": "#a16207", "": "#64748b"}


def _img(base: str, ref: str) -> str:
    root = evidence_root().resolve()
    path = (root / base / ref).resolve()
    # Issue #19: a crafted ref must not embed files outside the evidence root.
    if not path.is_relative_to(root) or not path.exists() or path.stat().st_size > 1_500_000:
        return ""
    b64 = base64.b64encode(path.read_bytes()).decode()
    return f'<img src="data:image/png;base64,{b64}" alt="{html.escape(ref)}">'


def html_report(task_id: str) -> str:
    s = task_summary(task_id)
    t, e = s["task"], html.escape
    rows = []
    for it in s["items"]:
        if it["agent"] not in TESTING:
            continue
        crit = "".join(
            f'<tr><td><b style="color:{_COLORS.get(c["verdict"], "#64748b")}">{e(c["verdict"] or "—")}</b>'
            f'{" · " + e(c["classification"]) if c["classification"] not in ("", "none") else ""}</td>'
            f'<td>{e(c["criterion"])}<div class="ex">{e(c["explanation"][:600])}</div>'
            + (f'<div class="kb">KB: {e(", ".join(c["kb_refs"][:4]))}</div>' if c["kb_refs"] else "")
            + "".join(_img(it["evidence_base"], ev["ref"])
                      for ev in [x for x in c["evidence"] if x["kind"] == "image"][:2])
            + "</td></tr>"
            for c in it["criteria"]
        )
        rows.append(
            f'<section><h3><span class="v" style="background:{_COLORS.get(it["verdict"], "#64748b")}">'
            f'{e(it["verdict"] or it["stage"])}</span> {e(it["id"])} · {e(it["agent"])} · {e(it["title"])}</h3>'
            f'<p class="ex">{e(it["summary"] or it["reason"])}</p><table>{crit}</table></section>'
        )
    rec = test_record(task_id, s)
    case_rows = "".join(
        f'<tr><td><b>{e(x["id"])}</b> {e(x["title"])}<div class="ex">{e(x["type"])}'
        f'{" · as " + e(x["role"]) if x["role"] else ""}</div>'
        + (f'<div class="kb">Based on: {e(", ".join((s.get("tag", "") + " " + s.get("title", "")).strip() for s in x["sources"]))}</div>'
           if x.get("sources") else '<div class="kb">No source cited</div>')
        + '</td>'
        f'<td>{"<ol>" + "".join(f"<li>{e(st)}</li>" for st in x["steps"]) + "</ol>" if x["steps"] else ""}'
        + (f'<div class="mono">{e(x["api"].get("method", ""))} {e(x["api"].get("path", ""))}</div>' if x["api"] else "")
        + ("".join(f'<div class="ex">Data: <b>{e(d["name"])}</b> = '
                   + (f'<span class="mono">{e(d["value"])}</span>' if d.get("source") != "missing" else '<b style="color:#b91c1c">missing</b>')
                   + f' ({e(d.get("source", ""))})</div>' for d in x.get("data") or []))
        + f'</td><td><ul>{"".join(f"<li>{e(ex)}</li>" for ex in x["expected"])}</ul></td>'
        f'<td><b style="color:{_COLORS.get(x["result"], "#64748b")}">{e(x["result"])}</b>'
        f'<div class="ex">{e(x["why"])}</div></td></tr>'
        for x in rec["cases"])
    cases_html = (
        "<h2>Test cases designed for this story</h2>"
        + (f'<p class="ex">{e(rec["design_note"])}</p>' if rec["design_note"] else "")
        + (('<p class="ex">Knowledge used: ' + e(", ".join(
            f"{n} {k}" for k, n in rec["knowledge_counts"].items())) + "</p>") if rec.get("knowledge_counts") else "")
        + (f'<p class="ex">Test data needed: {e("; ".join(m["name"] + (" (" + m["about"] + ")" if m["about"] else "") for m in rec["missing_data"]))}</p>'
           if rec.get("missing_data") else "")
        + (f'<table class="cases"><tr><th>Case</th><th>Steps</th><th>Expected</th><th>Result</th></tr>{case_rows}</table>'
           if case_rows else "")
        + "<h2>Results and evidence</h2>")
    c = s["counts"]
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{e(t['id'])} {e(t['title'])}</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#0f172a}}
section{{border:1px solid #e2e8f0;border-radius:10px;padding:12px 16px;margin:14px 0}}
table{{width:100%;border-collapse:collapse}}td{{border-top:1px solid #f1f5f9;padding:8px;vertical-align:top}}
td:first-child{{width:150px}}.v{{color:#fff;border-radius:6px;padding:2px 8px;font-size:12px}}
.ex{{color:#475569;font-size:13px}}table.cases td:first-child{{width:260px}}th{{text-align:left;padding:8px;color:#475569}}
.mono{{font-family:ui-monospace,monospace;font-size:12px}}ol,ul{{margin:0;padding-left:18px}}.kb{{color:#6d28d9;font-size:12px}}img{{max-width:420px;border:1px solid #e2e8f0;border-radius:6px;margin:6px 6px 0 0}}</style>
</head><body><h1>{e(t['id'])} · {e(t['title'])}</h1>
<p>Environment <b>{e(t['env'])}</b> · status <b>{e(t['status'])}</b> · created {e(t['created_at'])}</p>
<p><b style="color:#15803d">{c['passed']} passed</b> · <b style="color:#b91c1c">{c['failed']} failed</b> ·
<b style="color:#a16207">{c['unverified']} unverified</b> · {c['blocked']} blocked · {c['open']} open</p>
{cases_html}{''.join(rows) or '<p>No test results yet.</p>'}</body></html>"""


def junit(task_id: str) -> str:
    s = task_summary(task_id)
    e = html.escape
    cases = []
    for it in s["items"]:
        if it["agent"] not in TESTING:
            continue
        for c in it["criteria"] or [{"criterion": it["title"], "verdict": it["verdict"], "explanation": it["reason"]}]:
            name = e(f"{it['id']} {it['title']} :: {c['criterion']}"[:250], quote=True)
            if c["verdict"] == "failed":
                body = f'<failure message="{e(c.get("explanation", "")[:300], quote=True)}"/>'
            elif c["verdict"] != "passed":
                body = f'<skipped message="{e(c.get("verdict") or "not run", quote=True)}"/>'
            else:
                body = ""
            cases.append(f'  <testcase classname="{e(it["agent"])}" name="{name}">{body}</testcase>')
    failures = sum('<failure' in x for x in cases)
    skipped = sum('<skipped' in x for x in cases)
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="{e(s["task"]["title"], quote=True)}" '
            f'tests="{len(cases)}" failures="{failures}" skipped="{skipped}">\n' + "\n".join(cases) + "\n</testsuite>\n")
