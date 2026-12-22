"""The defect register (R4): every defect in one list, across its whole life.

Three sources that used to live apart are unified here (audit F5):

- **bug-draft approval cards** — the drafts the bug reporter raised (Q4, Q9, …).
  Their register status is derived from the card itself: open → draft; answered
  "Discard" → discarded; answered any other way with no filing recorded → held,
  with a note saying the filing is not recorded in the app.
- **the filed-bugs ledger** (``filed_bugs``) — defects the app itself filed.
  A ledger row joins its card when the card is still held; a row whose card is
  gone stands alone.
- **defects filed outside the app** — the AJ staging-board filings made from
  Muse sessions (AJ-1…AJ-4) and the held SCN-02 draft. They live as rows in
  the ``defect_register`` table (see ``store``) and are seeded once, only into
  the Freedom project they belong to; seeding is INSERT OR IGNORE, so re-running
  it never duplicates a row and never overwrites a status the owner has since
  changed on the Defects page.

Lifecycle statuses the owner can set from the Defects page:

    draft → held → filed → moved (to the dev board) → retested (closed)
    discarded — from any point

A status set on the page is the owner's own tracking: for card/ledger entries it
is stored as an override row in ``defect_register``; for external entries it is
stored on the entry's own row. Nothing here writes to Jira.
"""

from __future__ import annotations

import re
from typing import Any

from oapw.team.store import connect, now

STATUSES: list[tuple[str, str]] = [
    ("draft", "Draft — waiting for your decision"),
    ("held", "Held — parked by your decision"),
    ("filed", "Filed"),
    ("moved", "Moved to dev board"),
    ("retested", "Retested / closed"),
    ("discarded", "Discarded"),
]
STATUS_KEYS = [k for k, _ in STATUSES]
STATUS_LABELS = dict(STATUSES)
_STATUS_RANK = {k: i for i, k in enumerate(STATUSES)}

STORY_RE = re.compile(r"(?<![A-Z0-9-])([A-Z]{2,10}-\d+)(?![0-9-])")


# ── Seed: defects filed outside the app (Freedom project only) ────────────────
#
# Filed from Muse sessions on 2026-12-22 under Achal's AJ staging rule: real
# defects go only to his private AJ project; he verifies them there and moves
# real ones to the dev board himself. These rows record those filings back into
# the app. AJ-4's time is its recorded creation time; the others carry the date
# (their exact times were not recorded).

EXTERNAL_SEED: list[dict[str, str]] = [
    {"id": "AJ-1", "story": "FN-7803", "jira_key": "AJ-1",
     "jira_url": "https://fccs.atlassian.net/browse/AJ-1",
     "title": "Badge template 'Notify on' changes are not recorded in the Audit Trail",
     "severity": "Major", "status": "filed",
     "note": "Filed in AJ — waiting for Achal's verification.",
     "created_at": "2026-12-22T00:00:00"},
    {"id": "AJ-2", "story": "FN-7803", "jira_key": "AJ-2",
     "jira_url": "https://fccs.atlassian.net/browse/AJ-2",
     "title": "VIP recipient changes (select/deselect, additional emails) are not recorded in the Audit Trail",
     "severity": "Major", "status": "filed",
     "note": "Filed in AJ — waiting for Achal's verification.",
     "created_at": "2026-12-22T00:00:00"},
    {"id": "AJ-3", "story": "CH-4802", "jira_key": "AJ-3",
     "jira_url": "https://fccs.atlassian.net/browse/AJ-3",
     "title": "Worker Onboarding Web: source maps still published — GENERATE_SOURCEMAP not disabled; RC and STG serve the full source map",
     "severity": "Major", "status": "filed",
     "note": "Filed in AJ — waiting for Achal's verification.",
     "created_at": "2026-12-22T00:00:00"},
    {"id": "AJ-4", "story": "FN-7802", "jira_key": "AJ-4",
     "jira_url": "https://fccs.atlassian.net/browse/AJ-4",
     "title": "VIP notifications never generated: check-in/check-out with 'Notify on' = Both creates no notification",
     "severity": "Major", "status": "filed",
     "note": "Filed in AJ — waiting for Achal's verification.",
     "created_at": "2026-12-22T19:59:00"},
    {"id": "SCN-02", "story": "", "jira_key": "", "jira_url": "",
     "title": "Worker Status (Tablet Experience): duplicate-email record can be proceeded past the email step with the same email — no Matching Profile popup",
     "severity": "Major", "status": "held",
     "note": "Draft — held by Achal (not filed).",
     "created_at": "2026-12-22T00:09:00"},
]

