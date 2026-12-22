"""The QA board — tasks and their work items, moved only through these functions.

Work-item stages:

    queued   → running → gate → review → done
                  │        │       │
                  └────────┴───────┴──→ failed | blocked | needs_answer

``verdict`` is the testing outcome (passed / failed / unverified), separate from the stage: a work
item can be *done* with a *failed* verdict, which means a bug was found, not that the agent broke.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from oapw.team import ledger
from oapw.team.store import connect, dumps, loads, next_id, now

STAGES = ("queued", "running", "gate", "review", "done", "failed", "blocked", "needs_answer")
TERMINAL = frozenset({"done", "failed", "blocked"})
VERDICTS = ("passed", "failed", "unverified", "")

# Allowed stage transitions (issue #13): a finished item may be re-queued by the
# owner, but work may never jump straight back into "running" or sideways out of
# a terminal stage into a live one — that is how stale actors used to overwrite
# newer state. Same-stage moves are field updates and always allowed.
TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "blocked", "failed", "done"}),
    "running": frozenset({"queued", "gate", "review", "done", "failed", "blocked", "needs_answer"}),
    "gate": frozenset({"review", "done", "failed", "blocked", "queued"}),
    "review": frozenset({"done", "failed", "blocked", "queued"}),
    "needs_answer": frozenset({"queued", "done", "blocked", "failed"}),
    "done": frozenset({"queued"}),
    "failed": frozenset({"queued", "done"}),
    "blocked": frozenset({"queued"}),
}


class InvalidTransition(ValueError):
    """Raised when a stage move is not in the allowed-transitions table."""


@dataclass
class Task:
    id: str
    title: str
    source: str
    source_ref: str
    env: str
    status: str
    plan: dict[str, Any]
    created_at: str
    updated_at: str


@dataclass
class WorkItem:
    id: str
    task_id: str
    agent_type: str
    title: str
    spec: dict[str, Any]
    stage: str
    verdict: str
    attempts: int
    depends_on: list[str]
    result: dict[str, Any]
    evidence_dir: str
    reason: str
    created_at: str
    started_at: str
    finished_at: str


def _task(row: Any) -> Task:
    d = dict(row)
    d["plan"] = loads(d["plan"], {})
    return Task(**d)


def _item(row: Any) -> WorkItem:
    d = dict(row)
    d["spec"] = loads(d["spec"], {})
    d["depends_on"] = loads(d["depends_on"], [])
    d["result"] = loads(d["result"], {})
    return WorkItem(**d)


def event(actor: str, kind: str, detail: str = "", task_id: str = "", item_id: str = "") -> None:
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO events (ts, task_id, item_id, actor, kind, detail) VALUES (?,?,?,?,?,?)",
            (now(), task_id, item_id, actor, kind, detail[:2000]),
        )
    finally:
        conn.close()


# ── Tasks ─────────────────────────────────────────────────────────────────────

def create_task(title: str, env: str, source: str = "text", source_ref: str = "") -> Task:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        tid = next_id(conn, "tasks", "T")
        ts = now()
        conn.execute(
            "INSERT INTO tasks (id, title, source, source_ref, env, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (tid, title[:300], source, source_ref, env, ts, ts),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    event("owner", "task-created", title, task_id=tid)
    ledger.log("owner", "task", f"{tid} [{env}] {title}", tid)
    return get_task(tid)  # type: ignore[return-value]


def get_task(task_id: str) -> Task | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id.upper(),)).fetchone()
        return _task(row) if row else None
    finally:
        conn.close()


def list_tasks(status: str | None = None) -> list[Task]:
    conn = connect()
    try:
        if status:
            rows = conn.execute("SELECT * FROM tasks WHERE status=? ORDER BY created_at", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM tasks ORDER BY created_at").fetchall()
        return [_task(r) for r in rows]
    finally:
        conn.close()


def update_task(task_id: str, **fields: Any) -> None:
    if "plan" in fields:
        fields["plan"] = dumps(fields["plan"])
    fields["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn = connect()
    try:
        conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))  # noqa: S608
    finally:
        conn.close()


RUN_WIDE_FOLLOW_UPS = ("curator", "auditor")   # look at every result of the run


def outdated(items: list[WorkItem]) -> dict[str, str]:
    """Items whose input was run again after they finished: {item id: why}.

    A review, bug draft or log read of a test that was later re-run describes the earlier attempt;
    the curator and auditor are out of date once any test ran again after them.
    """
    by_id = {i.id: i for i in items}
    out: dict[str, str] = {}
    for it in items:
        if not it.finished_at:
            continue
        target = by_id.get(str(it.spec.get("target", "")))
        if target is not None and target.started_at and target.started_at > it.finished_at:
            out[it.id] = f"{target.id} was run again afterwards"
        elif it.agent_type in RUN_WIDE_FOLLOW_UPS:
            later = [i.id for i in items if i.agent_type not in RUN_WIDE_FOLLOW_UPS and "target" not in i.spec
                     and i.started_at and i.started_at > it.finished_at]
            if later:
                out[it.id] = f"{', '.join(later[:3])} ran again afterwards"
    return out


def rollup_task(task_id: str) -> str:
    """Set the task status from its items: open while any item is live; done/failed once all are terminal.
    Items describing an earlier attempt of a re-run test do not count."""
    items = list_items(task_id)
    if not items:
        return get_task(task_id).status  # type: ignore[union-attr]
    old = outdated(items)
    current = [i for i in items if i.id not in old]
    if any(i.stage == "needs_answer" for i in items):
        status = "needs_answer"
    elif any(i.stage not in TERMINAL for i in items):
        status = "open"
    elif any(i.stage in ("failed", "blocked") or i.verdict == "failed" for i in current):
        status = "failed"
    else:
        status = "done"
    update_task(task_id, status=status)
    if status in ("done", "failed"):
        # The run just closed through the board machinery: store its testing
        # outcome (R5) alongside the execution status. Best-effort — the
        # outcome store must never break the board, and a manual outcome the
        # owner set is never overwritten (outcomes._store enforces that).
        try:
            from oapw.team import outcomes
            outcomes.refresh_derived(task_id)
        except Exception:
            pass
    return status


# ── Work items ────────────────────────────────────────────────────────────────

def add_item(
    task_id: str,
    agent_type: str,
    title: str,
    spec: dict[str, Any] | None = None,
    depends_on: list[str] | None = None,
) -> WorkItem:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        wid = next_id(conn, "work_items", "W")
        conn.execute(
            "INSERT INTO work_items (id, task_id, agent_type, title, spec, depends_on, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (wid, task_id, agent_type, title[:300], dumps(spec or {}), dumps(depends_on or []), now()),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    event("orchestrator", "item-added", f"{agent_type}: {title}", task_id, wid)
    return get_item(wid)  # type: ignore[return-value]


def get_item(item_id: str) -> WorkItem | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM work_items WHERE id=?", (item_id.upper(),)).fetchone()
        return _item(row) if row else None
    finally:
        conn.close()


def list_items(task_id: str | None = None, stage: str | None = None) -> list[WorkItem]:
    sql, args = "SELECT * FROM work_items WHERE 1=1", []
    if task_id:
        sql += " AND task_id=?"
        args.append(task_id)
    if stage:
        sql += " AND stage=?"
        args.append(stage)
    conn = connect()
    try:
        rows = conn.execute(sql + " ORDER BY CAST(SUBSTR(id, 2) AS INTEGER)", args).fetchall()
        return [_item(r) for r in rows]
    finally:
        conn.close()


def claim(item_id: str, actor: str) -> bool:
    """Atomically move a queued item to running. False if someone else took it first."""
    conn = connect()
    try:
        cur = conn.execute(
            "UPDATE work_items SET stage='running', attempts=attempts+1, started_at=?"
            " WHERE id=? AND stage='queued'",
            (now(), item_id),
        )
        ok = cur.rowcount == 1
    finally:
        conn.close()
    if ok:
        item = get_item(item_id)
        event(actor, "claimed", "", item.task_id if item else "", item_id)
    return ok


def move(item_id: str, stage: str, actor: str, reason: str = "", **fields: Any) -> WorkItem:
    if stage not in STAGES:
        raise ValueError(f"Unknown stage '{stage}'")
    current = get_item(item_id)
    if current is not None and stage != current.stage:
        allowed = TRANSITIONS.get(current.stage)
        if allowed is not None and stage not in allowed:
            raise InvalidTransition(
                f"{item_id}: {current.stage} → {stage} is not an allowed transition")
    for key in ("result", "spec"):
        if key in fields:
            fields[key] = dumps(fields[key])
    if stage in TERMINAL:
        fields["finished_at"] = now()
    fields["stage"] = stage
    if reason:
        fields["reason"] = reason[:1000]
    cols = ", ".join(f"{k}=?" for k in fields)
    conn = connect()
    try:
        conn.execute(f"UPDATE work_items SET {cols} WHERE id=?", (*fields.values(), item_id))  # noqa: S608
    finally:
        conn.close()
    item = get_item(item_id)
    assert item is not None
    event(actor, f"stage:{stage}", reason, item.task_id, item_id)
    if stage in TERMINAL or stage == "needs_answer":
        rollup_task(item.task_id)
    return item


def events(task_id: str, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
    """The run's events, oldest first within the page. Pages walk backwards
    from the newest: offset 0 is the latest ``limit`` events (the historical
    behaviour), higher offsets reach further back (R11 paging)."""
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM events WHERE task_id=? ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (task_id, limit, offset)
        ).fetchall()
        return [dict(r) for r in reversed(rows)]
    finally:
        conn.close()


def event_count(task_id: str) -> int:
    conn = connect()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM events WHERE task_id=?",
                                (task_id,)).fetchone()[0])
    finally:
        conn.close()
