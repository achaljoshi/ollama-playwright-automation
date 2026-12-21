"""The Ask-the-KB queue — questions posted in the web app, answered from outside it.

The Ask page used to call a local model synchronously, which fails on hosts
with no model configured (the Muse deployment: retrieval is healthy, but
there is no Ollama to compose an answer). Instead, posting a question now
enqueues it here (``ask_questions`` in the project's team.db); an external
answerer — Muse, via ``scripts/muse/ask_bridge.py`` — picks pending
questions up, answers them from the KB with numbered sources, and writes the
answer back. The Ask page polls the list, so a status change to ``answered``
appears in the app without a reload.

Statuses: pending → answered | failed (failed carries a short reason in
``answer``). Rows survive restarts: this is the same SQLite database the
board uses, opened through :mod:`oapw.team.store`.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from oapw.team import store

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ask_questions (
    id          TEXT PRIMARY KEY,                    -- A1, A2, …
    project     TEXT NOT NULL DEFAULT '',            -- project slug the question belongs to
    question    TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT '',            -- Ask source filter ('' = all sources)
    status      TEXT NOT NULL DEFAULT 'pending',     -- pending | answered | failed
    answer      TEXT NOT NULL DEFAULT '',
    sources     TEXT NOT NULL DEFAULT '[]',          -- JSON list, same shape as ask.ask() sources
    asked_at    TEXT NOT NULL,
    answered_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_ask_status ON ask_questions(status);
"""


def _connect() -> sqlite3.Connection:
    conn = store.connect()
    conn.executescript(_SCHEMA)
    return conn


def _view(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "project": row["project"], "question": row["question"],
            "source": row["source"], "status": row["status"], "answer": row["answer"],
            "sources": store.loads(row["sources"], []),
            "asked_at": row["asked_at"], "answered_at": row["answered_at"]}


def enqueue(project: str, question: str, source: str | None = None) -> dict[str, Any]:
    """Queue a question for the external answerer. Returns the stored row."""
    question = (question or "").strip()
    if not question:
        raise ValueError("Ask a question")
    conn = _connect()
    try:
        qid = store.next_id(conn, "ask_questions", "A")
        conn.execute(
            "INSERT INTO ask_questions (id, project, question, source, asked_at) VALUES (?, ?, ?, ?, ?)",
            (qid, project or "", question, source or "", store.now()))
        row = conn.execute("SELECT * FROM ask_questions WHERE id = ?", (qid,)).fetchone()
        return _view(row)
    finally:
        conn.close()


def list_questions(project: str | None = None, status: str | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
    """Newest first. ``project=None`` lists across projects (the bridge script)."""
    sql = "SELECT * FROM ask_questions WHERE 1=1"
    args: list[Any] = []
    if project is not None:
        sql += " AND project = ?"
        args.append(project)
    if status:
        sql += " AND status = ?"
        args.append(status)
    sql += " ORDER BY asked_at DESC, id DESC LIMIT ?"
    args.append(limit)
    conn = _connect()
    try:
        return [_view(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def get_question(qid: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM ask_questions WHERE id = ?", (qid,)).fetchone()
        return _view(row) if row else None
    finally:
        conn.close()


def _finish(qid: str, status: str, answer: str, sources: list[dict[str, Any]] | None) -> dict[str, Any]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM ask_questions WHERE id = ?", (qid,)).fetchone()
        if row is None:
            raise ValueError(f"No such question: {qid}")
        if row["status"] != "pending":
            raise ValueError(f"Question {qid} is already {row['status']}")
        conn.execute("UPDATE ask_questions SET status = ?, answer = ?, sources = ?, answered_at = ? WHERE id = ?",
                     (status, answer, store.dumps(sources or []), store.now(), qid))
        return _view(conn.execute("SELECT * FROM ask_questions WHERE id = ?", (qid,)).fetchone())
    finally:
        conn.close()


def answer_question(qid: str, answer: str, sources: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Write back a grounded answer (with numbered sources) for a pending question."""
    answer = (answer or "").strip()
    if not answer:
        raise ValueError("Answer must not be empty")
    return _finish(qid, "answered", answer, sources)


def fail_question(qid: str, reason: str) -> dict[str, Any]:
    """Mark a pending question failed, with a short human reason shown in the app."""
    reason = (reason or "").strip() or "No answer could be produced."
    return _finish(qid, "failed", reason, [])


def requeue_question(qid: str) -> dict[str, Any]:
    """Reset a finished question back to pending, clearing its answer and sources.

    This is the supported path for regenerating an answer — e.g. rewriting it
    in a clearer style — since a finished row cannot be answered twice."""
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM ask_questions WHERE id = ?", (qid,)).fetchone()
        if row is None:
            raise ValueError(f"No such question: {qid}")
        if row["status"] == "pending":
            raise ValueError(f"Question {qid} is already pending")
        conn.execute(
            "UPDATE ask_questions SET status = 'pending', answer = '', sources = '[]',"
            " answered_at = '' WHERE id = ?", (qid,))
        return _view(conn.execute("SELECT * FROM ask_questions WHERE id = ?", (qid,)).fetchone())
    finally:
        conn.close()
