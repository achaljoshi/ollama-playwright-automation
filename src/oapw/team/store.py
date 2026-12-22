"""Team storage: paths and the one SQLite database behind the board and the approval cards.

Everything lives under ``{data_dir}/team/``:

    team.db        tasks, work items, events, approval cards (WAL mode, safe for several processes)
    ledger/        one TSV a day of every outward action
    evidence/      one folder per work item
    STOP           while this file exists, nothing new starts and every write is refused
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

from oapw.core.config import get_config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'text',   -- text | jira | diff | release | schedule
    source_ref  TEXT NOT NULL DEFAULT '',
    env         TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',   -- open | needs_answer | done | failed | stopped
    plan        TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS work_items (
    id           TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL REFERENCES tasks(id),
    agent_type   TEXT NOT NULL,
    title        TEXT NOT NULL,
    spec         TEXT NOT NULL DEFAULT '{}',
    stage        TEXT NOT NULL DEFAULT 'queued',
    verdict      TEXT NOT NULL DEFAULT '',
    attempts     INTEGER NOT NULL DEFAULT 0,
    depends_on   TEXT NOT NULL DEFAULT '[]',
    result       TEXT NOT NULL DEFAULT '{}',
    evidence_dir TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    started_at   TEXT NOT NULL DEFAULT '',
    finished_at  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_items_stage ON work_items(stage);
CREATE INDEX IF NOT EXISTS ix_items_task ON work_items(task_id);
CREATE TABLE IF NOT EXISTS events (
    ts       TEXT NOT NULL,
    task_id  TEXT NOT NULL DEFAULT '',
    item_id  TEXT NOT NULL DEFAULT '',
    actor    TEXT NOT NULL,
    kind     TEXT NOT NULL,
    detail   TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS cards (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,      -- question | kb_proposal | bug_draft | promote_script | write_approval
    title        TEXT NOT NULL,
    body         TEXT NOT NULL,
    options      TEXT NOT NULL,      -- JSON list of option labels
    rec          INTEGER NOT NULL DEFAULT 1,
    agent        TEXT NOT NULL,
    task_id      TEXT NOT NULL DEFAULT '',
    item_id      TEXT NOT NULL DEFAULT '',
    payload      TEXT NOT NULL DEFAULT '{}',
    dedupe_key   TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'open',   -- open | answered | applied
    answer       INTEGER NOT NULL DEFAULT 0,     -- chosen option, 1-based
    answer_note  TEXT NOT NULL DEFAULT '',
    approver     TEXT NOT NULL DEFAULT '',
    asked_at     TEXT NOT NULL,
    answered_at  TEXT NOT NULL DEFAULT '',
    applied_at   TEXT NOT NULL DEFAULT '',
    delivered_at TEXT NOT NULL DEFAULT '',
    ack_at       TEXT NOT NULL DEFAULT '',
    ack_note     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_cards_status ON cards(status);
CREATE TABLE IF NOT EXISTS suite_cases (
    id           TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    type         TEXT NOT NULL,           -- functional | api
    case_json    TEXT NOT NULL,
    tags         TEXT NOT NULL DEFAULT '',
    source_task  TEXT NOT NULL DEFAULT '',
    source_item  TEXT NOT NULL DEFAULT '',
    added_at     TEXT NOT NULL,
    runs         INTEGER NOT NULL DEFAULT 0,
    passes       INTEGER NOT NULL DEFAULT 0,
    fails        INTEGER NOT NULL DEFAULT 0,
    flaky        INTEGER NOT NULL DEFAULT 0,
    quarantined  INTEGER NOT NULL DEFAULT 0,
    last_verdict TEXT NOT NULL DEFAULT '',
    last_run     TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS baselines (
    kind        TEXT NOT NULL,            -- performance
    env         TEXT NOT NULL,
    key         TEXT NOT NULL,            -- page path
    value       TEXT NOT NULL,            -- JSON
    approved_at TEXT NOT NULL,
    PRIMARY KEY (kind, env, key)
);
CREATE TABLE IF NOT EXISTS story_watch (
    key      TEXT PRIMARY KEY,
    updated  TEXT NOT NULL,
    task_id  TEXT NOT NULL,
    at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedules (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    kind          TEXT NOT NULL,          -- run | regression | audit
    env           TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    types         TEXT NOT NULL DEFAULT '[]',
    every_minutes INTEGER NOT NULL DEFAULT 0,
    daily_at      TEXT NOT NULL DEFAULT '',   -- HH:MM local time
    weekdays_only INTEGER NOT NULL DEFAULT 0,
    enabled       INTEGER NOT NULL DEFAULT 1,
    last_run      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS deploys (
    env        TEXT NOT NULL,
    version    TEXT NOT NULL,
    seen_at    TEXT NOT NULL,
    task_id    TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_deploys_env ON deploys(env, seen_at);
CREATE TABLE IF NOT EXISTS automated (
    case_id    TEXT PRIMARY KEY,       -- regression suite case
    file       TEXT NOT NULL,          -- spec file inside the automation repository
    branch     TEXT NOT NULL DEFAULT '',
    pr_url     TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT '',   -- proposed | committed | local | discarded
    at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS filed_bugs (
    key        TEXT PRIMARY KEY,       -- Jira issue key the team filed (or commented on)
    card_id    TEXT NOT NULL,
    task_id    TEXT NOT NULL DEFAULT '',
    item_id    TEXT NOT NULL DEFAULT '',
    env        TEXT NOT NULL DEFAULT '',
    filed_at   TEXT NOT NULL,
    retested   TEXT NOT NULL DEFAULT ''    -- Jira 'updated' value of the last re-test
);
CREATE TABLE IF NOT EXISTS tms_map (
    case_title TEXT PRIMARY KEY,
    tms_key    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS defect_register (
    id         TEXT PRIMARY KEY,   -- external entries: their stable id (a Jira key or own reference);
                                   -- status overrides: 'ovr:<entry id>' steering a card/filed entry
    source     TEXT NOT NULL,      -- external | override
    ref        TEXT NOT NULL DEFAULT '',   -- overrides: the register entry id they steer
    story      TEXT NOT NULL DEFAULT '',
    title      TEXT NOT NULL DEFAULT '',
    severity   TEXT NOT NULL DEFAULT '',
    jira_key   TEXT NOT NULL DEFAULT '',
    jira_url   TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'draft',   -- draft | held | filed | moved | retested | discarded
    note       TEXT NOT NULL DEFAULT '',
    task_id    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS card_triage (
    card_id TEXT PRIMARY KEY,   -- the approval card this triage state steers
    state   TEXT NOT NULL DEFAULT '',   -- held | superseded | '' (owner cleared it: live again)
    note    TEXT NOT NULL DEFAULT '',
    set_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_outcomes (
    task_id    TEXT PRIMARY KEY,   -- the run (tasks.id) this outcome belongs to
    outcome    TEXT NOT NULL,      -- pass | fail | partial | unverified | in_progress | not_recorded
    provenance TEXT NOT NULL DEFAULT 'derived',   -- derived | manual | backfill
    counts     TEXT NOT NULL DEFAULT '{}',        -- JSON verdict counts from the test record
    note       TEXT NOT NULL DEFAULT '',
    set_by     TEXT NOT NULL DEFAULT '',
    set_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lessons (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,          -- verdict | not_a_bug | real_bug
    criterion  TEXT NOT NULL,
    observed   TEXT NOT NULL DEFAULT '',
    verdict    TEXT NOT NULL,          -- what the owner says is right: passed | failed
    note       TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT '',   -- item or card id
    created_at TEXT NOT NULL
);
"""


