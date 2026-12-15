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
    """Raw Jira search: (issues, site URL). Used by Stories, the duplicate check and release reports."""
    client = _client()
    http = client._get_http()
    body = {"jql": jql, "fields": fields or FIELDS, "maxResults": limit}
    try:
        r = await http.post("/rest/api/3/search/jql", json=body)
        if r.status_code == 404:
            r = await http.post("/rest/api/3/search", json=body)
        if r.status_code != 200:
            raise StoriesError(f"Jira answered {r.status_code}: {r.text[:300]}")
        issues = r.json().get("issues", [])
    finally:
        await client.close()
    return issues, (client._base_url or "").rstrip("/")


async def search(jql: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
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
    out: dict[str, list[dict[str, Any]]] = {}
    for t in reversed(board.list_tasks()):
        if t.source == "jira":
            out.setdefault(t.source_ref, []).append({"task": t.id, "env": t.env, "status": t.status, "at": t.created_at})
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
