"""Stories — the Jira work assigned to a person, ready to hand to the agents with "Test this".

Searches Jira live (not the KB) so statuses are current. The watcher (opt-in, Setup → Stories) turns
a story that reaches a watched status into a test run once per change of the story.
"""

from __future__ import annotations

from typing import Any

from oapw.project import current
from oapw.team import board, ledger
from oapw.team.store import connect, now

FIELDS = ["summary", "status", "priority", "assignee", "updated", "issuetype", "labels", "fixVersions"]


class StoriesError(RuntimeError):
    pass


def _client():
    from oapw.knowledge.connectors import jira_client
    project = current()
    if project is None:
        raise StoriesError("no active project")
    client = jira_client(project)
    if client is None:
        raise StoriesError("no Jira connector: add one on the Connections page")
    return client


async def jira_search(jql: str, fields: list[str] | None = None, limit: int = 50) -> tuple[list[dict[str, Any]], str]:
    """Raw Jira search: (issues, site URL), up to ``limit`` issues across Jira's pages (100 per request).

    Used by Stories, the duplicate check and release reports.
    """
    client = _client()
    http = client._get_http()
    issues: list[dict[str, Any]] = []
    path = "/rest/api/3/search/jql"            # Jira Cloud: pages with nextPageToken
    token = ""
    try:
        while len(issues) < limit:
            body: dict[str, Any] = {"jql": jql, "fields": fields or FIELDS, "maxResults": min(100, limit - len(issues))}
            if path.endswith("/jql"):
                if token:
                    body["nextPageToken"] = token
            else:
                body["startAt"] = len(issues)  # older Jira: pages with startAt
            r = await http.post(path, json=body)
            if r.status_code == 404 and path.endswith("/jql") and not issues:
                path = "/rest/api/3/search"
                continue
            if r.status_code != 200:
                raise StoriesError(f"Jira answered {r.status_code}: {r.text[:300]}")
            data = r.json()
            batch = data.get("issues", [])
            issues += batch
            if path.endswith("/jql"):
                token = data.get("nextPageToken") or ""
                if not batch or not token or data.get("isLast"):
                    break
            elif not batch or len(issues) >= int(data.get("total") or 0):
                break
    finally:
        await client.close()
    return issues[:limit], (client._base_url or "").rstrip("/")


async def search(jql: str | None = None, limit: int = 300) -> list[dict[str, Any]]:
    project = current()
    assert project is not None
    issues, site = await jira_search(jql or project.stories.jql, FIELDS, limit)
    runs = _runs_by_story()
    out = []
    for issue in issues:
        f = issue.get("fields", {})
        key = issue["key"]
        out.append({
            "key": key, "summary": f.get("summary", ""), "url": f"{site}/browse/{key}",
            "status": (f.get("status") or {}).get("name", ""),
            "status_category": ((f.get("status") or {}).get("statusCategory") or {}).get("key", ""),
            "priority": (f.get("priority") or {}).get("name", ""),
            "assignee": (f.get("assignee") or {}).get("displayName", "Unassigned"),
            "type": (f.get("issuetype") or {}).get("name", ""), "updated": f.get("updated", ""),
            "labels": f.get("labels") or [],
            "runs": runs.get(key, []),
        })
    return out


def _runs_by_story() -> dict[str, list[dict[str, Any]]]:
    from oapw.team import outcomes
    stored = outcomes.stored_map()
    out: dict[str, list[dict[str, Any]]] = {}
    for t in reversed(board.list_tasks()):
        if t.source == "jira":
            view = stored.get(t.id)
            out.setdefault(t.source_ref, []).append(
                {"task": t.id, "env": t.env, "status": t.status, "at": t.created_at,
                 "outcome": view["outcome"] if view else "",
                 "outcome_label": view["label"] if view else ""})
    return out


async def test_stories(keys: list[str], env: str, types: list[str] | None = None) -> list[str]:
    """Refresh each story into the KB (latest acceptance criteria), then create a run for it."""
    from oapw.team.agents.orchestrator import fetch_ticket
    from oapw.team.service import create_task
    created = []
    for key in keys:
        await fetch_ticket(key, refresh=True)
        created.append(create_task(key, env, types or []).id)
    return created


def _seen(key: str) -> str:
    conn = connect()
    try:
        row = conn.execute("SELECT updated FROM story_watch WHERE key=?", (key,)).fetchone()
        return row["updated"] if row else ""
    finally:
        conn.close()


