"""Schedules — recurring runs (nightly regression, a morning smoke, the weekly audit).

``tick()`` creates the runs that are due; the web app calls it every 30 s, and ``oapw team tick`` does
the same from launchd/cron when the web app is not running. No model is involved.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Any

from oapw.team import board, ledger
from oapw.team.store import connect, next_id

KINDS = ("run", "regression", "audit")


@dataclass
class Schedule:
    id: str
    name: str
    kind: str
    env: str
    title: str
    types: list[str]
    every_minutes: int
    daily_at: str
    weekdays_only: bool
    enabled: bool
    last_run: str

    def due(self, at: dt.datetime) -> bool:
        if not self.enabled:
            return False
        if self.weekdays_only and at.weekday() >= 5:
            return False
        last = dt.datetime.fromisoformat(self.last_run) if self.last_run else None
        if self.every_minutes:
            return last is None or (at - last).total_seconds() >= self.every_minutes * 60
        if self.daily_at:
            hh, mm = (int(x) for x in self.daily_at.split(":"))
            slot = at.replace(hour=hh, minute=mm, second=0, microsecond=0)
            return at >= slot and (last is None or last < slot)
        return False


def _row(r: Any) -> Schedule:
    d = dict(r)
    d["types"] = json.loads(d["types"] or "[]")
    d["weekdays_only"], d["enabled"] = bool(d["weekdays_only"]), bool(d["enabled"])
    return Schedule(**d)


def list_schedules() -> list[Schedule]:
    conn = connect()
    try:
        return [_row(r) for r in conn.execute("SELECT * FROM schedules ORDER BY CAST(SUBSTR(id, 2) AS INTEGER)")]
    finally:
        conn.close()


def save(data: dict[str, Any]) -> Schedule:
    kind = data.get("kind", "run")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    every = int(data.get("every_minutes") or 0)
    daily = (data.get("daily_at") or "").strip()
    if not every and not daily:
        raise ValueError("Give a time of day (HH:MM) or an interval in minutes.")
    if daily:
        dt.datetime.strptime(daily, "%H:%M")
    if every and every < 15:
        raise ValueError("Run at most every 15 minutes.")
    from oapw.team.envs import load_env
    env = load_env(data.get("env", ""), _for_run=False).name   # refuses production; saving is not running
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        sid = data.get("id") or next_id(conn, "schedules", "C")
        conn.execute(
            "INSERT OR REPLACE INTO schedules (id, name, kind, env, title, types, every_minutes, daily_at,"
            " weekdays_only, enabled, last_run) VALUES (?,?,?,?,?,?,?,?,?,?,"
            " COALESCE((SELECT last_run FROM schedules WHERE id=?), ''))",
            (sid, (data.get("name") or kind).strip()[:100], kind, env, (data.get("title") or "").strip()[:300],
             json.dumps(data.get("types") or []), every, daily, int(bool(data.get("weekdays_only"))),
             int(data.get("enabled", True)), sid))
        conn.execute("COMMIT")
    finally:
        conn.close()
    return next(s for s in list_schedules() if s.id == sid)


def delete(schedule_id: str) -> None:
    conn = connect()
    try:
        conn.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
    finally:
        conn.close()


def _create(s: Schedule) -> str:
    from oapw.team.service import create_task
    if s.kind == "audit":
        task = board.create_task(s.title or "Weekly QA team audit", s.env, source="schedule", source_ref=s.id)
        board.add_item(task.id, "auditor", "Audit the team's last week", {})
        return task.id
    if s.kind == "regression":
        task = create_task(s.title or f"Scheduled regression ({s.name})", s.env, ["regression"])
        return task.id
    return create_task(s.title or s.name, s.env, s.types).id


def tick(at: dt.datetime | None = None) -> list[str]:
    """Create the runs that are due now. Returns the new task ids.

    Issue #13: concurrent ticks (web app + CLI cron) must not double-create —
    a non-blocking flock serialises them; and ``last_run`` advances only when
    creation succeeded, so a failed creation is retried on the next tick
    instead of being silently marked as run.
    """
    at = at or dt.datetime.now()
    from contextlib import contextmanager

    @contextmanager
    def _tick_lock():
        import os

        from oapw.team.store import team_dir
        fd = os.open(team_dir() / "scheduler.lock", os.O_CREAT | os.O_RDWR, 0o644)
        try:
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            except ImportError:
                pass
            yield True
        finally:
            os.close(fd)

    created: list[str] = []
    with _tick_lock() as locked:
        if not locked:
            return []
        for s in list_schedules():
            if not s.due(at):
                continue
            try:
                tid = _create(s)
            except Exception as exc:
                ledger.log("scheduler", "schedule-failed", f"{s.id} {s.name}: {exc} (will retry next tick)")
                continue
            created.append(tid)
            ledger.log("scheduler", "scheduled-run", f"{s.id} {s.name} → {tid}", tid)
            conn = connect()
            try:
                conn.execute("UPDATE schedules SET last_run=? WHERE id=?",
                             (at.isoformat(timespec="seconds"), s.id))
            finally:
                conn.close()
    return created
