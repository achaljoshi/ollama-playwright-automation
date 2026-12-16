"""Server logs — when a test fails, what did the server say at that moment?

Queued by the dispatcher for every failed test item, on environments that have a log source
(Setup → Environments → Server logs). It reads the errors and exceptions logged while that item ran
(with a small margin) and keeps them as evidence; the Bug Reporter puts them into the bug draft and the
likely-cause analysis uses them. Read-only; it never changes a verdict.
"""

from __future__ import annotations

from oapw.project import current, scoped_secret
from oapw.team import board, logs
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent


def errors_for(item_id: str) -> list[dict]:
    """The server errors found for a test item (empty if none were read)."""
    item = board.get_item(item_id)
    if item is None:
        return []
    for it in board.list_items(item.task_id):
        if it.agent_type == "server_logs" and it.spec.get("target") == item_id:
            return list((it.result.get("data") or {}).get("errors", []))
    return []


@register
class ServerLogs(QaAgent):
    name = "server_logs"
    description = "Reads the server's errors and exceptions logged while a failed test ran (read-only)"
    reviewable = False

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        env = project.environments.get(ctx.env.name) if project else None
        target = board.get_item(ctx.item.spec.get("target", ""))
        if project is None or env is None or not env.logs.type or target is None:
            ctx.evidence.record("server logs read", "unverified", method="deterministic",
                                explanation="no log source for this environment, or the test item is gone")
            return AgentResult(verdict="unverified", summary="no log source")
        key = scoped_secret(project.slug, f"logs-{ctx.env.name}")
        try:
            found = await logs.fetch(env.logs, key, target.started_at or target.created_at,
                                     target.finished_at or target.started_at)
        except Exception as exc:
            ctx.evidence.record("server logs read", "unverified", method="deterministic",
                                explanation=f"{env.logs.type}: {type(exc).__name__}: {str(exc)[:200]}")
            return AgentResult(verdict="unverified", summary="logs could not be read")
        ref = ctx.evidence.json("server_errors", found)
        ctx.evidence.record("server logs read", "passed", [ref],
                            f"{len(found)} server error(s) while {target.id} ran" if found else "no server errors in that window",
                            method="deterministic")
        return AgentResult(verdict="passed", summary=f"{len(found)} server error(s) for {target.id}",
                           data={"errors": found[:20], "target": target.id})