# The seed belongs to one project's register; other projects (and every test
# project) must not grow Freedom's defects.
SEED_PROJECT = "freedom"


def seed_external(conn, project_slug: str) -> int:
    """Insert the externally filed defects once. Returns how many were new.

    INSERT OR IGNORE on the stable id: re-running never duplicates a row and
    never resets a status the owner has since changed on the Defects page."""
    if project_slug != SEED_PROJECT:
        return 0
    added = 0
    for row in EXTERNAL_SEED:
        cur = conn.execute(
            "INSERT OR IGNORE INTO defect_register (id, source, ref, story, title, severity,"
            " jira_key, jira_url, status, note, task_id, created_at, updated_at)"
            " VALUES (?, 'external', '', ?, ?, ?, ?, ?, ?, ?, '', ?, ?)",
            (row["id"], row["story"], row["title"], row["severity"], row["jira_key"],
             row["jira_url"], row["status"], row["note"], row["created_at"], row["created_at"]))
        added += cur.rowcount
    return added


def _stored_rows(conn) -> list[dict[str, Any]]:
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM defect_register").fetchall()]
    except Exception:
        return []          # a database from before the register table existed


def _filed_rows(conn) -> list[dict[str, Any]]:
    try:
        return [dict(r) for r in conn.execute(
            "SELECT key, card_id, task_id, item_id, env, filed_at, retested"
            " FROM filed_bugs ORDER BY filed_at").fetchall()]
    except Exception:
        return []


# ── Pure aggregation ──────────────────────────────────────────────────────────

def _story_of(card: Any, task_story: dict[str, str]) -> str:
    """The story a card belongs to (same rule as the Dashboard's: the card's own
    run's story key wins over story keys merely mentioned in its text)."""
    ref = task_story.get(getattr(card, "task_id", "") or "")
    if ref and STORY_RE.fullmatch(ref):
        return ref
    for text in (getattr(card, "title", ""), getattr(card, "body", "")):
        m = STORY_RE.search(text or "")
        if m:
            return m.group(1)
    return ref or ""


def _card_severity(card: Any) -> str:
    payload = getattr(card, "payload", None) or {}
    sev = payload.get("severity") or payload.get("priority") or ""
    if sev:
        return str(sev)
    try:
        from oapw.team.reports import parse_defect_description
        return parse_defect_description(payload.get("description") or card.body or "")["severity"]
    except Exception:
        return ""


def _card_status(card: Any, filed_row: dict | None) -> tuple[str, str]:
    """(status, note) derived from the card and its ledger row, before overrides."""
    if filed_row:
        return "filed", ""
    if getattr(card, "status", "") == "open":
        return "draft", ""
    label = getattr(card, "answer_label", "") or ""
    if label.strip().lower() == "discard":
        return "discarded", (getattr(card, "answer_note", "") or "").strip()
    note = (f"Decided on the card (“{label}”), but no filing is recorded in the app."
            if label else "Decided on the card, but no filing is recorded in the app.")
    return "held", note


