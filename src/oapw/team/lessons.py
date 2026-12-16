"""Lessons — the owner's decisions, reused as examples so the small local model gets better at *this*
application over time.

Where they come from:
  * an owner override on the run page ("this criterion actually passed/failed, because …");
  * a bug draft the owner filed (a real bug) or discarded (not a bug), with the owner's note.

How they are used: before the model judges a criterion (tester and reviewer), the three most similar
past decisions are put into the prompt as examples. Similarity is plain word overlap — instant, no
extra model call. Nothing is learned without a decision by the owner, and every lesson can be deleted
on the Insights page.
"""

from __future__ import annotations

import re
from typing import Any

from oapw.team import approvals, board, ledger
from oapw.team.store import connect, now

MIN_SIMILARITY = 0.25
_STOP = set("the a an and or of to in on for is are be it this that with as by at from should must can".split())


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in _STOP}


def add(kind: str, criterion: str, verdict: str, observed: str = "", note: str = "", source: str = "") -> int:
    conn = connect()
    try:
        cur = conn.execute(
            "INSERT INTO lessons (kind, criterion, observed, verdict, note, source, created_at) VALUES (?,?,?,?,?,?,?)",
            (kind, criterion[:500], observed[:1200], verdict, note[:600], source, now()))
        lesson_id = int(cur.lastrowid or 0)
    finally:
        conn.close()
    ledger.log("owner", "lesson", f"#{lesson_id} {kind}: {criterion[:80]} → {verdict}")
    return lesson_id


def list_all(limit: int = 200) -> list[dict[str, Any]]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM lessons ORDER BY id DESC LIMIT ?", (limit,))]
    finally:
        conn.close()


def delete(lesson_id: int) -> None:
    conn = connect()
    try:
        conn.execute("DELETE FROM lessons WHERE id=?", (lesson_id,))
    finally:
        conn.close()


def similar(criterion: str, observed: str = "", k: int = 3) -> list[dict[str, Any]]:
    want_c, want_o = _tokens(criterion), _tokens(observed[:1500])
    if not want_c:
        return []
    scored = []
    for lesson in list_all(500):
        c = _tokens(lesson["criterion"])
        if not c:
            continue
        sim_c = len(want_c & c) / len(want_c | c)
        o = _tokens(lesson["observed"])
        sim_o = len(want_o & o) / len(want_o | o) if want_o and o else 0.0
        score = 0.75 * sim_c + 0.25 * sim_o
        if score >= MIN_SIMILARITY:
            scored.append((score, lesson))
    scored.sort(key=lambda x: -x[0])
    return [lesson for _, lesson in scored[:k]]


def as_prompt(found: list[dict[str, Any]]) -> str:
    """The examples block for the judge and reviewer prompts."""
    lines = []
    for lesson in found:
        if lesson["kind"] == "not_a_bug":
            said = "this was NOT a bug"
        elif lesson["kind"] == "real_bug":
            said = "this WAS a real bug"
        else:
            said = f"the correct verdict was \"{lesson['verdict']}\""
        line = f'- Criterion: "{lesson["criterion"][:200]}"'
        if lesson["observed"]:
            line += f'\n  Observed: {lesson["observed"][:300]}'
        line += f"\n  The owner decided {said}" + (f': {lesson["note"][:200]}' if lesson["note"] else ".")
        lines.append(line)
    return "\n".join(lines)


def from_bug_card(card: approvals.Card) -> None:
    """Remember what the owner decided about a bug draft."""
    p = card.payload
    criterion = p.get("criterion") or card.title
    if card.answer == 1 or card.answer_label.startswith("Add to "):
        add("real_bug", criterion, "failed", p.get("observed", ""), card.answer_note, card.id)
    elif card.answer_label == "Discard":
        add("not_a_bug", criterion, "passed", p.get("observed", ""), card.answer_note, card.id)


def override(item_id: str, criterion: str, verdict: str, note: str) -> board.WorkItem:
    """The owner corrects a criterion's verdict: recorded on the item, and learned."""
    if verdict not in ("passed", "failed"):
        raise ValueError("verdict must be passed or failed")
    if not note.strip():
        raise ValueError("Say why, so the team can learn from it.")
    item = board.get_item(item_id)
    if item is None:
        raise KeyError(item_id)
    from oapw.team.report import task_summary
    summary = next((i for i in task_summary(item.task_id)["items"] if i["id"] == item.id), None)
    crit = next((c for c in (summary or {}).get("criteria", []) if c["criterion"] == criterion), None)
    if crit is None or summary is None:
        raise ValueError("No such criterion on this item.")
    overrides = dict(item.result.get("overrides", {}))
    overrides[criterion] = {"verdict": verdict, "note": note.strip()[:600], "was": crit["verdict"], "at": now()}
    verdicts = [overrides.get(c["criterion"], {}).get("verdict", c["verdict"]) for c in summary["criteria"]]
    overall = "failed" if "failed" in verdicts else ("passed" if verdicts and set(verdicts) == {"passed"} else "unverified")
    add("verdict", criterion, verdict, crit.get("explanation", ""), note, item.id)
    result = {**item.result, "overrides": overrides}
    moved = board.move(item.id, item.stage, "owner", f"owner set '{criterion[:60]}' to {verdict}: {note[:120]}",
                       verdict=overall, result=result)
    return moved
