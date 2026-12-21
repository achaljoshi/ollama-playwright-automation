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
        key = comment_bug(project, comment_on, card.payload)
        _remember_bug(key, card)
        return f"added as a comment to {key}"
    key = file_bug(project, card.payload)
    _remember_bug(key, card)
    return f"filed {key}"


def _remember_bug(key: str, card: approvals.Card) -> None:
    """Bugs the team filed (or added to) are re-tested when they are fixed."""
    from oapw.team import board
    task = board.get_task(card.task_id) if card.task_id else None
    conn = connect()
    try:
        conn.execute("INSERT OR REPLACE INTO filed_bugs (key, card_id, task_id, item_id, env, filed_at, retested)"
                     " VALUES (?,?,?,?,?,?, COALESCE((SELECT retested FROM filed_bugs WHERE key=?), ''))",
                     (key, card.id, card.task_id, card.item_id, card.payload.get("env") or (task.env if task else ""),
                      now(), key))
    finally:
        conn.close()


def _jira_comment(card: approvals.Card) -> str:
    if card.answer != 1:
        return "not posted"
    from oapw.project import current
    from oapw.team.jira_file import add_comment
    project = current()
    if project is None:
        raise RuntimeError("no active project")
    text = card.answer_note.strip() and card.payload["comment"] + "\n\n" + card.answer_note.strip() or card.payload["comment"]
    return f"comment posted on {add_comment(project, card.payload['key'], text)}"


def _automation_pr(card: approvals.Card) -> str:
    from oapw.project import current
    from oapw.team import automation
    p = card.payload
    project_dir = Path(p["project_dir"])
    label = card.answer_label
    if label == "Discard":
        root = project_dir.resolve()
        for rel in p["files"]:
            # Issue #19: payload paths stay inside the automation project.
            target_file = (root / rel).resolve()
            if target_file.is_relative_to(root):
                target_file.unlink(missing_ok=True)
        automation.record(p["case_id"] or p["title"], next(iter(p["files"])), "discarded")
        return "discarded"
    spec_rel = next((f for f in p["files"] if f.startswith("specs/")), next(iter(p["files"])))
    if label.startswith("Keep"):
        automation.record(p["case_id"] or p["title"], spec_rel, "local")
        return f"kept in {project_dir}"
    project = current()
    if project is None or not project.automation.repo_url:
        raise RuntimeError("no automation repository configured")
    repo = project.automation
    branch = f"{repo.branch_prefix}{automation.slug(p['title'], 40)}-{(p['case_id'] or 'case').lower()}"
    login = project.login
    files = {**automation.scaffold(login.login_path, login.username_selector, login.password_selector,
                                   login.submit_selector), **p["files"]}
    automation.commit_and_push(repo, files, branch, f"test(e2e): {p['title']}"[:72])
    body = (f"Playwright test written by the QA Agent Team for: {p['title']}\n\n"
            f"Verified on {p.get('env', '')}: passed three times in a row, and failed when one assertion was "
            "deliberately broken.\n\nRun it with E2E_BASE_URL, E2E_USERNAME and E2E_PASSWORD set (see the README in "
            f"{repo.folder}).")
    url = automation.open_pull_request(repo, branch, f"E2E test: {p['title']}"[:120], body)
    automation.record(p["case_id"] or p["title"], f"{repo.folder}/{spec_rel}", "committed", branch, url)
    return f"pushed {branch}" + (f"; pull request {url}" if url else "")


def _tms_publish(card: approvals.Card) -> str:
    if card.answer != 1:
        return "not published"
    from oapw.project import current
    from oapw.team import board, tms
    project = current()
    task = board.get_task(card.payload["task"])
    if project is None or task is None:
        raise RuntimeError("no active project or the run is gone")
    return tms.publish(project, task, tms.results(task.id))


def _coverage_gaps(card: approvals.Card) -> str:
    if card.answer != 1:
        return "noted"
    from oapw.team.service import create_task
    gaps = card.payload.get("gaps", [])
    title = "Cover untested areas: " + ", ".join(g.replace("page ", "") for g in gaps[:6])
    task = create_task(title[:290], card.payload["env"], ["functional", "api"],
                       {"charter": "Design tests for these untested areas: " + "; ".join(gaps)})
    return f"run {task.id} will design tests for {len(gaps)} gap(s)"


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
        from oapw.team.store import team_dir
        root = team_dir().resolve()
        target = Path(p["baseline_path"]).resolve()
        candidate = Path(p["candidate_path"]).resolve()
        # Issue #19: baseline copy stays inside the team workspace.
        if not target.is_relative_to(root) or not candidate.is_relative_to(root):
            raise RuntimeError("visual baseline paths must stay inside the team workspace")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(candidate, target)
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
    approvals.register_applier("jira_comment", _jira_comment)
    approvals.register_applier("automation_pr", _automation_pr)
    approvals.register_applier("tms_publish", _tms_publish)
    approvals.register_applier("coverage_gaps", _coverage_gaps)
    _DONE = True


def baseline(kind: str, env: str, key: str) -> dict | None:
    conn = connect()
    try:
        row = conn.execute("SELECT value FROM baselines WHERE kind=? AND env=? AND key=?", (kind, env, key)).fetchone()
        return json.loads(row["value"]) if row else None
    finally:
        conn.close()
