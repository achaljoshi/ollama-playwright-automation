"""Publishing designed cases and their results to a test management tool, after the owner approves.

  Xray (Jira Cloud)   each case becomes (or reuses) a Jira issue of type "Test"; the run's results are
                      imported as one Test Execution with the Xray JSON format.
  Zephyr Scale        each case becomes (or reuses) a test case with its steps; results go into a new
                      test cycle, one execution per case.

Which test belongs to which case is remembered (``tms_map``), so a case is never created twice.
Secrets: Xray's client secret or Zephyr Scale's API token in the OS keyring (scope ``tms``); Xray also
uses the Jira connector to create the Test issues.
"""

from __future__ import annotations

from typing import Any

import httpx

from oapw.team import ledger
from oapw.team.store import connect

XRAY = "https://xray.cloud.getxray.app/api/v2"
ZEPHYR = "https://api.zephyrscale.smartbear.com/v2"
_XRAY_STATUS = {"passed": "PASSED", "failed": "FAILED"}
_ZEPHYR_STATUS = {"passed": "Pass", "failed": "Fail"}


class TmsError(RuntimeError):
    pass


def mapped(identity: str) -> str:
    conn = connect()
    try:
        row = conn.execute("SELECT tms_key FROM tms_map WHERE case_title=?", (identity,)).fetchone()
        return row["tms_key"] if row else ""
    finally:
        conn.close()


def remember(identity: str, key: str) -> None:
    conn = connect()
    try:
        conn.execute("INSERT OR REPLACE INTO tms_map (case_title, tms_key) VALUES (?,?)", (identity, key))
    finally:
        conn.close()


def _identity(tm: Any, row: dict[str, Any]) -> str:
    """Stable TMS identity (issue #25): (project, run-item id) — two cases
    that share a title in different projects/runs are different tests."""
    return f"{tm.project_key}:{row.get('item') or row['title']}"


def results(task_id: str) -> list[dict[str, Any]]:
    """The task's designed cases with their final verdicts."""
    from oapw.team import board
    out = []
    for it in board.list_items(task_id):
        case = it.spec.get("case")
        if case and it.agent_type in ("functional", "api") and not it.spec.get("rerun"):
            out.append({"title": case.get("title", it.title), "steps": case.get("steps", []),
                        "criteria": case.get("criteria", []), "verdict": it.verdict or "unverified", "item": it.id,
                        "summary": it.result.get("summary", "")})
    return out


def publish(project, task, rows: list[dict[str, Any]]) -> str:
    from oapw.project import scoped_secret
    tm = project.test_management
    secret = scoped_secret(project.slug, "tms")
    if not tm.type or not tm.project_key:
        raise TmsError("test management is not configured (Integrations page)")
    if tm.type == "xray":
        return _xray(project, task, rows, secret)
    if tm.type == "zephyr":
        return _zephyr(project, task, rows, secret)
    raise TmsError(f"unknown test management tool {tm.type}")


def _xray(project, task, rows, secret: str) -> str:
    from oapw.team.jira_file import _adf, _connect
    tm = project.test_management
    if not (tm.client_id and secret):
        raise TmsError("Xray needs an API client id and secret")
    site, auth = _connect(project)
    with httpx.Client(timeout=60) as c:
        for r in rows:                                     # make sure every case has its Test issue
            if mapped(_identity(tm, r)):
                continue
            desc = "Steps:\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(r["steps"], 1)) + "\n\nExpected:\n" + \
                "\n".join(f"- {x}" for x in r["criteria"])
            resp = c.post(f"{site}/rest/api/3/issue", headers={"Authorization": auth, "Accept": "application/json"},
                          json={"fields": {"project": {"key": tm.project_key}, "issuetype": {"name": "Test"},
                                           "summary": r["title"][:250], "description": _adf(desc),
                                           "labels": ["qa-agent-team"]}})
            if resp.status_code not in (200, 201):
                raise TmsError(f"Jira refused the Test issue ({resp.status_code}): {resp.text[:200]}")
            remember(_identity(tm, r), resp.json()["key"])
        token = c.post(f"{XRAY}/authenticate", json={"client_id": tm.client_id, "client_secret": secret})
        if token.status_code != 200:
            raise TmsError(f"Xray authentication failed ({token.status_code})")
        body = {"info": {"summary": f"QA Agent Team {task.id}: {task.title}"[:250], "project": tm.project_key,
                         "description": f"Environment {task.env}"},
                "tests": [{"testKey": mapped(_identity(tm, r)), "status": _XRAY_STATUS.get(r["verdict"], "TODO"),
                           "comment": r["summary"][:900]} for r in rows]}
        resp = c.post(f"{XRAY}/import/execution", headers={"Authorization": f"Bearer {token.json()}"}, json=body)
        if resp.status_code >= 300:
            raise TmsError(f"Xray refused the results ({resp.status_code}): {resp.text[:200]}")
        key = resp.json().get("key", "")
    ledger.log("tms", "published", f"xray {key}: {len(rows)} result(s)", task.id)
    return f"Xray Test Execution {key} with {len(rows)} result(s)"


def _zephyr(project, task, rows, secret: str) -> str:
    tm = project.test_management
    if not secret:
        raise TmsError("Zephyr Scale needs an API token")
    h = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    with httpx.Client(timeout=60, headers=h) as c:
        for r in rows:
            if mapped(_identity(tm, r)):
                continue
            resp = c.post(f"{ZEPHYR}/testcases", json={"projectKey": tm.project_key, "name": r["title"][:250],
                                                      "objective": "\n".join(r["criteria"])[:2000],
                                                      "labels": ["qa-agent-team"]})
            if resp.status_code >= 300:
                raise TmsError(f"Zephyr Scale refused the test case ({resp.status_code}): {resp.text[:200]}")
            key = resp.json()["key"]
            if r["steps"]:
                steps_resp = c.post(f"{ZEPHYR}/testcases/{key}/teststeps",
                                    json={"mode": "OVERWRITE", "items": [{"inline": {"description": s}} for s in r["steps"][:50]]})
                if steps_resp.status_code >= 300:
                    raise TmsError(f"Zephyr Scale refused the test steps ({steps_resp.status_code}): {steps_resp.text[:200]}")
            remember(_identity(tm, r), key)
        # Issue #25: re-publishing a task reuses its cycle instead of
        # creating a duplicate one on every retry.
        cycle_key = mapped(f"cycle:{task.id}")
        if not cycle_key:
            cycle = c.post(f"{ZEPHYR}/testcycles", json={"projectKey": tm.project_key,
                                                         "name": f"QA Agent Team {task.id}: {task.title}"[:250]})
            if cycle.status_code >= 300:
                raise TmsError(f"Zephyr Scale refused the test cycle ({cycle.status_code}): {cycle.text[:200]}")
            cycle_key = cycle.json()["key"]
            remember(f"cycle:{task.id}", cycle_key)
        for r in rows:
            ex = c.post(f"{ZEPHYR}/testexecutions", json={"projectKey": tm.project_key, "testCaseKey": mapped(_identity(tm, r)),
                                                    "testCycleKey": cycle_key,
                                                    "statusName": _ZEPHYR_STATUS.get(r["verdict"], "Not Executed"),
                                                    "comment": r["summary"][:900]})
            if ex.status_code >= 300:
                raise TmsError(f"Zephyr Scale refused a test execution ({ex.status_code}): {ex.text[:200]}")
    ledger.log("tms", "published", f"zephyr {cycle_key}: {len(rows)} result(s)", task.id)
    return f"Zephyr Scale test cycle {cycle_key} with {len(rows)} result(s)"
