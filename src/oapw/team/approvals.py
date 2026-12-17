"""Approval cards — the question channel, for one approver: the owner.

Every wait on the owner is a card, at once: a KB proposal, a bug draft, an unclear requirement, a
script to promote, a write that the environment policy does not allow by default.

Life of a card (all in team.db, so a restart loses nothing):

    open       an agent (or a script) asked
    answered   the owner picked an option on the CLI or the local page
    applied    the dispatcher ran the card's applier (e.g. KB upsert, Jira filing)
    delivered  the answer was handed to the asking agent's next run
    ack        the agent confirmed what it did with the answer

``dedupe_key`` keeps one open card per subject, and a *rejected* proposal is remembered so the same
proposal is not raised again.
"""

from __future__ import annotations

import getpass
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from oapw.team import ledger
from oapw.team.store import connect, dumps, loads, next_id, now

KINDS = ("question", "kb_proposal", "bug_draft", "promote_script", "write_approval", "baseline", "role_map",
         "heal_case", "recorded_flow", "digest", "automation_pr", "jira_comment", "tms_publish", "coverage_gaps",
         "code_execution")

Applier = Callable[["Card"], str]
_APPLIERS: dict[str, Applier] = {}


@dataclass
class Card:
    id: str
    kind: str
    title: str
    body: str
    options: list[str]
    rec: int
    agent: str
    task_id: str
    item_id: str
    payload: dict[str, Any]
    dedupe_key: str
    status: str
    answer: int
    answer_note: str
    approver: str
    asked_at: str
    answered_at: str
    applied_at: str
    delivered_at: str
    ack_at: str
    ack_note: str

    @property
    def answer_label(self) -> str:
        if 1 <= self.answer <= len(self.options):
            return self.options[self.answer - 1]
        return ""

    @property
    def state(self) -> str:
        if self.status == "open":
            return "open"
        if self.ack_at:
            return "acknowledged"
        if self.delivered_at:
            return "delivered"
        return self.status


def _row_to_card(row: Any) -> Card:
    d = dict(row)
    d["options"] = loads(d["options"], [])
    d["payload"] = loads(d["payload"], {})
    return Card(**d)


def register_applier(kind: str, fn: Applier) -> None:
    """Register what happens when the owner answers a card of this kind (Phase 3+: KB, Jira)."""
    _APPLIERS[kind] = fn


def ask(
    kind: str,
    agent: str,
    title: str,
    body: str,
    options: list[str],
    rec: int = 1,
    task_id: str = "",
    item_id: str = "",
    payload: dict[str, Any] | None = None,
    dedupe_key: str = "",
) -> str:
    """Open a card and return its id. An open card with the same dedupe key is returned instead."""
    if kind not in KINDS:
        raise ValueError(f"Unknown card kind '{kind}'. Use one of {KINDS}.")
    if len(options) < 2:
        raise ValueError("A card needs at least two options.")
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if dedupe_key:
            row = conn.execute(
                "SELECT id FROM cards WHERE dedupe_key=? AND status='open'", (dedupe_key,)
            ).fetchone()
            if row:
                conn.execute("COMMIT")
                return row["id"]
        qid = next_id(conn, "cards", "Q")
        conn.execute(
            "INSERT INTO cards (id, kind, title, body, options, rec, agent, task_id, item_id, payload,"
            " dedupe_key, asked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (qid, kind, title[:200], body[:4000], dumps(options), max(1, min(rec, len(options))),
             agent, task_id, item_id, dumps(payload or {}), dedupe_key, now()),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    ledger.log(agent, "ask", f"{qid} [{kind}] {title}", task_id)
    return qid


