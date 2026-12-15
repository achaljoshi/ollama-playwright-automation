"""Insights for the owner: team metrics, release readiness per environment, and story traceability.

Plain queries over the board, no model (measure the team, not just the app).
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Any

from oapw.team import approvals, board, suite

TESTS = ("functional", "api", "exploratory", "accessibility", "performance", "visual", "security", "cross_browser", "access", "data_access", "contract", "responsive")


def _secs(a: str, b: str) -> float:
    try:
        return (dt.datetime.fromisoformat(b) - dt.datetime.fromisoformat(a)).total_seconds()
    except ValueError:
        return 0.0


def metrics(days: int = 30) -> dict[str, Any]:
    since = (dt.datetime.now() - dt.timedelta(days=days)).isoformat()
    items = [i for i in board.list_items() if i.created_at >= since]
    per_agent: dict[str, dict[str, Any]] = defaultdict(lambda: {"items": 0, "done": 0, "failed": 0, "blocked": 0,
                                                                "retries": 0, "seconds": 0.0, "verdicts": defaultdict(int)})
    for i in items:
        a = per_agent[i.agent_type]
        a["items"] += 1
        a["retries"] += max(0, i.attempts - 1)
        if i.stage == "done":
            a["done"] += 1
        elif i.stage == "failed":
            a["failed"] += 1
        elif i.stage == "blocked":
            a["blocked"] += 1
        if i.started_at and i.finished_at:
            a["seconds"] += _secs(i.started_at, i.finished_at)
        if i.verdict:
            a["verdicts"][i.verdict] += 1
    agents = [{"agent": k, **{x: v for x, v in a.items() if x != "verdicts"}, "verdicts": dict(a["verdicts"]),
               "avg_seconds": round(a["seconds"] / a["done"], 1) if a["done"] else 0} for k, a in sorted(per_agent.items())]

    # Reviewer overturns: how often the fresh review disagreed with the tester.
    overturned = total_reviewed = 0
    for r in (i for i in items if i.agent_type == "reviewer" and i.stage == "done"):
        for c in (r.result.get("data") or {}).get("criteria", []):
            total_reviewed += 1
            overturned += c.get("verdict") != c.get("tester_verdict")

    daily: dict[str, dict[str, int]] = defaultdict(lambda: {"passed": 0, "failed": 0, "unverified": 0})
    for i in items:
        if i.agent_type in TESTS and i.verdict in ("passed", "failed", "unverified") and i.finished_at:
            daily[i.finished_at[:10]][i.verdict] += 1

    cards = approvals.list_cards()
    waits = [_secs(c.asked_at, c.answered_at) / 60 for c in cards if c.answered_at]
    cases = suite.list_cases()
    return {
        "days": days, "agents": agents,
        "review": {"criteria": total_reviewed, "overturned": overturned,
                   "rate": round(overturned / total_reviewed, 3) if total_reviewed else 0},
        "daily": [{"day": d, **v} for d, v in sorted(daily.items())],
        "cards": {"open": sum(c.status == "open" for c in cards), "answered": len(waits),
                  "median_wait_min": round(sorted(waits)[len(waits) // 2], 1) if waits else 0},
        "suite": {"cases": len(cases), "quarantined": sum(c.quarantined for c in cases),
                  "flaky": [{"id": c.id, "title": c.title, "flaky": c.flaky}
                            for c in sorted((c for c in cases if c.flaky), key=lambda c: -c.flaky)][:10]},
    }


def readiness(days: int = 7) -> list[dict[str, Any]]:
    """Per environment: the latest verdict of every distinct test case in the window → a readiness call."""
    since = (dt.datetime.now() - dt.timedelta(days=days)).isoformat()
    tasks = {t.id: t for t in board.list_tasks()}
    latest: dict[tuple[str, str], board.WorkItem] = {}
    for i in board.list_items():
        if i.agent_type not in TESTS or i.stage not in ("done", "failed", "blocked") or (i.finished_at or "") < since:
            continue
        t = tasks.get(i.task_id)
        if not t:
            continue
        key = (t.env, (i.spec.get("case") or {}).get("title") or i.title)
        if key not in latest or i.finished_at > latest[key].finished_at:
            latest[key] = i
    bugs = [c for c in approvals.list_cards(kind="bug_draft")]
    out = []
    for env in sorted({e for e, _ in latest}):
        verdicts = [i.verdict or i.stage for (e, _), i in latest.items() if e == env]
        n = len(verdicts)
        passed = sum(v == "passed" for v in verdicts)
        failed = sum(v == "failed" for v in verdicts)
        other = n - passed - failed
        open_bugs = sum(1 for c in bugs if c.status == "open" and tasks.get(c.task_id) and tasks[c.task_id].env == env)
        rate = passed / n if n else 0
        call = "ready" if failed == 0 and rate >= 0.9 else ("at risk" if failed <= max(1, n // 10) else "not ready")
        out.append({"env": env, "cases": n, "passed": passed, "failed": failed, "unclear": other,
                    "pass_rate": round(rate, 3), "open_bug_drafts": open_bugs, "call": call})
    return out


def traceability() -> list[dict[str, Any]]:
    """Every Jira-sourced run grouped by story: latest status per environment."""
    rows: dict[str, dict[str, Any]] = {}
    for t in board.list_tasks():
        if t.source != "jira":
            continue
        tests = [i for i in board.list_items(t.id) if i.agent_type in TESTS]
        row = rows.setdefault(t.source_ref, {"story": t.source_ref, "title": t.title, "envs": {}, "runs": 0})
        row["runs"] += 1
        row["envs"][t.env] = {"task": t.id, "status": t.status, "at": t.updated_at,
                              "passed": sum(i.verdict == "passed" for i in tests),
                              "failed": sum(i.verdict == "failed" for i in tests),
                              "unverified": sum(i.verdict == "unverified" for i in tests)}
    return sorted(rows.values(), key=lambda r: r["story"])