def build_register(cards: list, tasks: list, filed: list[dict],
                   stored: list[dict], jira_base: str = "") -> dict[str, Any]:
    """Unify the three sources into register entries. Pure given the inputs.

    ``stored`` is every ``defect_register`` row (external entries + overrides);
    ``jira_base`` (e.g. https://fccs.atlassian.net) builds browse URLs for
    in-app filings, whose ledger rows hold only the key."""
    task_story = {t.id: (t.source_ref or t.title or t.id) for t in tasks}
    base = (jira_base or "").rstrip("/")
    entries: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def add(entry: dict[str, Any]) -> None:
        if entry["id"] not in entries:
            order.append(entry["id"])
        entries[entry["id"]] = entry

    # 1 — bug-draft cards, joined with their ledger rows.
    filed_by_card = {f.get("card_id", ""): f for f in filed if f.get("card_id")}
    filed_keys_seen: set[str] = set()
    drafts = sorted((c for c in cards if getattr(c, "kind", "") == "bug_draft"),
                    key=lambda c: (getattr(c, "asked_at", "") or "",
                                   int(c.id[1:]) if c.id[1:].isdigit() else 0))
    # Duplicate signal the card data itself carries: two drafts raised from the
    # same work item (Q9 and Q14 both came from W116) — the later one is flagged
    # as a likely duplicate of the earlier, never dropped.
    by_item: dict[str, list[str]] = {}
    for c in drafts:
        if getattr(c, "item_id", ""):
            by_item.setdefault(c.item_id, []).append(c.id)
    duplicate_of: dict[str, str] = {}
    for item_id, ids in by_item.items():
        for later in ids[1:]:
            duplicate_of[later] = ids[0]
    for c in drafts:
        row = filed_by_card.get(c.id)
        status, note = _card_status(c, row)
        key = (row or {}).get("key", "")
        if key:
            filed_keys_seen.add(key)
        entry = {
            "id": c.id, "source": "card", "card_id": c.id,
            "story": _story_of(c, task_story),
            "title": (c.payload or {}).get("summary") or c.title or "",
            "severity": _card_severity(c),
            "status": status, "status_label": STATUS_LABELS[status],
            "jira_key": key,
            "jira_url": f"{base}/browse/{key}" if key and base else "",
            "task_id": getattr(c, "task_id", "") or "",
            "item_id": getattr(c, "item_id", "") or "",
            "created_at": getattr(c, "asked_at", "") or "",
            "updated_at": getattr(c, "answered_at", "") or getattr(c, "asked_at", "") or "",
            "note": note, "duplicate_of": duplicate_of.get(c.id, ""),
        }
        add(entry)

    # 2 — ledger rows whose card is gone: the filing is a fact, kept as a stub.
    for f in filed:
        key = f.get("key", "")
        if not key or key in filed_keys_seen:
            continue
        filed_keys_seen.add(key)
        add({
            "id": key, "source": "filed", "card_id": f.get("card_id", ""),
            "story": task_story.get(f.get("task_id", ""), ""),
            "title": f"Filed defect {key}",
            "severity": "", "status": "filed", "status_label": STATUS_LABELS["filed"],
            "jira_key": key, "jira_url": f"{base}/browse/{key}" if base else "",
            "task_id": f.get("task_id", ""), "item_id": f.get("item_id", ""),
            "created_at": f.get("filed_at", ""), "updated_at": f.get("filed_at", ""),
            "note": "Only the filing record is held in the app for this defect.",
            "duplicate_of": "",
        })

    # 3 — externally filed defects recorded back into the app. One whose Jira
    # key the ledger also holds merges into that entry (the richer title and
    # the stored status win); the rest stand as their own entries.
    by_key = {e["jira_key"]: e for e in entries.values() if e.get("jira_key")}
    for row in stored:
        if row.get("source") != "external":
            continue
        key = row.get("jira_key", "")
        if key and key in by_key:
            e = by_key[key]
            e["title"] = row.get("title") or e["title"]
            e["severity"] = row.get("severity") or e["severity"]
            e["jira_url"] = row.get("jira_url") or e["jira_url"]
            e["status"] = row.get("status") or e["status"]
            e["status_label"] = STATUS_LABELS.get(e["status"], e["status"])
            e["note"] = row.get("note") or e["note"]
            e["updated_at"] = row.get("updated_at") or e["updated_at"]
            continue
        status = row.get("status") or "draft"
        add({
            "id": row["id"], "source": "external", "card_id": "",
            "story": row.get("story", ""), "title": row.get("title", ""),
            "severity": row.get("severity", ""), "status": status,
            "status_label": STATUS_LABELS.get(status, status),
            "jira_key": key, "jira_url": row.get("jira_url", ""),
            "task_id": row.get("task_id", ""), "item_id": "",
            "created_at": row.get("created_at", ""), "updated_at": row.get("updated_at", ""),
            "note": row.get("note", ""), "duplicate_of": "",
        })

    # 4 — the owner's status overrides steer card/ledger entries.
    for row in stored:
        if row.get("source") != "override":
            continue
        e = entries.get(row.get("ref", ""))
        if e is not None and row.get("status") in STATUS_KEYS:
            e["status"] = row["status"]
            e["status_label"] = STATUS_LABELS[row["status"]]
            e["updated_at"] = row.get("updated_at") or e["updated_at"]

    out = [entries[i] for i in order]
    out.sort(key=lambda e: (_STATUS_RANK.get(e["status"], 99), e["created_at"], e["id"]))
    counts = {k: 0 for k in STATUS_KEYS}
    for e in out:
        if e["status"] in counts:
            counts[e["status"]] += 1
    return {"entries": out, "counts": counts, "total": len(out),
            "statuses": [{"key": k, "label": label} for k, label in STATUSES]}


