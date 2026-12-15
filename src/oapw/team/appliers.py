"""What happens when the owner answers a card. Registered once, run by the dispatcher."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from oapw.team import approvals
from oapw.team.store import connect, now

_DONE = False


def _bug_draft(card: approvals.Card) -> str:
    from oapw.team import lessons
    lessons.from_bug_card(card)
    comment_on = card.payload.get("comment_on", "")
    commenting = bool(comment_on) and card.answer_label.startswith("Add to ")
    if card.answer != 1 and not commenting:
        return "not filed" + (f" ({card.answer_label})" if card.answer_label else "")
    from oapw.project import current
    from oapw.team.jira_file import comment_bug, file_bug
    project = current()
    if project is None:
        raise RuntimeError("no active project")
    if commenting:
        return f"added as a comment to {comment_bug(project, comment_on, card.payload)}"
    key = file_bug(project, card.payload)
    return f"filed {key}"


def _promote(card: approvals.Card) -> str:
    if card.answer != 1:
        return "skipped"
    from oapw.team import suite
    added = [suite.add_from_item(i).id for i in card.payload.get("items", [])]
    return f"added {', '.join(added)} to the regression suite"


def _baseline(card: approvals.Card) -> str:
    if card.answer != 1:
        return "rejected"
    p = card.payload
    if p.get("kind") == "visual":
        target = Path(p["baseline_path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p["candidate_path"], target)
        return f"visual baseline set for {p['key']}"
    conn = connect()
    try:
        conn.execute("INSERT OR REPLACE INTO baselines (kind, env, key, value, approved_at) VALUES (?,?,?,?,?)",
                     (p["kind"], p["env"], p["key"], json.dumps(p["value"]), now()))
    finally:
        conn.close()
    return f"{p['kind']} baseline set for {p['key']} on {p['env']}"


def _role_map(card: approvals.Card) -> str:
    """Write the learned access matrix into the project (merged with what is already there)."""
    if card.answer != 1:
        return "rejected"
    from oapw import project as projects
    p = projects.current()
    if p is None:
        raise RuntimeError("no active project")
    changed = []
    for name, m in (card.payload.get("roles") or {}).items():
        role = p.role(name)
        if role is None:
            role = projects.Role(name=name)
            p.roles.append(role)
        role.can_access = sorted(set(role.can_access) | set(m.get("can", [])))
        role.cannot_access = sorted((set(role.cannot_access) | set(m.get("cannot", []))) - set(role.can_access))
        changed.append(name)
    projects.save(p)
    return f"access matrix updated for {', '.join(changed)}"


def _heal_case(card: approvals.Card) -> str:
    """Replace a regression case's steps with the healed ones the owner approved."""
    if card.answer != 1:
        return "kept as is"
    from oapw.team import suite
    p = card.payload
    suite.update_steps(p["suite_id"], p["steps"])
    return f"{p['suite_id']} updated ({len(p['steps'])} steps)"


def _recorded_flow(card: approvals.Card) -> str:
    """A flow the owner recorded: into the regression suite, and optionally the knowledge base."""
    if card.answer == 3:
        return "discarded"
    from oapw.team import suite
    p = card.payload
    case = suite.add_case(p["case"], kind="functional", tags="recorded", source=card.id)
    out = f"added {case.id} to the regression suite"
    if card.answer == 2:
        from oapw.knowledge import learned
        kb_card = approvals.Card(**{**card.__dict__, "payload": {
            "title": f"How to: {p['case']['title']}", "text": p["kb_text"], "env": p.get("env", ""),
            "evidence": [p.get("script", "")], "jira_keys": []}})
        out += "; " + learned.add_learned(kb_card)
    return out


def register_all() -> None:
    global _DONE
    if _DONE:
        return
    from oapw.knowledge import learned
    approvals.register_applier("kb_proposal", learned.apply)
    approvals.register_applier("bug_draft", _bug_draft)
    approvals.register_applier("promote_script", _promote)
    approvals.register_applier("baseline", _baseline)
    approvals.register_applier("role_map", _role_map)
    from oapw.team import digest
    approvals.register_applier("digest", digest.apply)
    approvals.register_applier("heal_case", _heal_case)
    approvals.register_applier("recorded_flow", _recorded_flow)
    _DONE = True


def baseline(kind: str, env: str, key: str) -> dict | None:
    conn = connect()
    try:
        row = conn.execute("SELECT value FROM baselines WHERE kind=? AND env=? AND key=?", (kind, env, key)).fetchone()
        return json.loads(row["value"]) if row else None
    finally:
        conn.close()
