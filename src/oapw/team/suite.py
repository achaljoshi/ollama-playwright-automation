"""Regression suite — test cases worth re-running, with run history, flake tracking and quarantine.

Cases enter the suite from a finished run (the owner adds them, or approves the Curator's proposal).
A regression run re-runs them; with ``since_days`` it re-runs only those the recent code changes
could affect (semantic test-impact analysis over the code KB). A case that fails and then passes on
an automatic re-run is flaky; after FLAKY_LIMIT flaky runs it is quarantined (skipped until the owner
releases it), so the suite stays trustworthy.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any

from oapw.team import board, ledger
from oapw.team.store import connect, next_id, now

FLAKY_LIMIT = 3
IMPACT_MIN_SCORE = 0.45


@dataclass
class SuiteCase:
    id: str
    title: str
    type: str
    case: dict[str, Any]
    tags: str
    source_task: str
    source_item: str
    added_at: str
    runs: int
    passes: int
    fails: int
    flaky: int
    quarantined: bool
    last_verdict: str
    last_run: str


def _row(r: Any) -> SuiteCase:
    d = dict(r)
    d["case"] = json.loads(d.pop("case_json"))
    d["quarantined"] = bool(d["quarantined"])
    return SuiteCase(**d)


def list_cases(include_quarantined: bool = True) -> list[SuiteCase]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM suite_cases ORDER BY CAST(SUBSTR(id, 2) AS INTEGER)").fetchall()
    finally:
        conn.close()
    cases = [_row(r) for r in rows]
    return cases if include_quarantined else [c for c in cases if not c.quarantined]


def get(case_id: str) -> SuiteCase | None:
    return next((c for c in list_cases() if c.id == case_id), None)


def add_from_item(item_id: str, tags: str = "") -> SuiteCase:
    item = board.get_item(item_id)
    if item is None or "case" not in item.spec:
        raise ValueError(f"{item_id} is not a test case")
    case = add_case(item.spec["case"], item.agent_type, tags, item.task_id, item.id)
    # Issue #25: the traceability store stops being orphaned — a case that
    # enters the regression suite from a team run links back to its story.
    try:
        task = board.get_task(item.task_id)
        story = (task.source_ref or "") if task else ""
        if story and "-" in story:
            from oapw.core.config import get_config
            from oapw.enterprise.traceability import TraceabilityStore
            TraceabilityStore(db_path=get_config().traceability_db).link_test(
                test_path=f"suite:{case.id}", jira_ids=[story], confluence_ids=[])
    except Exception:
        pass   # traceability is bookkeeping; never fail the suite add on it
    return case


def add_case(case: dict[str, Any], kind: str = "functional", tags: str = "", source: str = "",
             source_item: str = "") -> SuiteCase:
    """Add a case (from a run, or recorded by the owner). The same title + API check is not added twice."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for r in conn.execute("SELECT id, case_json FROM suite_cases").fetchall():
            existing = json.loads(r["case_json"])
            if existing.get("title") == case.get("title") and existing.get("api") == case.get("api"):
                conn.execute("COMMIT")
                return get(r["id"])  # type: ignore[return-value]
        sid = next_id(conn, "suite_cases", "S")
        conn.execute(
            "INSERT INTO suite_cases (id, title, type, case_json, tags, source_task, source_item, added_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (sid, (case.get("title") or "untitled")[:300], kind, json.dumps(case), tags, source, source_item, now()),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    ledger.log("owner", "suite-add", f"{sid} ← {source_item or source}", source)
    return get(sid)  # type: ignore[return-value]


def update_steps(case_id: str, steps: list[str]) -> SuiteCase:
    case = get(case_id)
    if case is None:
        raise KeyError(case_id)
    new = {**case.case, "steps": [s for s in steps if s.strip()]}
    conn = connect()
    try:
        conn.execute("UPDATE suite_cases SET case_json=? WHERE id=?", (json.dumps(new), case_id))
    finally:
        conn.close()
    ledger.log("owner", "suite-heal", f"{case_id}: {len(new['steps'])} steps")
    return get(case_id)  # type: ignore[return-value]


def remove(case_id: str) -> None:
    conn = connect()
    try:
        conn.execute("DELETE FROM suite_cases WHERE id=?", (case_id,))
    finally:
        conn.close()
    ledger.log("owner", "suite-remove", case_id)


def set_quarantine(case_id: str, on: bool) -> None:
    conn = connect()
    try:
        conn.execute("UPDATE suite_cases SET quarantined=?, flaky=CASE WHEN ? THEN flaky ELSE 0 END WHERE id=?",
                     (int(on), int(on), case_id))
    finally:
        conn.close()
    ledger.log("owner", "suite-quarantine" if on else "suite-release", case_id)


def record(case_id: str, verdict: str, flaky: bool = False) -> None:
    """Record one regression result for a suite case; quarantine it after too many flaky runs."""
    conn = connect()
    try:
        conn.execute(
            "UPDATE suite_cases SET runs=runs+1, passes=passes+?, fails=fails+?, flaky=flaky+?,"
            " last_verdict=?, last_run=? WHERE id=?",
            (int(verdict == "passed" and not flaky), int(verdict == "failed"), int(flaky),
             "flaky" if flaky else verdict, now(), case_id),
        )
        conn.execute("UPDATE suite_cases SET quarantined=1 WHERE id=? AND flaky>=?", (case_id, FLAKY_LIMIT))
    finally:
        conn.close()


# ── Impact analysis ───────────────────────────────────────────────────────────

def changed_files(since_days: int) -> list[str]:
    """Files changed in the project's synced repositories in the last N days."""
    from oapw.core.config import get_config
    repos_dir = get_config().data_dir / "repos"
    files: list[str] = []
    if not repos_dir.exists():
        return files
    for repo in sorted(p for p in repos_dir.iterdir() if (p / ".git").exists()):
        try:
            out = subprocess.run(["git", "-C", str(repo), "log", f"--since={since_days} days ago",
                                  "--name-only", "--pretty=format:"], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            continue
        files += sorted({line.strip() for line in out.stdout.splitlines() if line.strip()})
    return files


async def impacted(cases: list[SuiteCase], files: list[str]) -> list[tuple[SuiteCase, str]]:
    """Cases whose behaviour is semantically close to code in the changed files: (case, reason)."""
    if not files:
        return []
    from oapw.knowledge.vector_store import get_knowledge_store
    store = get_knowledge_store()
    file_filter = {"$and": [{"source": "code"}, {"file_path": {"$in": files[:300]}}]}
    out = []
    for case in cases:
        text = " ".join([case.title, *case.case.get("criteria", []), json.dumps(case.case.get("api") or {})])
        try:
            hits = await store.search(text, top_k=1, where=file_filter)
        except Exception:
            hits = []
        if hits and hits[0].score >= IMPACT_MIN_SCORE:
            out.append((case, f"{hits[0].metadata.get('file_path', '?')} (similarity {hits[0].score:.2f})"))
    return out