def team_dir() -> Path:
    path = get_config().data_dir / "team"
    path.mkdir(parents=True, exist_ok=True)
    return path


def stop_file() -> Path:
    return team_dir() / "STOP"


def ledger_dir() -> Path:
    path = team_dir() / "ledger"
    path.mkdir(parents=True, exist_ok=True)
    return path


def evidence_root() -> Path:
    path = team_dir() / "evidence"
    path.mkdir(parents=True, exist_ok=True)
    return path


def now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


_SCHEMA_DONE: set[str] = set()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(team_dir() / "team.db", timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    # The DDL is idempotent but not free (issue #14): run it once per process
    # per database instead of on every connection.
    key = str(team_dir() / "team.db")
    if key not in _SCHEMA_DONE:
        conn.executescript(_SCHEMA)
        _SCHEMA_DONE.add(key)
    return conn


def next_id(conn: sqlite3.Connection, table: str, prefix: str) -> str:
    """Short human ids: T1, T2 … for tasks, W1 … for work items, Q1 … for cards."""
    rows = conn.execute(f"SELECT id FROM {table}").fetchall()  # noqa: S608 — table is internal
    nums = [int(r["id"][len(prefix):]) for r in rows if r["id"][len(prefix):].isdigit()]
    return f"{prefix}{max(nums, default=0) + 1}"


def dumps(value: Any) -> str:
    return json.dumps(value, default=str)


def loads(text: str, default: Any = None) -> Any:
    try:
        return json.loads(text) if text else default
    except json.JSONDecodeError:
        return default
