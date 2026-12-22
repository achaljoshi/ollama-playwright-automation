"""Truthful run outcomes (R5): what the testing concluded, kept apart from how the plumbing ended.

A task's ``status`` is execution state, written by the dispatcher's lifecycle — in the
Muse-hosted model, where sessions drive runs from outside, it strands finished work as
"failed" and completed suites as "open" (audit F2). The *outcome* is a separate, stored
fact about the testing itself, in the owner's vocabulary:

    Pass · Fail · Partial · Unverified · In progress · Not recorded

It is computed from the run's test record across **all** item types (the runs list used to
count only functional/api items — audit F7): designed-case results, the record's other
checks, and case-agent work that never joined a designed case. The environment smoke
check is not a test result and never counts (``report.task_summary`` excludes it too).

Provenance is part of the value, and the precedence is strict:

    manual  — set by the owner on the run page; never overwritten by anything
    derived — computed when the board machinery closes a run (``board.rollup_task``)
    backfill— computed once for the historical runs (2026-12-22, see the backfill listing)

A stored outcome wins over a fresh derivation everywhere it is shown (runs list, run
page flow, Dashboard, reports). Runs with no stored row are derived live on read and
not persisted — the next closure or backfill stores them.
"""

from __future__ import annotations

from typing import Any

from oapw.team.store import connect, dumps, loads, now

OUTCOMES: list[tuple[str, str]] = [
    ("pass", "Pass"),
    ("fail", "Fail"),
    ("partial", "Partial"),
    ("unverified", "Unverified"),
    ("in_progress", "In progress"),
    ("not_recorded", "Not recorded"),
]
OUTCOME_KEYS = [k for k, _ in OUTCOMES]
LABELS = dict(OUTCOMES)

PROVENANCE_LABELS = {
    "derived": "Worked out from the test record",
    "manual": "Set by you",
    "backfill": "Backfilled from the test record",
}

FINAL_RESULTS = ("passed", "failed", "unverified")
LIVE_STAGES = ("queued", "running", "gate", "review", "needs_answer")
TERMINAL_STAGES = ("done", "failed", "blocked")
CASE_AGENTS = ("functional", "api", "cross_browser")   # same set report.test_record uses


# ── The derivation (pure) ─────────────────────────────────────────────────────

def count_results(items: list[dict], record: dict) -> dict[str, int]:
    """Verdict counts over the whole test record — every item type, smoke excluded.

    Mirrors ``flow._execution``'s counting (designed cases, the record's other checks,
    and case-agent items that never joined a designed case), so the outcome, the R1
    flow and the R3 reports can never disagree about the numbers."""
    cases = record.get("cases") or []
    counts = {"passed": 0, "failed": 0, "unverified": 0, "cases": len(cases),
              "finished": 0, "finished_checks": 0, "live": 0, "not_run": 0}
    for c in cases:
        result = c.get("result") or ""
        if result in FINAL_RESULTS:
            counts[result] += 1
        elif result == "running":
            counts["live"] += 1
        elif result == "not run":
            counts["not_run"] += 1
    others = [o for o in (record.get("other_checks") or []) if o.get("agent") != "smoke"]
    for o in others:
        if o.get("stage") in TERMINAL_STAGES:
            counts["finished_checks"] += 1
            if o.get("verdict") in FINAL_RESULTS:
                counts[o["verdict"]] += 1
        elif o.get("stage") in LIVE_STAGES:
            counts["live"] += 1
    # Case-agent work that never joined a designed case (externally driven runs
    # record results this way) still counts — finished or still open.
    run_item_ids = {r.get("item") for c in cases for r in c.get("runs") or []}
    for i in items:
        if i.get("agent") not in CASE_AGENTS or i.get("id") in run_item_ids or i.get("outdated"):
            continue
        if i.get("stage") in TERMINAL_STAGES:
            counts["finished_checks"] += 1
            if i.get("verdict") in FINAL_RESULTS:
                counts[i["verdict"]] += 1
        elif i.get("stage") in LIVE_STAGES:
            counts["live"] += 1
    counts["finished"] = counts["passed"] + counts["failed"] + counts["unverified"]
    counts["still_open"] = counts["live"] + counts["not_run"]
    return counts


def classify(task: dict, counts: dict[str, int]) -> str:
    """The outcome for one run's counts. A recorded failure concludes the outcome —
    leftover items in live stages are, in this app's data, overwhelmingly stale
    (superseded attempts nobody will ever pick up), so they never resurrect
    "in progress" over a failure. A recorded closure in the plan likewise ends
    the run: nothing about it is "in progress" afterwards."""
    closure = (task.get("plan") or {}).get("closure")
    if counts["failed"] > 0:
        return "fail"
    if counts["live"] > 0 and not closure:
        return "in_progress"
    if counts["finished"] == 0:
        # Checks may have run and produced no verdict at all (blocked attempts,
        # crashed sessions): the testing happened, nothing could be verified.
        return "unverified" if counts["finished_checks"] > 0 else "not_recorded"
    if counts["not_run"] > 0 or (closure and counts["live"] > 0):
        return "partial"          # incomplete coverage, and nothing is still running
    if counts["unverified"] > 0:
        return "partial" if counts["passed"] > 0 else "unverified"
    return "pass"


