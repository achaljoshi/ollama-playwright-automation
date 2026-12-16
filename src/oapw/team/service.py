"""Task intake shared by the CLI and the web app."""

from __future__ import annotations

import re

from oapw.team import board
from oapw.team.board import Task
from oapw.team.envs import load_env

JIRA_KEY = re.compile(r"[A-Z][A-Z0-9]+-\d+")


def create_task(title: str, env: str, types: list[str] | None = None, options: dict | None = None) -> Task:
    """Create a task. The orchestrator plans it; ``types`` limits which testing agents it may use.

    ``types == ["smoke"]`` is a plain health check: only the Smoke agent runs.
    ``options`` go to the orchestrator: ``since_days`` (regression impact window), ``charter`` (exploratory).
    """
    title = title.strip()
    if not title:
        raise ValueError("Say what to test: free text or a Jira key.")
    env_name = load_env(env).name                      # refuses production and unknown envs
    is_jira = bool(JIRA_KEY.fullmatch(title))
    task = board.create_task(title, env_name, source="jira" if is_jira else "text",
                             source_ref=title if is_jira else "")
    wanted = [t for t in (types or []) if t]
    if wanted and set(wanted) <= {"smoke"}:
        board.add_item(task.id, "smoke", f"Smoke {env_name}", {"login": True})
    else:
        spec = {k: v for k, v in (options or {}).items()
                if k in ("since_days", "charter", "discover", "bug", "key", "suite_ids", "users", "seconds") and v}
        if options and isinstance(options.get("data"), list):
            spec["data"] = [str(x) for x in options["data"]]
        board.add_item(task.id, "orchestrator", f"Plan: {title}",
                       {"types": [t for t in wanted if t != "smoke"], **spec})
    return task