def _mark(key: str, updated: str, task_id: str) -> None:
    conn = connect()
    try:
        conn.execute("INSERT OR REPLACE INTO story_watch (key, updated, task_id, at) VALUES (?,?,?,?)",
                     (key, updated, task_id, now()))
    finally:
        conn.close()


async def review_tick(log=None) -> list[str]:
    """Story Reviewer: stories that reached a review status (e.g. "Ready for Development") get reviewed once per change."""
    from oapw.team.service import create_task
    project = current()
    if project is None or not project.stories.review_statuses:
        return []
    base = project.stories.jql.split(" ORDER BY")[0].strip() or "statusCategory != Done"
    base = base.replace("assignee = currentUser() AND ", "")          # reviews cover the whole team's stories
    statuses = ", ".join(f'"{s}"' for s in project.stories.review_statuses)
    created = []
    for s in await search(f"({base}) AND status in ({statuses}) ORDER BY updated DESC", limit=25):
        if _seen(f"review:{s['key']}") == s["updated"]:
            continue
        env = project.stories.auto_env if project.stories.auto_env in [e.name for e in project.test_environments] \
            else project.test_environments[0].name
        task = create_task(s["key"], env, ["story_review"], {"key": s["key"]})
        _mark(f"review:{s['key']}", s["updated"], task.id)
        ledger.log("watcher", "story-review", f"{s['key']} ({s['status']}) → {task.id}", task.id)
        created.append(task.id)
        if log:
            log(f"{s['key']} reached '{s['status']}': review {task.id} created")
    return created


async def retest_tick(log=None) -> list[str]:
    """Bug Re-tester: bugs the team filed that reached a re-test status are re-tested once per change."""
    from oapw.team.service import create_task
    project = current()
    if project is None or not project.stories.retest_bugs or not project.stories.retest_statuses:
        return []
    conn = connect()
    try:
        rows = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM filed_bugs")}
    finally:
        conn.close()
    if not rows:
        return []
    statuses = ", ".join(f'"{s}"' for s in project.stories.retest_statuses)
    keys = ", ".join(sorted(rows)[:100])
    issues, _ = await jira_search(f"key in ({keys}) AND status in ({statuses})", ["status", "updated"], 100)
    created = []
    valid = [e.name for e in project.test_environments]
    for issue in issues:
        key, updated = issue["key"], issue.get("fields", {}).get("updated", "")
        if rows[key]["retested"] == updated:
            continue
        env = rows[key]["env"] if rows[key]["env"] in valid else project.stories.auto_env
        task = create_task(key, env, ["bug_retest"], {"bug": key})
        conn = connect()
        try:
            conn.execute("UPDATE filed_bugs SET retested=? WHERE key=?", (updated, key))
        finally:
            conn.close()
        ledger.log("watcher", "bug-retest", f"{key} → {task.id}", task.id)
        created.append(task.id)
        if log:
            log(f"{key} is ready to re-test: run {task.id} created")
    return created


async def watch_tick(log=None) -> list[str]:
    """Create runs for stories that reached a watched status since they were last tested."""
    project = current()
    if project is None or not project.stories.auto_test or not project.stories.watch_statuses:
        return []
    base = project.stories.jql.split(" ORDER BY")[0].strip() or "statusCategory != Done"
    statuses = ", ".join(f'"{s}"' for s in project.stories.watch_statuses)
    stories = await search(f"({base}) AND status in ({statuses}) ORDER BY updated DESC", limit=25)
    conn = connect()
    try:
        seen = {r["key"]: r["updated"] for r in conn.execute("SELECT key, updated FROM story_watch").fetchall()}
    finally:
        conn.close()
    created = []
    for s in stories:
        if seen.get(s["key"]) == s["updated"]:
            continue
        task_ids = await test_stories([s["key"]], project.stories.auto_env, project.stories.auto_types)
        conn = connect()
        try:
            conn.execute("INSERT OR REPLACE INTO story_watch (key, updated, task_id, at) VALUES (?,?,?,?)",
                         (s["key"], s["updated"], task_ids[0], now()))
        finally:
            conn.close()
        ledger.log("watcher", "auto-test", f"{s['key']} ({s['status']}) → {task_ids[0]}", task_ids[0])
        created += task_ids
        if log:
            log(f"{s['key']} reached '{s['status']}': run {task_ids[0]} created")
    return created