def tally_of(counts: dict[str, int]) -> str:
    parts = [f"{counts[r]} {r}" for r in FINAL_RESULTS if counts.get(r)]
    if counts.get("still_open"):
        parts.append(f"{counts['still_open']} still open")
    return " · ".join(parts)


def basis_of(task: dict, counts: dict[str, int]) -> str:
    """One line on what an outcome rests on — the backfill listing's evidence column."""
    bits = []
    if counts["cases"]:
        bits.append(f"{counts['cases']} designed case(s): "
                    + (" · ".join(f"{counts[r]} {r}" for r in FINAL_RESULTS if counts[r])
                       or "no finished results"))
    elif counts["finished"] or counts["finished_checks"]:
        bits.append("no designed cases; " + tally_of(counts))
    else:
        bits.append("no test results in the record")
    closure = (task.get("plan") or {}).get("closure") or {}
    if closure:
        bits.append(f"closure recorded {str(closure.get('closed_at', ''))[:10]}"
                    + (f" — {closure['tally']}" if closure.get("tally") else ""))
    return "; ".join(bits)


def derive_outcome(task: dict, items: list[dict], record: dict) -> dict[str, Any]:
    """Pure: the outcome a run's own records support, with its counts and basis."""
    counts = count_results(items, record)
    return {"outcome": classify(task, counts), "counts": counts, "basis": basis_of(task, counts)}


# ── Views ─────────────────────────────────────────────────────────────────────

def _view(task_id: str, outcome: str, provenance: str, counts: dict, stored: bool,
          set_at: str = "", set_by: str = "", note: str = "") -> dict[str, Any]:
    counts = {**{"passed": 0, "failed": 0, "unverified": 0, "cases": 0, "finished": 0,
                 "finished_checks": 0, "live": 0, "not_run": 0, "still_open": 0}, **(counts or {})}
    return {"task_id": task_id, "outcome": outcome, "label": LABELS.get(outcome, outcome),
            "provenance": provenance,
            "provenance_label": PROVENANCE_LABELS.get(provenance, ""),
            "stored": stored, "counts": counts, "tally": tally_of(counts),
            "note": note, "set_at": set_at, "set_by": set_by}


def _row_view(row: Any) -> dict[str, Any]:
    d = dict(row)
    return _view(d["task_id"], d["outcome"], d["provenance"], loads(d["counts"], {}), True,
                 set_at=d["set_at"], set_by=d["set_by"], note=d["note"])


# ── The store ─────────────────────────────────────────────────────────────────

def stored_outcome(task_id: str) -> dict[str, Any] | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM run_outcomes WHERE task_id=?", (task_id,)).fetchone()
        return _row_view(row) if row else None
    except Exception:
        return None          # a database from before the run_outcomes table existed
    finally:
        conn.close()


def stored_map() -> dict[str, dict[str, Any]]:
    """Every stored outcome, keyed by task id — one query for list-shaped pages."""
    conn = connect()
    try:
        return {r["task_id"]: _row_view(r) for r in conn.execute("SELECT * FROM run_outcomes").fetchall()}
    except Exception:
        return {}
    finally:
        conn.close()


def _store(task_id: str, outcome: str, provenance: str, counts: dict, note: str = "",
           set_by: str = "") -> dict[str, Any]:
    """Write an outcome — unless the run already carries a manual one and this write
    is not itself manual. The owner's word is never overwritten."""
    existing = stored_outcome(task_id)
    if existing and existing["provenance"] == "manual" and provenance != "manual":
        return existing
    ts = now()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO run_outcomes (task_id, outcome, provenance, counts, note, set_by, set_at)"
            " VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(task_id) DO UPDATE SET outcome=excluded.outcome,"
            " provenance=excluded.provenance, counts=excluded.counts, note=excluded.note,"
            " set_by=excluded.set_by, set_at=excluded.set_at",
            (task_id, outcome, provenance, dumps(counts), note, set_by, ts))
    finally:
        conn.close()
    return _view(task_id, outcome, provenance, counts, True, set_at=ts, set_by=set_by, note=note)


# ── Live derivation ───────────────────────────────────────────────────────────