# ── Live wrappers ─────────────────────────────────────────────────────────────

def _current_slug() -> str:
    try:
        from oapw import project as projects
        p = projects.current()
        return p.slug if p else ""
    except Exception:
        return ""


def _jira_base() -> str:
    try:
        from oapw import project as projects
        p = projects.current()
        return (p.knowledge.atlassian_url or "") if p else ""
    except Exception:
        return ""


def register() -> dict[str, Any]:
    """The register for the active project, seeding the external filings first."""
    from oapw.team import approvals, board
    conn = connect()
    try:
        seed_external(conn, _current_slug())
        stored = _stored_rows(conn)
        filed = _filed_rows(conn)
    finally:
        conn.close()
    return build_register(approvals.list_cards(), board.list_tasks(), filed, stored,
                          jira_base=_jira_base())


def set_status(entry_id: str, status: str) -> dict[str, Any]:
    """Set one entry's lifecycle status, persisted. Returns the updated entry.

    External entries carry the status on their own row; card/ledger entries get
    an override row, so the underlying card is never rewritten."""
    if status not in STATUS_KEYS:
        raise ValueError(f"Unknown status '{status}'. Use one of {', '.join(STATUS_KEYS)}.")
    reg = register()
    entry = next((e for e in reg["entries"] if e["id"] == entry_id), None)
    if entry is None:
        raise KeyError(f"No defect {entry_id} in the register")
    ts = now()
    conn = connect()
    try:
        row = conn.execute("SELECT id FROM defect_register WHERE id=? AND source='external'",
                           (entry_id,)).fetchone()
        if row:
            conn.execute("UPDATE defect_register SET status=?, updated_at=? WHERE id=?",
                         (status, ts, entry_id))
        else:
            conn.execute(
                "INSERT INTO defect_register (id, source, ref, status, created_at, updated_at)"
                " VALUES (?, 'override', ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at",
                (f"ovr:{entry_id}", entry_id, status, ts, ts))
    finally:
        conn.close()
    entry = dict(entry, status=status, status_label=STATUS_LABELS[status], updated_at=ts)
    return entry


# ── Dashboard panel shape (R2 panel, fed from the register) ──────────────────

def dashboard_summary(reg: dict[str, Any]) -> dict[str, Any]:
    """The Dashboard 'Defects' panel, shaped as before but counted from the
    register — so defects filed outside the app (the AJ filings) are in the
    numbers now, and the panel links on to the full register."""
    entries = reg["entries"]
    waiting = [e for e in entries if e["source"] == "card" and e["status"] == "draft"]
    filed = [e for e in entries if e["status"] in ("filed", "moved", "retested")]
    return {
        "waiting": len(waiting),
        "waiting_cards": [{"id": e["id"], "title": e["title"], "story": e["story"],
                           "asked_at": e["created_at"]} for e in waiting],
        "held": reg["counts"].get("held", 0),
        "discarded": reg["counts"].get("discarded", 0),
        "decided": sum(1 for e in entries if e["source"] == "card" and e["status"] != "draft"),
        "filed_count": len(filed),
        "filed": [{"key": e["jira_key"], "url": e["jira_url"], "story": e["story"],
                   "task_id": e["task_id"], "filed_at": e["created_at"]} for e in filed],
        "total": reg["total"],
    }
