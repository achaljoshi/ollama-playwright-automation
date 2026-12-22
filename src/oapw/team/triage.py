"""Approvals triage (R7): which open cards are actually live decisions.

The Approvals inbox used to be a flat chronological pile (audit F11): live
decisions sat beside drafts the owner had already parked in conversation, a
known duplicate, and a stale proposal whose sibling was already applied — and
the sidebar badge counted all of them. Triage adds the missing states without
ever rewriting a card (the R4 override pattern):

- ``held`` — parked by the owner's decision; it waits, but it is not news.
- ``superseded`` — a duplicate, or a proposal a sibling card already settled.
- no row (or a row with state ``''``) — live: it counts, and it is listed
  under its story, longest-waiting first.

States live in the ``card_triage`` table. Clearing a card writes a row with
state ``''`` — the owner's word — so the one-off seeding below can never
re-mark a card the owner has since brought back to live (seeding is
INSERT OR IGNORE, exactly like the defect register's).

The seeds are *verified from the card data at seed time*, never assumed:

- two open bug drafts raised from the same work item are the same defect
  drafted twice — the later one is a duplicate of the earlier (Q14 of Q9,
  both from W116; the defect register flags the same pair the same way);
- an open KB proposal whose work item already has an *applied* KB proposal
  with the same title head is the leftover half of a settled proposal
  (Q19 of Q18, both from W704).

If a project's cards do not match those shapes, nothing is seeded.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from oapw.team import dashboard
from oapw.team.store import connect, now

STATES: list[tuple[str, str]] = [
    ("held", "Held — parked by your decision"),
    ("superseded", "Superseded / duplicate"),
]
STATE_KEYS = [k for k, _ in STATES]
STATE_LABELS = dict(STATES)


# ── Pure aggregation ──────────────────────────────────────────────────────────

def _card_view(card: Any, task_story: dict[str, str], triage: dict[str, dict],
               now_dt: datetime) -> dict[str, Any]:
    row = triage.get(getattr(card, "id", ""), {})
    return {
        "id": card.id, "kind": getattr(card, "kind", "") or "",
        "kind_label": dashboard._kind_label(getattr(card, "kind", "") or ""),
        "title": getattr(card, "title", "") or "",
        "agent": getattr(card, "agent", "") or "",
        "task_id": getattr(card, "task_id", "") or "",
        "item_id": getattr(card, "item_id", "") or "",
        "story": dashboard._story_of(card, task_story),
        "asked_at": getattr(card, "asked_at", "") or "",
        "days_waiting": dashboard._days_since(getattr(card, "asked_at", "") or "", now_dt),
        "triage": row.get("state", ""), "triage_note": row.get("note", ""),
        "triage_at": row.get("set_at", ""),
    }


def build_view(cards: list, tasks: list, triage: dict[str, dict],
               now_dt: datetime | None = None) -> dict[str, Any]:
    """Group the open cards into live (by story, longest-waiting first), held
    and superseded. Pure: ``triage`` maps card id → its stored triage row."""
    now_dt = now_dt or datetime.now(UTC)
    task_story = {t.id: (t.source_ref or t.title or t.id) for t in tasks}
    views = [_card_view(c, task_story, triage, now_dt)
             for c in cards if getattr(c, "status", "") == "open"]
    live = [v for v in views if v["triage"] not in STATE_KEYS]
    held = sorted((v for v in views if v["triage"] == "held"),
                  key=lambda v: v["asked_at"])
    superseded = sorted((v for v in views if v["triage"] == "superseded"),
                        key=lambda v: v["asked_at"])
    groups: dict[str, list[dict[str, Any]]] = {}
    for v in live:
        groups.setdefault(v["story"], []).append(v)
    out_groups = []
    for story, items in groups.items():
        items.sort(key=lambda v: v["asked_at"])          # longest-waiting first
        out_groups.append({"story": story, "count": len(items), "cards": items,
                           "oldest_days": max(v["days_waiting"] for v in items),
                           "oldest_at": items[0]["asked_at"]})
    # The group whose oldest card has waited longest leads; "Other" goes last.
    out_groups.sort(key=lambda g: (g["story"] == "Other", g["oldest_at"], g["story"]))
    return {
        "counts": {"live": len(live), "held": len(held),
                   "superseded": len(superseded), "open": len(views)},
        "live_groups": out_groups, "held": held, "superseded": superseded,
        "states": [{"key": k, "label": label} for k, label in STATES],
    }


def live_count(cards: list, triage: dict[str, dict]) -> int:
    """Open cards that still need the owner: not held, not superseded."""
    return sum(1 for c in cards
               if getattr(c, "status", "") == "open"
               and triage.get(getattr(c, "id", ""), {}).get("state", "") not in STATE_KEYS)


# ── Verified seeds ────────────────────────────────────────────────────────────

def _title_head(title: str) -> str:
    """The shared head of a proposal title: 'CH-4782 … on logout: <criterion>'."""
    return (title or "").split(": ", 1)[0].strip().lower()


def seed_proofs(cards: list) -> list[tuple[str, str, str]]:
    """(card_id, state, note) the card data itself proves. Pure.

    Only open cards are considered, and each rule needs its evidence present:
    a same-item sibling in the state the rule claims."""
    proofs: list[tuple[str, str, str]] = []
    open_cards = [c for c in cards if getattr(c, "status", "") == "open"]

    def num(c: Any) -> int:
        return int(c.id[1:]) if getattr(c, "id", "")[1:].isdigit() else 0

    # Two open bug drafts from one work item: the same defect drafted twice.
    by_item: dict[str, list] = {}
    for c in open_cards:
        if getattr(c, "kind", "") == "bug_draft" and getattr(c, "item_id", ""):
            by_item.setdefault(c.item_id, []).append(c)
    for item_id, group in by_item.items():
        group.sort(key=lambda c: (getattr(c, "asked_at", "") or "", num(c)))
        for later in group[1:]:
            proofs.append((later.id, "superseded",
                           f"Duplicate of {group[0].id} — both drafts were raised from the "
                           f"same check ({item_id}). Seeded from the card data; undo it "
                           "any time with “Back to live”."))
    # An open KB proposal whose item already has an applied KB proposal with
    # the same title head: the settled proposal's leftover half.
    settled: dict[tuple[str, str], str] = {}
    for c in cards:
        if (getattr(c, "kind", "") == "kb_proposal" and getattr(c, "status", "") != "open"
                and getattr(c, "item_id", "")):
            settled.setdefault((c.item_id, _title_head(getattr(c, "title", ""))), c.id)
    for c in open_cards:
        if getattr(c, "kind", "") != "kb_proposal" or not getattr(c, "item_id", ""):
            continue
        sibling = settled.get((c.item_id, _title_head(getattr(c, "title", ""))))
        if sibling:
            proofs.append((c.id, "superseded",
                           f"Stale duplicate — {sibling} proposed the same change from the "
                           f"same check ({c.item_id}) and was approved and applied. Seeded "
                           "from the card data; undo it any time with “Back to live”."))
    return proofs


# ── Live wrappers ─────────────────────────────────────────────────────────────

def triage_map() -> dict[str, dict]:
    """Every stored triage row, by card id (rows with state '' included: they
    are the owner's clear marks and block re-seeding)."""
    try:
        conn = connect()
        try:
            return {r["card_id"]: dict(r) for r in
                    conn.execute("SELECT * FROM card_triage").fetchall()}
        finally:
            conn.close()
    except Exception:
        return {}          # a database from before the triage table existed


def seed_known(cards: list | None = None) -> int:
    """Apply the data-proven seeds once. INSERT OR IGNORE: a card the owner
    has since triaged (or brought back to live) is never re-marked."""
    from oapw.team import approvals
    cards = cards if cards is not None else approvals.list_cards()
    proofs = seed_proofs(cards)
    if not proofs:
        return 0
    conn = connect()
    added = 0
    try:
        for card_id, state, note in proofs:
            cur = conn.execute(
                "INSERT OR IGNORE INTO card_triage (card_id, state, note, set_at)"
                " VALUES (?,?,?,?)", (card_id, state, note, now()))
            added += cur.rowcount
    finally:
        conn.close()
    return added


def approvals_view() -> dict[str, Any]:
    """The Approvals page's data: seeds applied, then the grouped view."""
    from oapw.team import approvals, board
    cards = approvals.list_cards()
    seed_known(cards)
    return build_view(cards, board.list_tasks(), triage_map())


def set_triage(card_id: str, state: str) -> dict[str, Any]:
    """Set (or, with '', clear) one card's triage state, persisted. The card
    itself is never rewritten. Returns the card's fresh view row."""
    if state and state not in STATE_KEYS:
        raise ValueError(f"Unknown triage state '{state}'. Use one of {', '.join(STATE_KEYS)} or ''.")
    from oapw.team import approvals, board
    card = approvals.get(card_id)
    if card is None:
        raise KeyError(f"No card {card_id}")
    note = ""
    if state:   # keep the data's own explanation when the state matches a proof
        proof = {cid: (st, n) for cid, st, n in seed_proofs(approvals.list_cards())}.get(card.id)
        if proof and proof[0] == state:
            note = proof[1]
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO card_triage (card_id, state, note, set_at) VALUES (?,?,?,?)"
            " ON CONFLICT(card_id) DO UPDATE SET state=excluded.state,"
            " note=excluded.note, set_at=excluded.set_at",
            (card.id, state, note, now()))
    finally:
        conn.close()
    task_story = {t.id: (t.source_ref or t.title or t.id) for t in board.list_tasks()}
    return _card_view(card, task_story, triage_map(), datetime.now(UTC))