def derive_for_task(task_id: str) -> dict[str, Any]:
    """The outcome the run's records support right now (provenance: derived, unstored)."""
    from oapw.team.report import task_summary, test_record
    s = task_summary(task_id)
    rec = test_record(task_id, s)
    d = derive_outcome(s["task"], s.get("items") or [], rec)
    return _view(task_id, d["outcome"], "derived", d["counts"], False)


def derived_view(task_id: str, task: dict, items: list[dict], record: dict) -> dict[str, Any]:
    """The derived view from records the caller already gathered (the run page
    has the summary and test record in hand — no second walk of the evidence)."""
    d = derive_outcome(task, items, record)
    return _view(task_id, d["outcome"], "derived", d["counts"], False)


def outcome_for(task_id: str) -> dict[str, Any]:
    """The run's outcome as shown everywhere: the stored one when there is one,
    a live derivation when there is not."""
    return stored_outcome(task_id) or derive_for_task(task_id)


def outcomes_for(task_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Bulk form of ``outcome_for`` for list pages: stored rows in one query,
    live derivations only for the runs that have none."""
    stored = stored_map()
    out: dict[str, dict[str, Any]] = {}
    for tid in task_ids:
        if tid in stored:
            out[tid] = stored[tid]
        else:
            try:
                out[tid] = derive_for_task(tid)
            except Exception:
                out[tid] = _view(tid, "not_recorded", "derived", {}, False)
    return out


# ── Write-in paths ────────────────────────────────────────────────────────────

def refresh_derived(task_id: str) -> dict[str, Any] | None:
    """Compute and store a run's outcome at closure (called by ``board.rollup_task``
    when the board machinery finishes a run). Never overwrites a manual outcome;
    never raises — an outcome must not break the board."""
    try:
        view = derive_for_task(task_id)
    except Exception:
        return None
    return _store(task_id, view["outcome"], "derived", view["counts"])


def set_manual(task_id: str, outcome: str) -> dict[str, Any]:
    """The owner sets or corrects a run's outcome from the run page. The counts of
    the app's own record ride along, so the page can show both: his outcome, and
    what the record holds. Provenance: manual — nothing overwrites it afterwards."""
    if outcome not in OUTCOME_KEYS:
        raise ValueError(f"Unknown outcome '{outcome}'. Use one of {', '.join(OUTCOME_KEYS)}.")
    from oapw.team import board
    if board.get_task(task_id) is None:
        raise KeyError(task_id)
    try:
        counts = derive_for_task(task_id)["counts"]
    except Exception:
        counts = {}
    return _store(task_id, outcome, "manual", counts, set_by="owner")


def clear_manual(task_id: str) -> dict[str, Any]:
    """Hand the outcome back to the record: drop a manual outcome and show the
    live derivation again. A derived/backfilled row is left as it stands."""
    existing = stored_outcome(task_id)
    if existing and existing["provenance"] == "manual":
        conn = connect()
        try:
            conn.execute("DELETE FROM run_outcomes WHERE task_id=?", (task_id,))
        finally:
            conn.close()
    return outcome_for(task_id)


# ── Backfill (one-off, 2026-12-22) ────────────────────────────────────────────

def backfill() -> list[dict[str, Any]]:
    """Store an outcome for every historical run, from its own test record.

    Idempotent: a run whose stored backfill already matches the fresh derivation
    is left untouched (same outcome, same counts — no write, no new timestamp),
    and a manual outcome is never overwritten. Runs with no usable record get
    "not recorded" — an outcome is never invented. Returns the per-run listing.
    """
    from oapw.team import board
    from oapw.team.report import task_summary, test_record
    listing: list[dict[str, Any]] = []
    for task in board.list_tasks():
        existing = stored_outcome(task.id)
        entry = {"task_id": task.id, "story": task.source_ref or task.title,
                 "title": task.title, "old_status": task.status,
                 "old_outcome": existing["outcome"] if existing else "",
                 "old_provenance": existing["provenance"] if existing else ""}
        if existing and existing["provenance"] == "manual":
            entry.update(outcome="manual", action="skipped — set by the owner",
                         counts=existing["counts"], basis="")
            listing.append(entry)
            continue
        s = task_summary(task.id)
        rec = test_record(task.id, s)
        d = derive_outcome(s["task"], s.get("items") or [], rec)
        if (existing and existing["provenance"] == "backfill"
                and existing["outcome"] == d["outcome"] and existing["counts"] == d["counts"]):
            entry.update(outcome=d["outcome"], action="unchanged", counts=d["counts"],
                         basis=d["basis"])
        else:
            _store(task.id, d["outcome"], "backfill", d["counts"])
            entry.update(outcome=d["outcome"],
                         action="stored" if not existing else "updated",
                         counts=d["counts"], basis=d["basis"])
        listing.append(entry)
    return listing
