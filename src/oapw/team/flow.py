"""The run-flow view: a story's journey as seven plain-language stages.

The run page used to open on the dispatcher's job board (one card per agent job), which says
nothing about where the *testing* stands. This module derives the user-facing flow —

    Readiness → Test design → Your approval → Execution → Evidence review → Verdict → Defect drafts

— from the run's own records only: its work items, its test record, its approval cards, the
design file saved for its story, and the filed-bugs ledger. Every stage is computed from what
actually exists; a stage the app has no record of says so ("not recorded") instead of guessing.
That matters for Muse-hosted runs, where parts of the journey (a readiness chat, a design
agreed with the owner, defects filed to a staging board by hand) happen outside the app: the flow
shows the app's record, honestly labelled, never an invented state.

Cheap by construction (audit F15): no KB loads, no evidence-file reads — just the run's rows,
the cards table, and the small designs folder (cached on its mtime).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from oapw.team import approvals, board
from oapw.team.store import connect

STAGE_TITLES = (
    ("readiness", "Readiness"),
    ("design", "Test design"),
    ("approval", "Your approval"),
    ("execution", "Execution"),
    ("evidence_review", "Evidence review"),
    ("verdict", "Verdict"),
    ("defects", "Defect drafts"),
)

# Stage states the page renders: done · in_progress · waiting · blocked · not_started · not_recorded
LIVE_STAGES = ("queued", "running", "gate", "review", "needs_answer")
TERMINAL_STAGES = ("done", "failed", "blocked")
CASE_AGENTS = ("functional", "api", "cross_browser")   # same set report.test_record uses
FINAL_RESULTS = ("passed", "failed", "unverified")


def _stage(key: str, state: str, summary: str, counts: dict[str, int] | None = None) -> dict[str, Any]:
    return {"key": key, "title": dict(STAGE_TITLES)[key], "state": state,
            "summary": summary, "counts": counts or {}}


def _tally(pairs: list[tuple[str, int]]) -> str:
    return " · ".join(f"{n} {label}" for label, n in pairs if n)


# ── Design files (the Muse-hosted design record) ────────────────────────────

_design_cache: dict[tuple[str, str], tuple[int, dict[str, Any] | None]] = {}


def _readiness_of(summary: str) -> str:
    m = re.search(r"[Rr]eadiness:\s*([^.;]+)", summary or "")
    return m.group(1).strip() if m else ""


def _fmt_saved(saved: str) -> str:
    m = re.match(r"^(\d{4})(\d{2})(\d{2})(?:-|$)", saved or "")
    if m:   # 20261222-133334 or a bare 20261220 → 2026-12-22 / 2026-12-20
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return (saved or "")[:10]


def load_design(source_ref: str, folder: Path | None = None) -> dict[str, Any] | None:
    """The latest saved design for a story ref, from the project's designs folder.

    Design JSONs carry their story in a ``story`` field that matches the task's source_ref
    (ABC-123, SMOKE-REGRESSION, NIGHTLY-20260101 all do). Returns None when the app holds
    no design for the story — the flow then says exactly that.
    """
    if not source_ref:
        return None
    if folder is None:
        from oapw.project import current
        project = current()
        if project is None:
            return None
        folder = Path(project.folder) / "designs"
    if not folder.is_dir():
        return None
    try:
        mtime = folder.stat().st_mtime_ns
    except OSError:
        return None
    key = (str(folder), source_ref)
    if _design_cache.get(key, (0, None))[0] == mtime and key in _design_cache:
        return _design_cache[key][1]
    best: dict[str, Any] | None = None
    for path in folder.glob("*.json"):
        if path.name.endswith(".sources.json"):
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("story") != source_ref:
            continue
        cand = {"cases": len(data.get("cases") or []), "saved": _fmt_saved(str(data.get("saved", ""))),
                "readiness": _readiness_of(str(data.get("summary", ""))),
                "open_questions": len(data.get("open_questions") or []),
                "file": path.name, "_saved_raw": str(data.get("saved", ""))}
        if best is None or cand["_saved_raw"] > best["_saved_raw"]:
            best = cand
    if best is not None:
        best.pop("_saved_raw", None)
    _design_cache[key] = (mtime, best)
    return best


def filed_for(task_id: str) -> list[dict[str, Any]]:
    """Bugs the app itself filed for this run (defects filed by hand happen outside the app;
    those are not in this ledger and the flow does not claim them)."""
    conn = connect()
    try:
        rows = conn.execute("SELECT key, filed_at FROM filed_bugs WHERE task_id=? ORDER BY filed_at",
                            (task_id,)).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


# ── The stage derivations ─────────────────────────────────────────────────────

def _readiness(items: list[dict], design: dict | None) -> dict[str, Any]:
    reviewers = [i for i in items if i["agent"] == "story_reviewer"]
    if reviewers:
        done = [i for i in reviewers if i["stage"] == "done"]
        if done:
            note = (done[-1].get("summary") or done[-1].get("reason") or "").strip()
            return _stage("readiness", "done",
                          f"Checked before the design. {note}" if note else "Checked before the design.",
                          {"checks": len(reviewers)})
        if any(i["stage"] in LIVE_STAGES for i in reviewers):
            return _stage("readiness", "in_progress", "The story is being checked for readiness.",
                          {"checks": len(reviewers)})
        return _stage("readiness", "blocked", "The readiness check did not complete.",
                      {"checks": len(reviewers)})
    if design and design.get("readiness"):
        phrase = design["readiness"]
        state = "blocked" if phrase.lower().startswith("not ready") else "done"
        summary = f"Checked before the design: {phrase}."
        if design.get("open_questions"):
            summary += f" {design['open_questions']} open question(s) were recorded with the design."
        return _stage("readiness", state, summary, {"open_questions": design.get("open_questions", 0)})
    return _stage("readiness", "not_recorded", "No readiness check is recorded in the app for this run.")


def _design(items: list[dict], record: dict, design: dict | None) -> dict[str, Any]:
    if design is not None:
        n = design["cases"]
        when = f" (saved {design['saved']})" if design.get("saved") else ""
        summary = (f"{n} test case(s) were designed and saved in the app{when}."
                   if n else f"A design was saved in the app{when}, with no test cases in it.")
        return _stage("design", "done", summary, {"cases": n})
    designers = [i for i in items if i["agent"] == "test_designer"]
    n_cases = len(record.get("cases") or [])
    if designers:
        if any(i["stage"] in LIVE_STAGES for i in designers):
            return _stage("design", "in_progress", "Test cases are being designed.", {"cases": n_cases})
        if any(i["stage"] == "done" for i in designers):
            return _stage("design", "done", f"{n_cases} test case(s) were designed.", {"cases": n_cases})
        note = record.get("design_note") or "The test design did not complete."
        return _stage("design", "blocked", note, {"cases": n_cases})
    if n_cases:
        return _stage("design", "done",
                      f"{n_cases} test case(s) are in the run's record (no separate design was saved).",
                      {"cases": n_cases})
    if record.get("design_note"):
        return _stage("design", "blocked", record["design_note"], {"cases": 0})
    return _stage("design", "not_recorded", "No test design is recorded for this run.", {"cases": 0})


def _is_design_card(card: dict) -> bool:
    return card.get("kind") == "question" and "design" in (card.get("title") or "").lower()


def _approval(cards: list[dict], design: dict | None, items: list[dict]) -> dict[str, Any]:
    dcards = [c for c in cards if _is_design_card(c)]
    open_dc = [c for c in dcards if c.get("status") == "open"]
    if open_dc:
        return _stage("approval", "waiting",
                      "The test design is waiting for your approval.",
                      {"waiting": len(open_dc)})
    answered = [c for c in dcards if c.get("status") != "open"]
    if answered:
        last = answered[-1]
        options = last.get("options") or []
        answer = last.get("answer") or 0
        label = options[answer - 1] if 1 <= answer <= len(options) else ""
        summary = f"You answered the design review: “{label}”." if label else "You answered the design review."
        return _stage("approval", "done", summary, {"waiting": 0})
    if design is not None or any(i["agent"] == "test_designer" for i in items):
        return _stage("approval", "not_recorded",
                      "No approval is recorded in the app for this run — the design was settled outside this page.")
    return _stage("approval", "not_started", "No design approval has been asked for yet.")


def _execution(items: list[dict], record: dict) -> tuple[dict[str, Any], dict[str, int]]:
    cases = record.get("cases") or []
    others = record.get("other_checks") or []
    by_result = {r: sum(1 for c in cases if c.get("result") == r) for r in (*FINAL_RESULTS, "running", "not run")}
    fin_cases = sum(by_result[r] for r in FINAL_RESULTS)
    fin_others = sum(1 for o in others if o.get("stage") in TERMINAL_STAGES)
    live_others = sum(1 for o in others if o.get("stage") in LIVE_STAGES)
    # Case-agent work that never joined a designed case (e.g. externally driven registrations):
    # it still counts as execution, finished or not.
    run_item_ids = {r.get("item") for c in cases for r in c.get("runs") or []}
    orphans = [i for i in items if i["agent"] in CASE_AGENTS and i["id"] not in run_item_ids
               and not i.get("outdated")]
    fin_orphans = sum(1 for i in orphans if i["stage"] in TERMINAL_STAGES)
    live_orphans = sum(1 for i in orphans if i["stage"] in LIVE_STAGES)
    total = len(cases) + len(others) + len(orphans)
    finished = fin_cases + fin_others + fin_orphans
    live = by_result["running"] + live_others + live_orphans
    unfinished = total - finished - live
    counts = {"cases": len(cases), "cases_finished": fin_cases, "passed": by_result["passed"],
              "failed": by_result["failed"], "unverified": by_result["unverified"],
              "checks": total, "checks_finished": finished, "still_open": live + by_result["not run"]}
    if total == 0:
        return _stage("execution", "not_recorded",
                      "No test execution is recorded in the app for this run.", counts), by_result
    if cases:
        summary = (f"{fin_cases} of {len(cases)} cases finished · "
                   + _tally([("passed", by_result["passed"]), ("failed", by_result["failed"]),
                             ("unverified", by_result["unverified"])])
                   + (f" · {by_result['running']} still open" if by_result["running"] else "")
                   + (f" · {by_result['not run']} not run" if by_result["not run"] else ""))
        if total > len(cases) and finished < total:
            summary += f" · {finished} of {total} checks finished overall"
            if unfinished:
                summary += f" · {unfinished} never finished"
    else:
        fin_verdicts = {v: sum(1 for o in others if o.get("stage") in TERMINAL_STAGES and o.get("verdict") == v)
                        for v in FINAL_RESULTS}
        summary = (f"{finished} of {total} checks finished"
                   + (" · " + _tally([(v, fin_verdicts[v]) for v in FINAL_RESULTS]) if any(fin_verdicts.values()) else "")
                   + (f" · {live} still open" if live else "")
                   + (f" · {unfinished} never finished" if unfinished else ""))
    if live:
        state = "in_progress"
    elif unfinished == 0:
        state = "done"
    elif finished:
        state = "blocked"
    else:
        state = "blocked" if any(i["stage"] in ("blocked", "failed") for i in orphans) or \
            any(o.get("stage") in ("blocked", "failed") for o in others) else "not_started"
    return _stage("execution", state, summary, counts), by_result


def _evidence_review(items: list[dict]) -> dict[str, Any]:
    reviewers = [i for i in items if i["agent"] == "reviewer"]
    evidence_files = sum(len(c.get("evidence") or []) for i in items for c in i.get("criteria") or [])
    if not reviewers:
        summary = "No double-check of the results is recorded in the app."
        if evidence_files:
            summary += f" {evidence_files} evidence file(s) were captured with the checks."
        return _stage("evidence_review", "not_recorded", summary, {"evidence_files": evidence_files})
    checked = sum(1 for i in reviewers if i.get("verdict"))
    pending = sum(1 for i in reviewers if i["stage"] in LIVE_STAGES)
    leftover = sum(1 for i in reviewers if i["stage"] in TERMINAL_STAGES and not i.get("verdict"))
    summary = f"{checked} of {len(reviewers)} results were double-checked"
    if leftover:
        summary += f" · {leftover} double-check(s) never completed"
    if evidence_files:
        summary += f" · {evidence_files} evidence file(s) attached to the checks"
    state = "in_progress" if pending else "blocked" if leftover else "done"
    return _stage("evidence_review", state, summary + ".",
                  {"reviews": len(reviewers), "checked": checked, "evidence_files": evidence_files})


def _verdict(task: dict, execution: dict, by_result: dict[str, int], record: dict) -> dict[str, Any]:
    closure = (task.get("plan") or {}).get("closure") or {}
    if closure:
        when = str(closure.get("closed_at", ""))[:10]
        tally = str(closure.get("tally", "")).strip()
        summary = f"Run closed {when}" if when else "Run closed"
        summary += f" — {tally}." if tally else "."
        return _stage("verdict", "done", summary,
                      {"passed": by_result["passed"], "failed": by_result["failed"],
                       "unverified": by_result["unverified"]})
    cases = record.get("cases") or []
    others = record.get("other_checks") or []
    tally = _tally([("passed", by_result["passed"]), ("failed", by_result["failed"]),
                    ("unverified", by_result["unverified"])])
    if execution["state"] == "done" and (cases or others):
        if not tally:
            fin = {v: sum(1 for o in others if o.get("stage") in TERMINAL_STAGES and o.get("verdict") == v)
                   for v in FINAL_RESULTS}
            tally = _tally([(v, fin[v]) for v in FINAL_RESULTS])
        return _stage("verdict", "done", f"All checks finished — {tally}." if tally else "All checks finished.",
                      {"passed": by_result["passed"], "failed": by_result["failed"],
                       "unverified": by_result["unverified"]})
    if tally or others:
        return _stage("verdict", "in_progress",
                      f"Results so far: {tally} — no final verdict is recorded yet." if tally
                      else "Checks have run — no final verdict is recorded yet.",
                      {"passed": by_result["passed"], "failed": by_result["failed"],
                       "unverified": by_result["unverified"]})
    return _stage("verdict", "not_started", "No verdict yet — nothing has finished.",
                  {"passed": 0, "failed": 0, "unverified": 0})


def _defects(cards: list[dict], items: list[dict], filed: list[dict]) -> dict[str, Any]:
    drafts = [c for c in cards if c.get("kind") == "bug_draft"]
    open_drafts = [c for c in drafts if c.get("status") == "open"]
    decided = [c for c in drafts if c.get("status") != "open"]
    drafted_items = sum(1 for i in items if i["agent"] == "bug_reporter" and i["stage"] == "done")
    counts = {"waiting": len(open_drafts), "decided": len(decided), "filed": len(filed)}
    if filed:
        keys = ", ".join(f["key"] for f in filed)
        summary = f"{len(filed)} defect(s) filed from this run: {keys}."
        if open_drafts:
            summary += f" {len(open_drafts)} more draft(s) waiting for your decision."
            return _stage("defects", "waiting", summary, counts)
        return _stage("defects", "done", summary, counts)
    if open_drafts:
        return _stage("defects", "waiting",
                      f"{len(open_drafts)} bug draft(s) waiting for your decision — nothing has been filed from this run.",
                      counts)
    if decided:
        return _stage("defects", "done",
                      f"{len(decided)} bug draft(s) decided — none was filed from the app.", counts)
    if drafted_items:
        return _stage("defects", "done",
                      f"{drafted_items} bug draft(s) were prepared from this run's failures.", counts)
    return _stage("defects", "not_recorded", "No bug drafts are recorded in the app for this run.", counts)


def build_flow(task: dict, items: list[dict], cards: list[dict], record: dict,
               design: dict | None, filed: list[dict]) -> dict[str, Any]:
    """Pure derivation: the seven stages from plain run data (unit-tested without a database)."""
    current = [i for i in items if not i.get("outdated")]
    execution, by_result = _execution(current, record)
    stages = [
        _readiness(current, design),
        _design(current, record, design),
        _approval(cards, design, current),
        execution,
        _evidence_review(current),
        _verdict(task, execution, by_result, record),
        _defects(cards, current, filed),
    ]
    return {"task": task.get("id", ""), "story": task.get("source_ref") or task.get("title", ""),
            "stages": stages}


def run_flow(task_id: str, summary: dict | None = None, record: dict | None = None) -> dict[str, Any]:
    """Gather a run's records and build its flow. Reuses the run page's summary/record when given."""
    from oapw.team.report import task_summary, test_record
    s = summary or task_summary(task_id)
    rec = record or test_record(task_id, s)
    task = s["task"]
    cards = list(s.get("cards") or [])
    ref = task.get("source_ref") or ""
    if ref:   # design-approval cards raised by a Muse session may carry no task link (e.g. Q24)
        have = {c.get("id") for c in cards}
        for card in approvals.list_cards():
            d = card.__dict__
            if not d.get("task_id") and d.get("id") not in have and ref in f"{d.get('title', '')} {d.get('body', '')}":
                cards.append(d)
    design = load_design(ref) if ref else None
    out = build_flow(task, s.get("items") or [], cards, rec, design, filed_for(task_id))
    # A stored testing outcome (R5) wins over this stage's derivation: it is the
    # run's official result — worked out at closure, backfilled, or set by the
    # owner (whose verdict for a Muse-session run may live outside the app).
    try:
        from oapw.team import outcomes
        stored = outcomes.stored_outcome(task_id)
    except Exception:
        stored = None
    if stored:
        state = {"pass": "done", "fail": "done", "partial": "done", "unverified": "done",
                 "in_progress": "in_progress", "not_recorded": "not_recorded"}[stored["outcome"]]
        summary = f"{stored['label']} — {stored['tally']}." if stored["tally"] else f"{stored['label']}."
        closure = (task.get("plan") or {}).get("closure") or {}
        if closure.get("tally"):
            when = str(closure.get("closed_at", ""))[:10]
            summary += f" Closure recorded {when}: {closure['tally']}." if when else \
                f" Closure recorded: {closure['tally']}."
        if stored["provenance"] == "manual":
            summary += " (Outcome set by you.)"
        verdict = next(s for s in out["stages"] if s["key"] == "verdict")
        verdict.update(state=state, summary=summary,
                       counts={"passed": stored["counts"].get("passed", 0),
                               "failed": stored["counts"].get("failed", 0),
                               "unverified": stored["counts"].get("unverified", 0)})
    return out


def flow_for_task(task_id: str) -> dict[str, Any]:
    task = board.get_task(task_id)
    if task is None:
        raise KeyError(task_id)
    return run_flow(task_id)
