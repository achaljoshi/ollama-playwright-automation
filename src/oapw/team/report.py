"""Task reports: a structured summary (web page), a self-contained HTML file, and JUnit XML for CI.

Final verdicts come from the Evidence Reviewer where it ran; every criterion links to its evidence
and names the KB sources its expectation came from.
"""

from __future__ import annotations

import base64
import html
import json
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


def _review_for(items: list[board.WorkItem], target_id: str) -> tuple[str, list[dict]]:
    for it in items:
        if it.agent_type == "reviewer" and it.spec.get("target") == target_id and it.evidence_dir:
            path = Path(it.evidence_dir) / "data" / "review.json"
            if path.exists():
                return it.id, json.loads(path.read_text(encoding="utf-8")).get("criteria", [])
    return "", []


def task_summary(task_id: str) -> dict[str, Any]:
    task = board.get_task(task_id)
    if task is None:
        raise KeyError(task_id)
    items = board.list_items(task_id)
    out_items = []
    for it in items:
        evidence_dir = Path(it.evidence_dir) if it.evidence_dir else None
        data: dict[str, Any] = {}
        if evidence_dir and (evidence_dir / "evidence.json").exists():
            data = json.loads((evidence_dir / "evidence.json").read_text(encoding="utf-8"))
        review_id, reviewed = _review_for(items, it.id)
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
            "started_at": it.started_at, "finished_at": it.finished_at,
        })
    tests = [i for i in out_items if i["agent"] in TESTING and i["agent"] != "smoke"]
    counts = {v: sum(1 for i in tests if i["verdict"] == v) for v in ("passed", "failed", "unverified")}
    counts["open"] = sum(1 for i in tests if i["stage"] not in ("done", "failed", "blocked"))
    counts["blocked"] = sum(1 for i in tests if i["stage"] in ("failed", "blocked"))
    cards = [c.__dict__ for c in approvals.list_cards() if c.task_id == task_id]
    return {"task": task.__dict__, "items": out_items, "counts": counts, "cards": cards,
            "events": board.events(task_id)}


# ── HTML ──────────────────────────────────────────────────────────────────────

_COLORS = {"passed": "#15803d", "failed": "#b91c1c", "unverified": "#a16207", "": "#64748b"}


def _img(base: str, ref: str) -> str:
    path = evidence_root() / base / ref
    if not path.exists() or path.stat().st_size > 1_500_000:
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
    c = s["counts"]
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{e(t['id'])} {e(t['title'])}</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#0f172a}}
section{{border:1px solid #e2e8f0;border-radius:10px;padding:12px 16px;margin:14px 0}}
table{{width:100%;border-collapse:collapse}}td{{border-top:1px solid #f1f5f9;padding:8px;vertical-align:top}}
td:first-child{{width:150px}}.v{{color:#fff;border-radius:6px;padding:2px 8px;font-size:12px}}
.ex{{color:#475569;font-size:13px}}.kb{{color:#6d28d9;font-size:12px}}img{{max-width:420px;border:1px solid #e2e8f0;border-radius:6px;margin:6px 6px 0 0}}</style>
</head><body><h1>{e(t['id'])} · {e(t['title'])}</h1>
<p>Environment <b>{e(t['env'])}</b> · status <b>{e(t['status'])}</b> · created {e(t['created_at'])}</p>
<p><b style="color:#15803d">{c['passed']} passed</b> · <b style="color:#b91c1c">{c['failed']} failed</b> ·
<b style="color:#a16207">{c['unverified']} unverified</b> · {c['blocked']} blocked · {c['open']} open</p>
{''.join(rows) or '<p>No test results yet.</p>'}</body></html>"""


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