def was_rejected(dedupe_key: str, reject_option: int) -> bool:
    """True when the owner already answered a card with this key using the given (reject) option."""
    conn = connect()
    try:
        row = conn.execute(
            "SELECT 1 FROM cards WHERE dedupe_key=? AND status!='open' AND answer=?",
            (dedupe_key, reject_option),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def approved_card(dedupe_key: str, approve_option: int = 1) -> Card | None:
    """The card the owner answered with the approve option for this key, or None."""
    conn = connect()
    try:
        row = conn.execute(
            "SELECT * FROM cards WHERE dedupe_key=? AND status!='open' AND answer=? ORDER BY CAST(SUBSTR(id, 2) AS INTEGER)",
            (dedupe_key, approve_option),
        ).fetchone()
        return _row_to_card(row) if row else None
    finally:
        conn.close()


def get(qid: str) -> Card | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM cards WHERE id=?", (qid.upper(),)).fetchone()
        return _row_to_card(row) if row else None
    finally:
        conn.close()


def list_cards(status: str | None = None, kind: str | None = None) -> list[Card]:
    sql, args = "SELECT * FROM cards WHERE 1=1", []
    if status:
        sql += " AND status=?"
        args.append(status)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    conn = connect()
    try:
        rows = conn.execute(sql + " ORDER BY CAST(SUBSTR(id, 2) AS INTEGER)", args).fetchall()
        return [_row_to_card(r) for r in rows]
    finally:
        conn.close()


def answer(qid: str, option: int, note: str = "", payload_update: dict[str, Any] | None = None) -> Card:
    """Record the owner's answer. ``payload_update`` carries an edit (e.g. corrected KB text)."""
    card = get(qid)
    if card is None:
        raise KeyError(f"No card {qid}")
    if card.status != "open":
        raise ValueError(f"{card.id} is already {card.status}")
    if not 1 <= option <= len(card.options):
        raise ValueError(f"Option must be 1..{len(card.options)}")
    payload = {**card.payload, **(payload_update or {})}
    conn = connect()
    try:
        conn.execute(
            "UPDATE cards SET status='answered', answer=?, answer_note=?, approver=?, answered_at=?,"
            " payload=? WHERE id=? AND status='open'",
            (option, note[:1000], getpass.getuser(), now(), dumps(payload), card.id),
        )
    finally:
        conn.close()
    ledger.log("owner", "answer", f"{card.id} -> {option}. {card.options[option - 1]}", card.task_id)
    return get(card.id)  # type: ignore[return-value]


def apply_answered() -> list[tuple[str, str]]:
    """Run the applier for every answered card. Returns (card id, outcome) pairs."""
    done: list[tuple[str, str]] = []
    for card in list_cards(status="answered"):
        fn = _APPLIERS.get(card.kind)
        if fn is None:
            continue  # no automatic action: the answer is only delivered to the agent
        try:
            outcome = fn(card) or "applied"
        except Exception as exc:  # an applier failure keeps the card answered, to retry next run
            ledger.log("dispatcher", "apply-failed", f"{card.id}: {exc}", card.task_id)
            done.append((card.id, f"failed: {exc}"))
            continue
        conn = connect()
        try:
            conn.execute("UPDATE cards SET status='applied', applied_at=? WHERE id=?", (now(), card.id))
        finally:
            conn.close()
        ledger.log("dispatcher", "applied", f"{card.id}: {outcome}", card.task_id)
        done.append((card.id, outcome))
    return done


def pending_for(agent: str, task_id: str = "") -> list[Card]:
    """Answers the agent has not acknowledged yet (delivered with its next run)."""
    cards = [c for c in list_cards() if c.status != "open" and not c.ack_at and c.agent == agent]
    if task_id:
        cards = [c for c in cards if c.task_id == task_id]
    return cards


def mark_delivered(qid: str) -> None:
    conn = connect()
    try:
        conn.execute("UPDATE cards SET delivered_at=? WHERE id=? AND delivered_at=''", (now(), qid))
    finally:
        conn.close()


def ack(qid: str, note: str) -> None:
    conn = connect()
    try:
        conn.execute("UPDATE cards SET ack_at=?, ack_note=? WHERE id=?", (now(), note[:300], qid.upper()))
    finally:
        conn.close()
